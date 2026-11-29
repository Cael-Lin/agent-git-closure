import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from pydantic import SecretStr

from agent_git_closure.app.settings import Settings
from agent_git_closure.db.issue_store import StoredIssue
from agent_git_closure.execution.process import CommandResult
from agent_git_closure.execution.workspace import PreparedWorkspace
from agent_git_closure.integrations.github.models import Issue
from agent_git_closure.services.pi_probe import run_pi_probe
from tests.support import issue_payload

SUCCESS_EVENTS = (
    "\n".join(
        [
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "stop",
                        "usage": {"input": 10, "output": 4, "totalTokens": 14},
                    },
                }
            ),
            json.dumps({"type": "agent_settled", "aborted": False}),
        ]
    )
    + "\n"
)


class FakeStore:
    # 返回固定的已同步 issue，不连接真实数据库。
    def __init__(self):
        self.issue = Issue.model_validate(issue_payload())

    def get_issue(self, repository, issue_number):
        return StoredIssue(repository=repository, number=issue_number, issue=self.issue)


class FakeContainer:
    # 模拟预检、网关检查和 pi 执行，记录容器生命周期与参数。
    def __init__(
        self,
        *,
        connectivity=200,
        events=SUCCESS_EVENTS,
        exit_code=0,
        timed_out=False,
    ):
        self.name = "agc-probe-test-12345678"
        self.connectivity = connectivity
        self.events = events
        self.exit_code = exit_code
        self.timed_out = timed_out
        self.start_kwargs = None
        self.exec_argv_calls = []
        self.closed = False
        self.closed_when_collected = None

    def start(self, workspace, **kwargs):
        self.workspace = workspace
        self.start_kwargs = kwargs

    def exec(self, command, timeout, log_path):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if "HTTP_STATUS" in command:
            log_path.write_text(
                f"$ connectivity\nHTTP_STATUS={self.connectivity}\n{{}}\n", encoding="utf-8"
            )
            return CommandResult(0 if self.connectivity == 200 else 1, "")
        log_path.write_text(
            "$ preflight\n"
            "node=v22.23.5\n"
            "pi=1.7.0\n"
            "rg=ripgrep 14.1.0\n"
            "fdfind=fdfind 8.6.0\n"
            "timeout=timeout (GNU coreutils) 9.1\n",
            encoding="utf-8",
        )
        return CommandResult(0, "ok")

    def exec_argv(self, argv, **kwargs):
        self.exec_argv_calls.append((list(argv), kwargs))
        stdout_path = kwargs.get("stdout_path")
        stderr_path = kwargs.get("stderr_path")
        if stdout_path is not None:
            stdout_path.write_text(self.events, encoding="utf-8")
        if stderr_path is not None:
            stderr_path.write_text("", encoding="utf-8")
        return CommandResult(self.exit_code, "", self.timed_out)

    def close(self):
        self.closed = True


class PiProbeTests(unittest.TestCase):
    def settings(self):
        # 配置只使用测试替身，不发起真实模型请求。
        return Settings(
            _env_file=None,
            pi_base_url="http://host.docker.internal:3425/v1",
            pi_api_key=SecretStr("gateway-key-123"),
            github_token=None,
        )

    def run_probe(self, *, container, check_only=False, collect=None, timeout=30):
        # 用替身执行 probe，并把报告和临时目录一起返回。
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        settings = self.settings()

        def prepare(_settings, _repository, *, checkout_dir, allowed_root, branch):
            checkout_dir.mkdir(parents=True)
            return PreparedWorkspace(path=checkout_dir, base_branch="main", base_sha="abc123")

        collection = collect or Mock(
            return_value={
                "changed": False,
                "patch": "",
                "files": [],
                "untracked": [],
                "head_sha": "abc123",
                "commits": 0,
                "status": "",
            }
        )
        container_factory = Mock(return_value=container)
        with (
            patch("agent_git_closure.services.pi_probe.IssueStore", return_value=FakeStore()),
            patch("agent_git_closure.services.pi_probe.prepare_checkout", side_effect=prepare),
            patch("agent_git_closure.services.pi_probe.cleanup_stale_containers"),
            patch(
                "agent_git_closure.services.pi_probe.TaskContainer",
                container_factory,
            ),
            patch(
                "agent_git_closure.services.pi_probe.run_command",
                return_value=CommandResult(0, "sha256:image-id"),
            ),
            patch("agent_git_closure.services.pi_probe.collect_changes", collection),
        ):
            report = run_pi_probe(
                settings,
                "example/project",
                1,
                workspace_root=root,
                probe_id="probe-1",
                check_only=check_only,
                timeout_seconds=timeout,
            )
        return report, root / "probes" / "probe-1", container, collection

    def test_check_only_does_not_call_pi_and_writes_checked_report(self):
        # 预检模式验证容器和网关后结束，不运行 pi，也不产生模型请求。
        container = FakeContainer()
        report, probe_dir, _, _ = self.run_probe(container=container, check_only=True)

        self.assertEqual(report["status"], "checked")
        self.assertEqual(report["connectivity"]["status"], 200)
        self.assertEqual(container.exec_argv_calls, [])
        self.assertTrue(container.closed)
        self.assertEqual(container.start_kwargs["env_names"], ["MAGPIE_GATEWAY_KEY"])
        self.assertEqual(container.start_kwargs["env"]["MAGPIE_GATEWAY_KEY"], "gateway-key-123")
        self.assertEqual(
            [mount.target for mount in container.start_kwargs["mounts"]],
            ["/agc/prompt.md", "/agc/pi-agent"],
        )
        self.assertTrue((probe_dir / "report.json").is_file())
        models = (probe_dir / "pi-agent" / "models.json").read_text(encoding="utf-8")
        self.assertNotIn("gateway-key-123", models)
        self.assertIn("$MAGPIE_GATEWAY_KEY", models)

    def test_full_probe_uses_argument_argv_without_key(self):
        # 完整模式把超时和 pi 参数作为 argv 执行，密钥只出现在环境变量里。
        container = FakeContainer()
        self.run_probe(container=container)

        self.assertEqual(len(container.exec_argv_calls), 1)
        argv, kwargs = container.exec_argv_calls[0]
        self.assertEqual(argv[0], "timeout")
        self.assertIn("pi", argv)
        self.assertNotIn("gateway-key-123", " ".join(argv))
        self.assertEqual(kwargs["env"]["MAGPIE_GATEWAY_KEY"], "gateway-key-123")
        self.assertEqual(kwargs["env_names"], ["MAGPIE_GATEWAY_KEY"])

    def test_success_collects_changes_after_container_is_closed(self):
        # 只有容器删除后才比较工作区，避免运行中的 pi 继续写入。
        container = FakeContainer()

        def collect(_repo, _base):
            container.closed_when_collected = container.closed
            return {
                "changed": True,
                "patch": "diff --git a/a b/a\n",
                "files": ["a"],
                "untracked": [],
                "head_sha": "def456",
                "commits": 0,
                "status": " M a",
            }

        report, probe_dir, _, _ = self.run_probe(container=container, collect=collect)
        self.assertTrue(container.closed_when_collected)
        self.assertEqual(report["status"], "succeeded")
        self.assertTrue(report["diff"]["changed"])
        self.assertEqual(
            (probe_dir / "artifacts" / "changes.patch").read_text(), "diff --git a/a b/a\n"
        )
        self.assertEqual(report["workspace"]["head_sha"], "def456")

    def test_no_changes_is_a_failed_validation_result(self):
        # pi 正常结束但没有改动时单独标记 no_changes，不冒充成功。
        report, _, _, _ = self.run_probe(container=FakeContainer())
        self.assertEqual(report["status"], "no_changes")
        self.assertIn("没有产生代码改动", report["error"])

    def test_timeout_marks_timed_out(self):
        # 容器内 pi 超时后保留报告，不把部分事件当成完成。
        report, _, _, _ = self.run_probe(container=FakeContainer(exit_code=None, timed_out=True))
        self.assertEqual(report["status"], "timed_out")
        self.assertIn("超时", report["error"])

    def test_inner_timeout_exit_code_marks_timed_out(self):
        # 容器内 timeout 到期返回 124 时同样标记超时，而不是普通失败。
        report, _, _, _ = self.run_probe(container=FakeContainer(exit_code=124))
        self.assertEqual(report["status"], "timed_out")
        self.assertIn("124", report["error"])

    def test_settled_without_aborted_is_not_success(self):
        # agent_settled 缺少 aborted 状态时按失败处理，不猜测为未中止。
        events = json.dumps({"type": "agent_settled"}) + "\n"
        report, _, _, _ = self.run_probe(container=FakeContainer(events=events))
        self.assertEqual(report["status"], "failed")
        self.assertIn("aborted", report["error"])

    def test_connectivity_401_is_reported_without_running_pi(self):
        # 网关要求鉴权时停止并提示配置 key，不发送模型请求。
        container = FakeContainer(connectivity=401)
        report, _, _, _ = self.run_probe(container=container)
        self.assertEqual(report["status"], "failed")
        self.assertIn("AGC_PI_API_KEY", report["error"])
        self.assertEqual(container.exec_argv_calls, [])

    def test_secret_in_patch_is_redacted_and_marks_failure(self):
        # 产物命中密钥时原地替换，并把验证标记为失败。
        container = FakeContainer()

        def collect(_repo, _base):
            return {
                "changed": True,
                "patch": "token=gateway-key-123\n",
                "files": ["a"],
                "untracked": [],
                "head_sha": "def456",
                "commits": 0,
                "status": " M a",
            }

        report, probe_dir, _, _ = self.run_probe(container=container, collect=collect)
        patch = (probe_dir / "artifacts" / "changes.patch").read_text(encoding="utf-8")
        saved = (probe_dir / "report.json").read_text(encoding="utf-8")
        self.assertEqual(report["status"], "failed")
        self.assertNotIn("gateway-key-123", patch)
        self.assertNotIn("gateway-key-123", saved)
        self.assertTrue(report["secret_scan"])


if __name__ == "__main__":
    unittest.main()
