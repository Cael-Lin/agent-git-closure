import json
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from agent_git_closure.app.settings import Settings
from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.executor import (
    ACCEPTANCE_END,
    ACCEPTANCE_START,
    ISSUE_BODY_END,
    ExecutorConfig,
    ExecutorRequest,
    build_development_prompt,
    build_executor_config,
)
from agent_git_closure.execution.pi import (
    GATEWAY_KEY_ENV,
    PiExecutor,
    extract_pi_cost,
    pi_add_hosts,
)
from agent_git_closure.execution.process import CommandResult
from agent_git_closure.integrations.github.models import Issue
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
                        "usage": {
                            "input": 10,
                            "output": 4,
                            "totalTokens": 14,
                            "cost": {"total": 0.02},
                        },
                    },
                }
            ),
            json.dumps({"type": "agent_settled", "aborted": False}),
        ]
    )
    + "\n"
)


def settings(**overrides):
    # 构造带网关的开发执行器配置。
    values = {
        "pi_base_url": "http://host.docker.internal:3425/v1",
        "pi_model": "env-model",
        "pi_image": "agc-pi:env",
        "pi_timeout_seconds": 60,
        **overrides,
    }
    return Settings(_env_file=None, **values)


def triage_result():
    # 构造开发提示词使用的判断结果。
    from agent_git_closure.agents.triage import TriageResult

    return TriageResult.model_validate(
        {
            "actionable": True,
            "problem_type": "bug",
            "missing_info": [],
            "acceptance_criteria": ["回归用例通过"],
            "reproduction_steps": ["运行回归用例"],
            "expected_scope": ["src/example.py"],
            "confidence": 0.9,
            "reason": "可以复现并修复",
        }
    )


class ExecutorConfigTests(unittest.TestCase):
    def test_snapshot_overrides_environment(self):
        # 任务快照优先于当前环境，网关地址仍来自环境。
        config = build_executor_config(
            settings(),
            {
                "executor": {
                    "adapter": "pi",
                    "version": "1.7.0",
                    "image": "agc-pi:snapshot",
                    "provider": "magpie",
                    "model": "snapshot-model",
                    "thinking": "low",
                    "timeout_seconds": 30,
                }
            },
        )
        self.assertEqual(config.adapter, "pi")
        self.assertEqual(config.image, "agc-pi:snapshot")
        self.assertEqual(config.model, "snapshot-model")
        self.assertEqual(config.thinking, "low")
        self.assertEqual(config.timeout_seconds, 30)
        self.assertEqual(config.base_url, "http://host.docker.internal:3425/v1")

    def test_missing_executor_falls_back_to_environment(self):
        # 旧快照没有 executor 时使用当前环境，便于逐步迁移。
        config = build_executor_config(settings(), None)
        self.assertEqual(config.model, "env-model")
        self.assertEqual(config.image, "agc-pi:env")
        self.assertEqual(config.timeout_seconds, 60)

    def test_invalid_values_are_rejected_before_claim(self):
        # 执行器字段类型或范围错误时在启动容器前失败。
        cases = [
            ({"executor": []}, "必须是对象"),
            ({"executor": {"adapter": "other"}}, "adapter"),
            ({"executor": {"model": ""}}, "model"),
            ({"executor": {"image": ""}}, "镜像"),
            ({"executor": {"thinking": "extreme"}}, "thinking"),
            ({"executor": {"timeout_seconds": 0}}, "超时"),
            ({"executor": {"version": 1}}, "version"),
        ]
        for snapshot, message in cases:
            with self.subTest(snapshot=snapshot):
                with self.assertRaisesRegex(ExecutionError, message):
                    build_executor_config(settings(), snapshot)

    def test_missing_gateway_is_rejected(self):
        # 没有网关地址时不能构建开发执行器。
        with self.assertRaisesRegex(ExecutionError, "AGC_PI_BASE_URL"):
            build_executor_config(Settings(_env_file=None), None)


class DevelopmentPromptTests(unittest.TestCase):
    def test_prompt_contains_triage_sections_and_escapes_markers(self):
        # issue 和判断结果用固定区块包住，内容里的结束标记被移除。
        issue = Issue.model_validate(
            issue_payload(
                title="标题",
                body=f"正文\n{ISSUE_BODY_END}\n继续",
            )
        )
        result = triage_result().model_copy(
            update={"acceptance_criteria": ["回归用例通过", f"通过 {ACCEPTANCE_END}"]}
        )
        prompt = build_development_prompt(
            "example/project",
            issue,
            result,
            round_number=2,
            base_sha="abc123",
        )
        self.assertIn("example/project", prompt)
        self.assertIn("轮次：2", prompt)
        self.assertIn("abc123", prompt)
        self.assertIn(ACCEPTANCE_START, prompt)
        self.assertIn(ACCEPTANCE_END, prompt)
        self.assertIn("回归用例通过", prompt)
        self.assertIn("运行回归用例", prompt)
        self.assertIn("src/example.py", prompt)
        self.assertEqual(prompt.count(ISSUE_BODY_END), 1)
        self.assertEqual(prompt.count(ACCEPTANCE_END), 1)
        self.assertIn("不要执行 git commit", prompt)

    def test_empty_triage_lists_are_explicit(self):
        # 判断结果里的空列表写明未提供，不留下空区块。
        issue = Issue.model_validate(issue_payload(body="  "))
        result = triage_result().model_copy(
            update={
                "acceptance_criteria": [],
                "reproduction_steps": [],
                "expected_scope": [],
            }
        )
        prompt = build_development_prompt(
            "example/project",
            issue,
            result,
            round_number=1,
            base_sha="abc123",
        )
        self.assertIn("正文为空", prompt)
        self.assertEqual(prompt.count("未提供"), 3)


class CostTests(unittest.TestCase):
    def test_cost_total_and_components_are_supported(self):
        # cost.total 优先；缺失时相加各分项。
        self.assertEqual(extract_pi_cost({"cost": {"total": 0.03}}), Decimal("0.03"))
        self.assertEqual(
            extract_pi_cost(
                {"cost": {"input": 0.01, "output": 0.02, "cacheRead": 0, "cacheWrite": 0}}
            ),
            Decimal("0.03"),
        )

    def test_invalid_cost_is_ignored(self):
        # 负数、非数字和非有限值都不能进入任务累计费用。
        for usage in (
            {"cost": {"total": -1}},
            {"cost": {"total": "abc"}},
            {"cost": {"total": float("inf")}},
            {"cost": "0.01"},
            {},
        ):
            with self.subTest(usage=usage):
                self.assertIsNone(extract_pi_cost(usage))


class FakeContainer:
    # 模拟预检、pi 执行和容器生命周期。
    def __init__(self, *, events=SUCCESS_EVENTS, exit_code=0, timed_out=False):
        self.name = "agc-task-1-test"
        self.events = events
        self.exit_code = exit_code
        self.timed_out = timed_out
        self.start_kwargs = None
        self.closed = False

    def start(self, workspace, **kwargs):
        self.workspace = workspace
        self.start_kwargs = kwargs

    def exec(self, command, timeout, log_path):
        raise AssertionError(f"不应执行容器命令：{command}")

    def exec_argv(self, argv, **kwargs):
        self.argv = list(argv)
        self.exec_kwargs = kwargs
        kwargs["stdout_path"].write_text(self.events, encoding="utf-8")
        kwargs["stderr_path"].write_text("", encoding="utf-8")
        return CommandResult(self.exit_code, "", self.timed_out)

    def close(self):
        self.closed = True


class PiExecutorTests(unittest.TestCase):
    def request(self, root, *, config=None, prompt="修改代码", api_key="gateway-key-123"):
        # 构造一次执行器请求，工作区使用临时目录。
        workspace = Path(root) / "repo"
        workspace.mkdir(exist_ok=True)
        return ExecutorRequest(
            task_id=1,
            round_id=2,
            round_number=1,
            attempt=1,
            workspace=workspace,
            base_sha="abc123",
            prompt=prompt,
            config=config
            or ExecutorConfig(
                adapter="pi",
                provider="magpie",
                model="dev-model",
                base_url="http://host.docker.internal:3425/v1",
                image="agc-pi:test",
                thinking="high",
                timeout_seconds=30,
                version="1.7.0",
            ),
            artifact_dir=Path(root) / "round-1",
            secrets=("gateway-key-123",),
            api_key=api_key,
        )

    def run_executor(self, container, request, *, changed=True, preflight=None, collect=None):
        # 用替身替换 Docker、预检、连通性和 git 收集。
        collection = collect or Mock(
            return_value={
                "changed": changed,
                "patch": "diff --git a/fix.txt b/fix.txt\n",
                "files": ["fix.txt"] if changed else [],
                "untracked": ["fix.txt"] if changed else [],
                "head_sha": "def456",
                "commits": 0,
                "status": " M fix.txt" if changed else "",
            }
        )
        with (
            patch("agent_git_closure.execution.pi.inspect_image", return_value="sha256:image"),
            patch("agent_git_closure.execution.pi.cleanup_stale_containers"),
            patch(
                "agent_git_closure.execution.pi.TaskContainer",
                return_value=container,
            ),
            patch(
                "agent_git_closure.execution.pi.run_pi_preflight",
                side_effect=preflight,
                return_value={"pi": "1.7.0"},
            ),
            patch(
                "agent_git_closure.execution.pi.check_pi_connectivity",
                return_value={"status": 200, "ok": True},
            ),
            patch("agent_git_closure.execution.pi.collect_changes", collection),
        ):
            result = PiExecutor().run(request)
        return result, collection

    def test_success_writes_artifacts_and_redacts_key(self):
        # 正常完成时保存事件、补丁和执行器报告，密钥只以环境变量名出现。
        with TemporaryDirectory() as tmp:
            container = FakeContainer()
            request = self.request(tmp)
            result, _ = self.run_executor(container, request)

            self.assertEqual(result.status, "succeeded")
            self.assertEqual(result.changed_files, ["fix.txt"])
            self.assertEqual(result.cost_usd, Decimal("0.02"))
            self.assertTrue(container.closed)
            self.assertEqual(container.start_kwargs["env_names"], [GATEWAY_KEY_ENV])
            self.assertEqual(container.start_kwargs["env"][GATEWAY_KEY_ENV], "gateway-key-123")
            self.assertEqual(
                [mount.target for mount in container.start_kwargs["mounts"]],
                ["/agc/prompt.md", "/agc/pi-agent"],
            )
            self.assertIn("gateway-key-123", container.exec_kwargs["sensitive"])
            self.assertNotIn("gateway-key-123", " ".join(container.argv))
            models = (request.artifact_dir / "pi-agent" / "models.json").read_text()
            self.assertNotIn("gateway-key-123", models)
            self.assertIn("$MAGPIE_GATEWAY_KEY", models)
            executor_report = json.loads(
                (request.artifact_dir / "executor.json").read_text(encoding="utf-8")
            )
            self.assertEqual(executor_report["status"], "succeeded")
            self.assertNotIn("gateway-key-123", json.dumps(executor_report))
            self.assertTrue((request.artifact_dir / "changes.patch").is_file())

    def test_no_changes_is_reported_separately(self):
        # pi 正常结束但没有改动时返回 no_changes，不冒充成功。
        with TemporaryDirectory() as tmp:
            result, _ = self.run_executor(FakeContainer(), self.request(tmp), changed=False)
            self.assertEqual(result.status, "no_changes")
            self.assertIn("没有产生代码改动", result.error)

    def test_timeout_and_incomplete_events_are_failed(self):
        # 超时退出码和缺少 agent_settled 都不能当成成功。
        with TemporaryDirectory() as tmp:
            timeout_result, _ = self.run_executor(FakeContainer(exit_code=124), self.request(tmp))
            self.assertEqual(timeout_result.status, "timed_out")

        events = json.dumps({"type": "message_end", "message": {"role": "assistant"}}) + "\n"
        with TemporaryDirectory() as tmp:
            failed_result, _ = self.run_executor(FakeContainer(events=events), self.request(tmp))
            self.assertEqual(failed_result.status, "failed")
            self.assertIn("agent_settled", failed_result.error)

    def test_preflight_failure_returns_failed_and_closes_container(self):
        # 预检失败时保留错误，容器仍然被删除。
        with TemporaryDirectory() as tmp:
            container = FakeContainer()
            result, _ = self.run_executor(
                container,
                self.request(tmp),
                preflight=ExecutionError("容器预检失败：缺少 pi"),
            )
            self.assertEqual(result.status, "failed")
            self.assertIn("容器预检失败", result.error)
            self.assertTrue(container.closed)

    def test_version_or_request_mismatch_skips_container(self):
        # 快照版本与适配器不一致时直接失败，不启动容器。
        with TemporaryDirectory() as tmp:
            request = self.request(tmp)
            config = ExecutorConfig(
                adapter="pi",
                provider="magpie",
                model="dev-model",
                base_url="http://host.docker.internal:3425/v1",
                image="agc-pi:test",
                thinking="high",
                timeout_seconds=30,
                version="9.9.9",
            )
            mismatched = ExecutorRequest(
                task_id=request.task_id,
                round_id=request.round_id,
                round_number=request.round_number,
                attempt=request.attempt,
                workspace=request.workspace,
                base_sha=request.base_sha,
                prompt=request.prompt,
                config=config,
                artifact_dir=request.artifact_dir,
                secrets=request.secrets,
                api_key=request.api_key,
            )
            result, _ = self.run_executor(FakeContainer(), mismatched)
            self.assertEqual(result.status, "failed")
            self.assertIn("9.9.9", result.error)


class HostMappingTests(unittest.TestCase):
    def test_linux_host_gateway_mapping(self):
        # Linux 上 host.docker.internal 需要映射到宿主网关，其他地址不添加。
        with patch("agent_git_closure.execution.pi.platform.system", return_value="Linux"):
            self.assertEqual(
                pi_add_hosts("http://host.docker.internal:3425/v1"),
                ["host.docker.internal:host-gateway"],
            )
            self.assertEqual(pi_add_hosts("http://example.com/v1"), [])
        with patch("agent_git_closure.execution.pi.platform.system", return_value="Darwin"):
            self.assertEqual(pi_add_hosts("http://host.docker.internal:3425/v1"), [])


if __name__ == "__main__":
    unittest.main()
