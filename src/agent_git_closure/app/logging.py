import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from agent_git_closure.app.settings import Settings


class SafeFormatter(logging.Formatter):
    # 在终端和文件输出前替换已配置密钥，并阻止外部换行伪造日志。

    def __init__(self, secrets: list[str]) -> None:
        # 先替换较长密钥，避免短值打断长值后留下部分内容。
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s", "%Y-%m-%d %H:%M:%S")
        self.secrets = sorted(set(filter(None, secrets)), key=len, reverse=True)

    def format(self, record: logging.LogRecord) -> str:
        # 不格式化异常堆栈，调用方只传可展示的错误原因。
        message = record.getMessage()
        for secret in self.secrets:
            message = message.replace(secret, "[已隐藏]")
        # 只修改副本，避免多个处理器相互影响。
        safe = logging.makeLogRecord(record.__dict__.copy())
        safe.msg = message.replace("\r", r"\r").replace("\n", r"\n")
        safe.args = ()
        safe.exc_info = safe.exc_text = safe.stack_info = None
        return super().format(safe)


class DailyFileHandler(logging.Handler):
    # 每条记录按本地日期追加文件，不重命名其他进程正在使用的日志。

    def __init__(self, directory: Path, prefix: str) -> None:
        # 提前检查目录和当日日志可写，避免服务运行后才发现不能记录。
        super().__init__()
        self.directory = directory
        self.prefix = prefix
        directory.mkdir(parents=True, exist_ok=True)
        with self.path_for(datetime.now().timestamp()).open("a", encoding="utf-8"):
            pass

    def path_for(self, created: float) -> Path:
        # 使用记录产生时的本地日期，跨天无需等待定时任务。
        date = datetime.fromtimestamp(created).strftime("%Y_%m_%d")
        return self.directory / f"{self.prefix}_{date}.log"

    def emit(self, record: logging.LogRecord) -> None:
        # 单次追加并关闭文件，文件错误交给命令入口处理。
        with self.path_for(record.created).open("a", encoding="utf-8") as stream:
            stream.write(self.format(record) + "\n")


@contextmanager
def runtime_logging(settings: Settings) -> Iterator[None]:
    # CLI 持有处理器生命周期，不接管 Agno 等第三方库的日志。
    secrets = [
        value.get_secret_value()
        for value in (
            settings.github_token,
            settings.github_webhook_secret,
            settings.database_password,
            settings.openai_api_key,
        )
        if value is not None
    ]
    formatter = SafeFormatter(secrets)
    configured = []
    try:
        for name, prefix in (
            ("agent_git_closure", "app"),
            ("agent_git_closure.forward", "gh_webhook"),
        ):
            logger = logging.getLogger(name)
            previous = (logger.handlers[:], logger.level, logger.propagate)
            file_handler = DailyFileHandler(settings.log_directory, prefix)
            console = logging.StreamHandler(sys.stderr)
            for handler in (file_handler, console):
                handler.setFormatter(formatter)
            configured.append((logger, previous, [file_handler, console]))
            logger.handlers = [file_handler, console]
            logger.setLevel(logging.INFO)
            logger.propagate = False
        yield
    finally:
        # 支持同一进程重复调用 CLI，并恢复测试或宿主程序原有的日志配置。
        for logger, (handlers, level, propagate), owned in reversed(configured):
            logger.handlers = handlers
            logger.setLevel(level)
            logger.propagate = propagate
            for handler in owned:
                handler.close()
