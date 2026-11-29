import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from agent_git_closure.app.settings import Settings
from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.process import CommandResult
from agent_git_closure.services.task_run import create_task, run_task


class FakeTask:
    # 提供任务服务用到的字段和输出方法。
    def __init__(self, **values):
        self.__dict__.update(values)

    def to_dict(self):
        return dict(self.__dict__)


class FakeStore:
    # 替代真实存储，记录领取、上下文、结束和查询结果。
    def __init__(self, task):
        self.task = task
        self.claimed = []
        self.contexts = []
        self.finished = []

    def get(self, _task_id):
        return self.task

    def claim(self, _task_id, owner, lease_seconds):
        self.claimed.append((owner, lease_seconds))
        self.task.status = "running"
        return self.task

    def record_context(self, *args):
        self.contexts.append(args)

    def finish(self, task_id, owner, status, error, report_path):
        self.finished.append((task_id, owner, status, error, report_path))
        self.task.status = status
        self.task.error = error
        self.task.report_path = report_path
        return True


class FakeContainer:
    # 替代 Docker 容器，按命令返回预设退出码。
    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.commands = []
        self.closed = False

    def start(self, workspace):
        self.workspace = workspace

    def exec(self, command, timeout, log_path):
        self.commands.append(command)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(f"output: {command}\n", encoding="utf-8")
        exit_code = self.outcomes[command]
        return CommandResult(exit_code, f"output: {command}\n")

    def close(self):
        self.closed = True


class CreateTaskTests(unittest.TestCase):
    def test_invalid_input_is_rejected_before_database(self):
        # 参数问题在进入数据库前失败，并给出可直接修正的中文提示。
        settings = Settings()
        cases = [
            (("bad-repo", 1, "node:22", ["true"], 30), "owner/repo"),
            (("example/project", 0, "node:22", ["true"], 30), "issue 编号"),
            (("example/project", 1, "", ["true"], 30), "镜像名称"),
            (("example/project", 1, "node:22", ["  "], 30), "检查命令"),
            (("example/project", 1, "node:22", ["true"], 0), "超时时间"),
        ]
        for arguments, message in cases:
            with self.subTest(arguments=arguments):
                with self.assertRaisesRegex(ExecutionError, message):
                    create_task(settings, *arguments)


class RunTaskTests(unittest.TestCase):
    def task(self):
        # 构造只包含服务实际读取字段的任务。
        return FakeTask(
            id=1,
            flow="baseline",
            repository="example/project",
            issue_number=8,
            issue_title="示例问题",
            image="node:22-bookworm",
            checks=["first", "second", "third"],
            check_timeout_seconds=30,
        )

    def run_with(self, store, container=None, workspace=None, error=None):
        # 用替身执行任务，返回结果和写入的报告。
        workspace = workspace or SimpleNamespace(
            path=Path("/tmp/agc/repo"), base_branch="main", base_sha="abc123"
        )
        patches = [
            patch("agent_git_closure.services.task_run.TaskStore", return_value=store),
            patch("agent_git_closure.services.task_run.cleanup_stale_containers"),
            patch(
                "agent_git_closure.services.task_run.prepare_workspace",
                return_value=workspace,
                side_effect=error,
            ),
        ]
        if container is not None:
            patches.append(
                patch(
                    "agent_git_closure.services.task_run.TaskContainer",
                    return_value=container,
                )
            )
        with TemporaryDirectory() as tmp:
            with ExitStack() as stack:
                for patcher in patches:
                    stack.enter_context(patcher)
                result = run_task(Settings(github_token=None), 1, workspace_root=Path(tmp))
            report = json.loads(
                (Path(tmp) / "tasks" / "1" / "report.json").read_text(encoding="utf-8")
            )
        return result, report

    def test_failed_check_stops_later_checks_and_finishes_failed(self):
        # 第二条检查失败后不再执行第三条，报告和任务状态都保留失败原因。
        store = FakeStore(self.task())
        container = FakeContainer({"first": 0, "second": 1, "third": 0})
        result, report = self.run_with(store, container)

        self.assertEqual(container.commands, ["first", "second"])
        self.assertTrue(container.closed)
        self.assertEqual(result["task"]["status"], "failed")
        self.assertEqual(len(report["checks"]), 2)
        self.assertIn("退出码 1", report["error"])
        self.assertEqual(report["base_sha"], "abc123")
        self.assertEqual(store.contexts[0][2:], (str(Path("/tmp/agc/repo")), "main", "abc123"))
        self.assertEqual(store.finished[0][2], "failed")
        self.assertTrue(store.finished[0][4].endswith("report.json"))

    def test_all_checks_passing_finishes_succeeded(self):
        # 全部检查通过时任务成功，三条命令都执行并关闭容器。
        store = FakeStore(self.task())
        container = FakeContainer({"first": 0, "second": 0, "third": 0})
        result, report = self.run_with(store, container)

        self.assertEqual(container.commands, ["first", "second", "third"])
        self.assertEqual(result["task"]["status"], "succeeded")
        self.assertEqual(report["status"], "succeeded")
        self.assertEqual(len(report["checks"]), 3)
        self.assertIsNone(report["error"])

    def test_agent_flow_is_rejected_before_claim(self):
        # 基线入口不执行 agent 任务，也不领取租约。
        store = FakeStore(self.task())
        store.task.flow = "agent"
        with patch("agent_git_closure.services.task_run.TaskStore", return_value=store):
            with self.assertRaisesRegex(ExecutionError, "agent 流程"):
                run_task(Settings(github_token=None), 1, workspace_root=Path("/tmp"))
        self.assertEqual(store.claimed, [])

    def test_workspace_failure_marks_failed_without_starting_container(self):
        # 检出失败时不创建容器，任务和报告仍记录失败原因。
        store = FakeStore(self.task())
        result, report = self.run_with(
            store, error=ExecutionError("检出仓库失败：fatal: repository not found")
        )

        self.assertEqual(result["task"]["status"], "failed")
        self.assertIn("检出仓库失败", report["error"])
        self.assertEqual(report["checks"], [])
        self.assertEqual(store.finished[0][2], "failed")
        self.assertEqual(store.finished[0][3], "检出仓库失败：fatal: repository not found")


if __name__ == "__main__":
    unittest.main()
