import hashlib
import hmac
import json
import logging
import re
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
from pydantic import ValidationError

from agent_git_closure.db.connection import DatabaseError
from agent_git_closure.db.issue_store import IssueStore
from agent_git_closure.integrations.github.models import Issue, Repository

logger = logging.getLogger(__name__)


def create_webhook_server(
    store: IssueStore,
    repositories: list[Repository],
    secret: str,
    port: int = 8000,
    notify_sync: Callable[[], None] | None = None,
) -> ThreadingHTTPServer:
    # 创建本地 HTTP 接收器，由调用方启动服务并在退出时关闭。
    if not secret.strip():
        raise ValueError("接收 webhook 必须配置 AGC_GITHUB_WEBHOOK_SECRET")
    # 登记信息来自启动时的 API 查询，不能由回调正文自行扩大接收范围。
    registered = {repository.id: repository for repository in repositories}

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            # 限制单个客户端读取时间，避免连接一直占用线程。
            self.request.settimeout(10)
            self.event_details = ""
            super().setup()

        def log_message(self, format: str, *args) -> None:
            # 使用固定处理结果日志，不输出默认访问日志中的原始路径和请求行。
            pass

        def reply(self, status: int, message: str) -> None:
            # 记录已完成的处理结果，再返回固定格式的中文 JSON 响应。
            level = logging.INFO if status < 400 else logging.WARNING
            logger.log(
                level, "webhook 处理结果：HTTP=%s 结果=%s%s", status, message, self.event_details
            )
            body = json.dumps({"message": message}, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            # 先验证签名与事件身份，再原子落库并确认接收。
            if self.path != "/webhooks/github":
                self.reply(404, "回调路径不存在")
                return
            # 只按明确的正文长度读取，并限制大小，避免连接或内存被长期占用。
            if self.headers.get("Transfer-Encoding"):
                self.reply(400, "不支持 Transfer-Encoding")
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.reply(400, "Content-Length 无效")
                return
            if not 0 < size <= 2 * 1024 * 1024:
                self.reply(413, "请求正文必须介于 1 字节与 2 MiB 之间")
                return
            try:
                body = self.rfile.read(size)
            except TimeoutError:
                self.reply(408, "读取请求超时")
                return
            if len(body) != size:
                self.reply(400, "请求正文不完整")
                return
            # 签名针对原始字节；先验签再解析 JSON，比较时避免逐字节提前返回。
            signature = self.headers.get("X-Hub-Signature-256", "")
            expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            if not re.fullmatch(r"sha256=[0-9a-f]{64}", signature) or not hmac.compare_digest(
                signature, expected
            ):
                self.reply(401, "webhook 签名无效")
                return
            event = self.headers.get("X-GitHub-Event")
            if event == "ping":
                self.reply(200, "pong")
                return
            if event != "issues":
                self.reply(200, "忽略未订阅事件")
                return
            delivery_id = self.headers.get("X-GitHub-Delivery", "")
            if not 0 < len(delivery_id) <= 200:
                self.reply(400, "缺少有效的 X-GitHub-Delivery")
                return
            try:
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError
                if payload.get("action") not in {"opened", "edited", "closed", "reopened"}:
                    self.reply(200, "忽略未处理的 issue action")
                    return
                repository = Repository.model_validate(payload.get("repository"))
                if repository.id not in registered:
                    self.reply(403, "仓库未登记")
                    return
                raw_issue = payload.get("issue")
                if not isinstance(raw_issue, dict):
                    raise ValueError
                # PR 与 issue 的编号体系相关，额外检查标记，避免把 PR 当成问题保存。
                if "pull_request" in raw_issue:
                    self.reply(200, "忽略 pull request")
                    return
                issue = Issue.model_validate(raw_issue)
                self.event_details = (
                    f" 仓库={registered[repository.id].full_name} issue=#{issue.number}"
                    f" action={payload['action']} delivery={delivery_id}"
                )
            except (ValueError, ValidationError):
                self.reply(400, "webhook 正文格式无效")
                return
            try:
                # 返回时事务已经提交；失败则不确认接收，保留重投后再次入库的机会。
                inserted = store.save_delivery(registered[repository.id], issue, delivery_id)
            except (psycopg.Error, DatabaseError, OSError) as exc:
                logger.error(
                    "webhook 持久化失败：类型=%s SQLSTATE=%s%s",
                    type(exc).__name__,
                    getattr(exc, "sqlstate", None) or "无",
                    self.event_details,
                )
                self.reply(503, "持久化失败，请重投此事件")
                return
            # 同步请求已经落库；通知只唤醒线程，不在 HTTP 请求里访问列表 API。
            if inserted and notify_sync is not None:
                notify_sync()
            # 重复 delivery 也确认接收，不再改写快照或增加同步请求。
            self.reply(202, "已保存" if inserted else "已接收过此事件")

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
