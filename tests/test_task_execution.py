import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_git_closure.app.settings import Settings
from agent_git_closure.execution.container import TaskContainer, cleanup_stale_containers
from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.process import CommandResult, run_command
from agent_git_closure.execution.workspace import prepare_workspace


class FakeRunner:
    # 按顺序返回预设结果，并记录每次命令参数与环境。
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        if not self.results:
            raise AssertionError(f"未预设的命令：{args}")
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class ContainerTests(unittest.TestCase):
    def test_start_mounts_workspace_and_exec_writes_log(self):
        # 容器参数包含工作区挂载、任务标签、镜像和用户映射。
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "repo"
            workspace.mkdir()
            fake = FakeRunner(
                CommandResult(0, "27.0"),
                CommandResult(0, "container-id"),
                CommandResult(0, "ok\n"),
                CommandResult(0, ""),
            )
            with patch("agent_git_closure.execution.container.run_command", fake):
                container = TaskContainer(7, "node:22-bookworm")
                container.start(workspace)
                result = container.exec("npm test", 30, Path(tmp) / "logs" / "check-1.log")
                container.close()

            self.assertEqual(result.exit_code, 0)
            self.assertEqual(
                (Path(tmp) / "logs" / "check-1.log").read_text(encoding="utf-8"),
                "$ npm test\nok\n",
            )
            run_args = fake.calls[1][0]
            self.assertIn(f"{workspace.resolve()}:/workspace", run_args)
            self.assertIn("agc.task_id=7", run_args)
            self.assertIn("--user", run_args)
            self.assertEqual(run_args[-4], "node:22-bookworm")
            self.assertEqual(fake.calls[2][0][:3], ["docker", "exec", "--workdir"])
            self.assertEqual(fake.calls[-1][0], ["docker", "rm", "-f", container.name])

    def test_docker_probe_failure_stops_before_container(self):
        # Docker 不可用时直接失败，不尝试启动容器或回退到宿主机。
        fake = FakeRunner(CommandResult(1, "Cannot connect to the Docker daemon"))
        with patch("agent_git_closure.execution.container.run_command", fake):
            container = TaskContainer(7, "node:22")
            with self.assertRaisesRegex(ExecutionError, "Docker 不可用"):
                container.start(Path("/tmp/workspace"))
            container.close()
        self.assertEqual(len(fake.calls), 1)

    def test_start_failure_still_removes_container(self):
        # docker run 失败后仍尝试强制删除可能已创建的容器。
        fake = FakeRunner(
            CommandResult(0, "27.0"),
            CommandResult(1, "pull access denied"),
            CommandResult(0, ""),
        )
        with patch("agent_git_closure.execution.container.run_command", fake):
            container = TaskContainer(8, "missing:image")
            with self.assertRaisesRegex(ExecutionError, "容器启动失败"):
                container.start(Path("/tmp/workspace"))
            container.close()
        self.assertEqual(fake.calls[-1][0], ["docker", "rm", "-f", container.name])

    def test_timeout_is_written_to_log(self):
        # 检查超时时日志保留已有输出并标记超时。
        with TemporaryDirectory() as tmp:
            fake = FakeRunner(CommandResult(None, "partial\n", True))
            with patch("agent_git_closure.execution.container.run_command", fake):
                container = TaskContainer(9, "node:22")
                result = container.exec("sleep 10", 1, Path(tmp) / "check.log")
            text = (Path(tmp) / "check.log").read_text(encoding="utf-8")
        self.assertTrue(result.timed_out)
        self.assertIn("partial", text)
        self.assertIn("[agc] 命令超时", text)

    def test_cleanup_removes_containers_left_by_crashed_run(self):
        # 重跑前按任务标签删除遗留容器，避免两个容器同时操作一个工作区。
        fake = FakeRunner(CommandResult(0, "id1\nid2\n"), CommandResult(0, ""))
        with patch("agent_git_closure.execution.container.run_command", fake):
            cleanup_stale_containers(7)
        self.assertEqual(
            fake.calls[0][0],
            ["docker", "ps", "-aq", "--filter", "label=agc.task_id=7"],
        )
        self.assertEqual(fake.calls[1][0], ["docker", "rm", "-f", "id1", "id2"])

    def test_cleanup_without_containers_does_not_remove(self):
        # 没有遗留容器时只查询一次。
        fake = FakeRunner(CommandResult(0, ""))
        with patch("agent_git_closure.execution.container.run_command", fake):
            cleanup_stale_containers(7)
        self.assertEqual(len(fake.calls), 1)

    def test_cleanup_failure_stops_before_workspace(self):
        # 无法确认或删除遗留容器时直接失败，不和未知容器并行执行。
        fake = FakeRunner(CommandResult(1, "Cannot connect to the Docker daemon"))
        with patch("agent_git_closure.execution.container.run_command", fake):
            with self.assertRaisesRegex(ExecutionError, "检查遗留任务容器失败"):
                cleanup_stale_containers(7)


class WorkspaceTests(unittest.TestCase):
    def test_clone_records_branch_and_sha_and_removes_askpass(self):
        # 克隆后读取默认分支和基线提交，临时 askpass 脚本不能留在磁盘上。
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = FakeRunner(
                CommandResult(0, "Cloning into 'repo'..."),
                CommandResult(0, "main\n"),
                CommandResult(0, "abc123\n"),
                CommandResult(0, ""),
            )
            settings = Settings(github_token="secret-token")
            with patch("agent_git_closure.execution.workspace.run_command", fake):
                prepared = prepare_workspace(settings, 3, "example/project", root=root)

            self.assertEqual(prepared.path, (root / "tasks" / "3" / "repo").resolve())
            self.assertEqual(prepared.base_branch, "main")
            self.assertEqual(prepared.base_sha, "abc123")
            clone_args, clone_options = fake.calls[0]
            self.assertEqual(
                clone_args[:5],
                ["git", "clone", "--depth", "1", "https://github.com/example/project.git"],
            )
            self.assertEqual(clone_options["env"]["AGC_GIT_TOKEN"], "secret-token")
            self.assertFalse((root / "tasks" / "3" / "askpass.sh").exists())
            self.assertEqual(
                fake.calls[3][0],
                ["git", "checkout", "-b", "agc/task-3"],
            )

    def test_clone_failure_is_reported_and_does_not_keep_askpass(self):
        # 检出失败时给出可读错误，临时凭据脚本仍然删除。
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = FakeRunner(CommandResult(1, "fatal: repository not found"))
            settings = Settings(github_token="secret-token")
            with patch("agent_git_closure.execution.workspace.run_command", fake):
                with self.assertRaisesRegex(ExecutionError, "检出仓库失败"):
                    prepare_workspace(settings, 4, "example/missing", root=root)
            self.assertFalse((root / "tasks" / "4" / "askpass.sh").exists())

    def test_clone_timeout_is_reported(self):
        # git 超时同样作为执行错误返回。
        with TemporaryDirectory() as tmp:
            fake = FakeRunner(CommandResult(None, "partial", True))
            with patch("agent_git_closure.execution.workspace.run_command", fake):
                with self.assertRaisesRegex(ExecutionError, "检出仓库超时"):
                    prepare_workspace(
                        Settings(github_token=None),
                        5,
                        "example/project",
                        root=Path(tmp),
                    )


class ProcessTests(unittest.TestCase):
    def test_sensitive_output_is_replaced(self):
        # 子进程输出里的令牌在返回前被替换，不进入错误提示或报告。
        result = run_command(
            [sys.executable, "-c", "print('token-abc')"],
            timeout=10,
            sensitive=("token-abc",),
        )
        self.assertEqual(result.exit_code, 0)
        self.assertNotIn("token-abc", result.output)
        self.assertIn("***", result.output)

    def test_timeout_returns_result_instead_of_raising(self):
        # 检查命令超时由调用方记为任务失败，不抛出未捕获异常。
        result = run_command(
            [sys.executable, "-c", "import time; time.sleep(2)"],
            timeout=0.2,
        )
        self.assertTrue(result.timed_out)
        self.assertIsNone(result.exit_code)

    def test_missing_program_raises_execution_error(self):
        # 缺少 git 或 docker 时给出明确的中文错误。
        with self.assertRaisesRegex(ExecutionError, "找不到程序"):
            run_command(["agc-command-that-does-not-exist"], timeout=1)


if __name__ == "__main__":
    unittest.main()
