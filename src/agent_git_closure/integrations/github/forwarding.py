import logging
import os
import signal
import subprocess

from agent_git_closure.app.settings import Settings

logger = logging.getLogger("agent_git_closure.forward")


def stop_forwarder(process: subprocess.Popen) -> None:
    # 只清理本命令创建的进程组，避免 gh 退出后扩展子进程继续占用连接。
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        elif process.poll() is None:
            process.terminate()
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # TimeoutExpired 带有完整启动参数，改为不含 secret 的错误。
            raise OSError("GitHub webhook 转发进程未能在限时内退出") from None


def forward_webhooks(settings: Settings, repository: str, port: int) -> int:
    # 包装官方转发命令并逐行记录输出，正常退出时沿用其退出码。
    secret = settings.github_webhook_secret
    if secret is None or not secret.get_secret_value().strip():
        raise ValueError("转发 webhook 必须配置 AGC_GITHUB_WEBHOOK_SECRET")
    url = f"http://127.0.0.1:{port}/webhooks/github"
    logger.info("启动 GitHub webhook 转发：仓库=%s 地址=%s", repository, url)
    # 使用参数数组，不经过 Shell；完整参数含 secret，禁止写入日志。
    try:
        process = subprocess.Popen(
            [
                "gh",
                "webhook",
                "forward",
                "--repo",
                repository,
                "--events",
                "issues",
                "--url",
                url,
                "--secret",
                secret.get_secret_value(),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=os.name == "posix",
        )
    except OSError:
        logger.error("无法启动 gh；请检查 GitHub CLI 和 cli/gh-webhook 扩展是否安装")
        raise OSError("无法启动 gh；请检查 GitHub CLI 和 cli/gh-webhook 扩展是否安装") from None
    try:
        assert process.stdout is not None
        for line in process.stdout:
            logger.info("gh-webhook：%s", line.rstrip("\r\n"))
        code = process.wait()
        if code:
            logger.error("GitHub webhook 转发退出：退出码=%s", code)
        else:
            logger.info("GitHub webhook 转发已结束：退出码=0")
        # 信号终止转换为常见的 Shell 退出码约定。
        return code if code >= 0 else 128 - code
    except KeyboardInterrupt:
        logger.info("收到停止请求，正在关闭 GitHub webhook 转发")
        raise
    finally:
        try:
            stop_forwarder(process)
        finally:
            if process.stdout is not None:
                process.stdout.close()
