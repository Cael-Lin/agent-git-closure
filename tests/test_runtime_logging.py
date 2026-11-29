import io
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from pydantic import SecretStr

from agent_git_closure.app.cli import main
from agent_git_closure.app.logging import DailyFileHandler, SafeFormatter, runtime_logging
from agent_git_closure.app.settings import Settings
from agent_git_closure.integrations.github.forwarding import forward_webhooks, stop_forwarder


class RuntimeLoggingTests(unittest.TestCase):
    def setUp(self):
        # 日志只写临时目录，不改现有运行日志。
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.settings = Settings(
            _env_file=None,
            log_directory=self.directory,
            github_webhook_secret=SecretStr("webhook-secret"),
            GITHUB_TOKEN=SecretStr("token-secret"),
            database_password=SecretStr("db-secret"),
            OPENAI_API_KEY=SecretStr("model-secret"),
            pi_api_key=SecretStr("pi-secret"),
        )

    def test_daily_filename_switches_at_local_midnight_and_appends_on_restart(self):
        # 使用日志记录时间模拟午夜，重建处理器后同日内容继续追加。
        first = datetime(2026, 1, 1, 23, 59, 59).timestamp()
        second = datetime(2026, 1, 2, 0, 0, 0).timestamp()
        for created, message in [(first, "跨天前"), (second, "跨天后"), (second, "重启后")]:
            handler = DailyFileHandler(self.directory, "app")
            try:
                record = logging.LogRecord("test", logging.INFO, "", 0, message, (), None)
                record.created = created
                handler.handle(record)
            finally:
                handler.close()
        self.assertEqual((self.directory / "app_2026_01_01.log").read_text(), "跨天前\n")
        self.assertEqual((self.directory / "app_2026_01_02.log").read_text(), "跨天后\n重启后\n")

    def test_console_files_separation_redaction_and_handler_cleanup(self):
        # 两类日志分文件，密钥和外部换行处理在写终端前也生效。
        app = logging.getLogger("agent_git_closure")
        original = (app.handlers[:], app.level, app.propagate)
        with patch("sys.stderr", new_callable=io.StringIO) as console:
            for _ in range(2):
                with runtime_logging(self.settings):
                    app.info(
                        "应用 token-secret webhook-secret db-secret model-secret pi-secret"
                        "\n伪造新行"
                    )
                    logging.getLogger("agent_git_closure.forward").info("扩展输出 webhook-secret")
            terminal = console.getvalue()
        suffix = datetime.now().strftime("%Y_%m_%d.log")
        app_text = (self.directory / f"app_{suffix}").read_text()
        forward_text = (self.directory / f"gh_webhook_{suffix}").read_text()
        for secret in (
            "token-secret",
            "webhook-secret",
            "db-secret",
            "model-secret",
            "pi-secret",
        ):
            self.assertNotIn(secret, app_text + forward_text + terminal)
        self.assertEqual(app_text.count("应用"), 2)
        self.assertNotIn("扩展输出", app_text)
        self.assertNotIn("应用", forward_text)
        self.assertEqual(forward_text.count("扩展输出"), 2)
        self.assertIn(r"\n伪造新行", app_text)
        self.assertEqual((app.handlers, app.level, app.propagate), original)

    def test_tracebacks_and_external_newlines_cannot_bypass_redaction(self):
        # 即使调用方误传异常对象，也不把堆栈和数据库正文写入文件。
        formatter = SafeFormatter(["private-token"])
        try:
            raise RuntimeError("private-token traceback-body")
        except RuntimeError:
            record = logging.LogRecord(
                "test", logging.ERROR, "", 0, "private-token\r\n内容", (), sys.exc_info()
            )
        text = formatter.format(record)
        self.assertNotIn("private-token", text)
        self.assertNotIn("traceback-body", text)
        self.assertNotIn("\n", text)

    def test_unwritable_directory_fails_and_restores_logger(self):
        # 日志路径是文件时明确失败，不留下半初始化的处理器。
        app = logging.getLogger("agent_git_closure")
        original = app.handlers[:]
        path = self.directory / "occupied"
        path.write_text("existing")
        with self.assertRaises(OSError):
            with runtime_logging(self.settings.model_copy(update={"log_directory": path})):
                self.fail("不可写目录不应启动")
        self.assertEqual(app.handlers, original)
        self.assertEqual(path.read_text(), "existing")

    def test_forward_streams_outputs_redacts_secret_and_preserves_nonzero_exit(self):
        # 通过替身验证官方扩展日志，测试不连接 GitHub。
        process = Mock(stdout=io.StringIO("连接成功\nwarning: webhook-secret\n"))
        process.wait.return_value = 7
        with (
            runtime_logging(self.settings),
            patch(
                "agent_git_closure.integrations.github.forwarding.subprocess.Popen",
                return_value=process,
            ) as spawn,
            patch("agent_git_closure.integrations.github.forwarding.stop_forwarder") as cleanup,
        ):
            self.assertEqual(forward_webhooks(self.settings, "example/project", 8001), 7)
        arguments = spawn.call_args.args[0]
        self.assertIn("http://127.0.0.1:8001/webhooks/github", arguments)
        self.assertEqual(arguments[-1], "webhook-secret")
        cleanup.assert_called_once_with(process)
        self.assertTrue(process.stdout.closed)
        log = next(self.directory.glob("gh_webhook_*.log")).read_text()
        self.assertIn("连接成功", log)
        self.assertIn("退出码=7", log)
        self.assertNotIn("webhook-secret", log)

    @unittest.skipUnless(os.name == "posix", "可执行脚本替身仅适用于 POSIX")
    def test_forward_collects_real_subprocess_stdout_and_stderr(self):
        # 用本地可执行脚本验证真实管道读写，避免只验证 Popen 替身。
        executable = self.directory / "gh"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "print('stdout-line', flush=True)\n"
            "print('stderr-line', file=sys.stderr, flush=True)\n"
            "sys.exit(3)\n"
        )
        executable.chmod(0o700)
        with (
            runtime_logging(self.settings),
            patch.dict(os.environ, {"PATH": str(self.directory) + os.pathsep + os.environ["PATH"]}),
        ):
            self.assertEqual(forward_webhooks(self.settings, "example/project", 8000), 3)
        log = next(self.directory.glob("gh_webhook_*.log")).read_text()
        self.assertIn("stdout-line", log)
        self.assertIn("stderr-line", log)
        self.assertIn("退出码=3", log)

    def test_forward_interrupt_closes_own_process(self):
        # 读取扩展输出期间取消，也必须清理子进程和管道。
        process = Mock()
        process.stdout.__iter__ = Mock(side_effect=KeyboardInterrupt)
        with (
            patch(
                "agent_git_closure.integrations.github.forwarding.subprocess.Popen",
                return_value=process,
            ),
            patch("agent_git_closure.integrations.github.forwarding.stop_forwarder") as cleanup,
        ):
            with self.assertRaises(KeyboardInterrupt):
                forward_webhooks(self.settings, "example/project", 8000)
        cleanup.assert_called_once_with(process)
        process.stdout.close.assert_called_once()

    @unittest.skipUnless(os.name == "posix", "进程组回收仅适用于 POSIX")
    def test_stop_terminates_real_child_process(self):
        # 使用本地 Python 子进程验证终止，不启动真实转发工具。
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
        )
        self.addCleanup(lambda: process.poll() is None and process.kill())
        stop_forwarder(process)
        self.assertIsNotNone(process.poll())

    @unittest.skipUnless(os.name == "posix", "进程组回收仅适用于 POSIX")
    def test_stop_escalates_after_timeout(self):
        # 扩展不响应终止信号时，在限时等待后强制结束。
        process = Mock(pid=12345)
        process.wait.side_effect = [subprocess.TimeoutExpired("gh", 10), 0]
        with patch("agent_git_closure.integrations.github.forwarding.os.killpg") as kill:
            stop_forwarder(process)
        self.assertEqual(kill.call_count, 2)
        self.assertEqual([call.kwargs["timeout"] for call in process.wait.call_args_list], [10, 5])

    @unittest.skipUnless(os.name == "posix", "进程组回收仅适用于 POSIX")
    def test_stop_timeout_hides_command_and_still_closes_pipe(self):
        # 强制结束也超时时，错误不能泄露参数，管道仍需关闭。
        process = Mock(stdout=io.StringIO(""), pid=12345)
        process.wait.side_effect = [
            0,
            subprocess.TimeoutExpired("gh --secret private-token", 10),
            subprocess.TimeoutExpired("gh --secret private-token", 5),
        ]
        with (
            patch(
                "agent_git_closure.integrations.github.forwarding.subprocess.Popen",
                return_value=process,
            ),
            patch("agent_git_closure.integrations.github.forwarding.os.killpg"),
        ):
            with self.assertRaises(OSError) as caught:
                forward_webhooks(self.settings, "example/project", 8000)
        self.assertNotIn("private-token", str(caught.exception))
        self.assertIn("限时内退出", str(caught.exception))
        self.assertTrue(process.stdout.closed)

    def test_forward_cli_does_not_require_database_and_passes_exit_code(self):
        # 包装转发仅依赖平台工具和 secret，不应检查数据库或模型。
        settings = self.settings.model_copy(update={"github_repositories": ["example/project"]})
        with (
            patch("sys.argv", ["agent-git-closure", "issues", "forward"]),
            patch("agent_git_closure.app.cli.Settings", wraps=Settings, return_value=settings),
            patch(
                "agent_git_closure.integrations.github.forwarding.forward_webhooks", return_value=9
            ) as forward,
            patch("agent_git_closure.db.issue_store.IssueStore.check_ready") as database,
        ):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(caught.exception.code, 9)
        database.assert_not_called()
        forward.assert_called_once_with(settings, "example/project", 8000)

    def test_forward_cli_rejects_ambiguous_repositories(self):
        # 多仓库配置必须明确选择，避免无意为错误仓库创建开发 webhook。
        settings = self.settings.model_copy(
            update={"github_repositories": ["example/project", "example/other"]}
        )
        with (
            patch("sys.argv", ["agent-git-closure", "issues", "forward"]),
            patch("agent_git_closure.app.cli.Settings", wraps=Settings, return_value=settings),
            patch("agent_git_closure.integrations.github.forwarding.forward_webhooks") as forward,
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(caught.exception.code, 2)
        forward.assert_not_called()


if __name__ == "__main__":
    unittest.main()
