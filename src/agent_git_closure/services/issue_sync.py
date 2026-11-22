import logging
import threading
from datetime import timedelta

import psycopg
from pydantic import ValidationError

from agent_git_closure.db.connection import DatabaseError
from agent_git_closure.db.issue_store import IssueStore
from agent_git_closure.integrations.github.client import GitHubClient, GitHubError
from agent_git_closure.integrations.github.models import Repository

logger = logging.getLogger(__name__)


def sync_repository(
    client: GitHubClient,
    store: IssueStore,
    repository: Repository,
    *,
    full: bool = False,
    only_pending: bool = False,
    stop: threading.Event | None = None,
) -> dict:
    # 持有仓库会话锁，全部分页成功后才推进独立进度；调用前须登记同步请求。
    result = {"repository": repository.full_name, "fetched": 0, "changed": 0}
    with store.sync_lock(repository) as acquired:
        if not acquired:
            return {**result, "status": "busy"}
        state = store.sync_state(repository)
        if only_pending and state.requested == state.completed:
            return {**result, "status": "idle"}
        since = None
        if state.cursor is not None and not full:
            since = state.cursor - timedelta(seconds=store.settings.issue_sync_overlap_seconds)
        logger.info(
            "开始同步：仓库=%s 模式=%s since=%s",
            repository.full_name,
            "全量" if since is None else "增量",
            since,
        )
        # API 请求发生在数据库事务之外，取消或任意分页失败都不推进进度。
        pages = iter(client.issue_pages(repository, since))
        while True:
            if stop is not None and stop.is_set():
                return {**result, "status": "cancelled"}
            try:
                issues = next(pages)
            except StopIteration:
                break
            if stop is not None and stop.is_set():
                return {**result, "status": "cancelled"}
            result["changed"] += store.save_issue_page(repository, issues)
            result["fetched"] += len(issues)
        if stop is not None and stop.is_set():
            return {**result, "status": "cancelled"}
        store.finish_sync(repository, state)
    logger.info(
        "同步完成：仓库=%s 获取=%s 变更=%s 进度=%s",
        repository.full_name,
        result["fetched"],
        result["changed"],
        state.started_at.isoformat(),
    )
    return {**result, "status": "completed", "cursor": state.started_at.isoformat()}


class SyncWorker:
    # 内存通知只负责唤醒，仓库请求及扫描进度均持久化在 PostgreSQL。

    def __init__(self, client: GitHubClient, store: IssueStore, repositories: list[Repository]):
        # 由 CLI 持有并关闭线程，HTTP 接收器只调用 notify，不执行列表 API 请求。
        self.client = client
        self.store = store
        self.repositories = repositories
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="issue-sync")

    def start(self) -> None:
        # 每次启动都请求补偿，首次无进度的仓库自动全量同步。
        for repository in self.repositories:
            self.store.request_sync(repository)
        self.thread.start()
        self.notify()

    def notify(self) -> None:
        # 连续事件共享一个唤醒标志，实际领取的请求计数在开始扫描时读取。
        self.wake.set()

    def close(self) -> None:
        # 唤醒等待中的线程，正在进行的请求在超时或当前页返回后退出。
        self.stop.set()
        self.wake.set()
        self.thread.join()

    def run(self) -> None:
        # 无事件时一直等待，不按时间间隔请求 GitHub；失败留给后续触发重试。
        while not self.stop.is_set():
            self.wake.wait()
            self.wake.clear()
            for repository in self.repositories:
                if self.stop.is_set():
                    return
                try:
                    result = sync_repository(
                        self.client, self.store, repository, only_pending=True, stop=self.stop
                    )
                    if result["status"] == "busy" and not self.stop.wait(1):
                        # 只等待已有同步释放数据库锁，不将待处理请求搁置到下一条 webhook。
                        self.notify()
                except (GitHubError, DatabaseError, psycopg.Error, ValidationError, OSError) as exc:
                    # 数据库或校验错误可能携带外部正文，仅可信业务错误允许展示详情。
                    reason = (
                        str(exc)
                        if isinstance(exc, (GitHubError, DatabaseError))
                        else type(exc).__name__
                    )
                    logger.error(
                        "后台同步失败：%s（%s）；进度未推进，可手动 sync、新事件触发或重启后重试。",
                        repository.full_name,
                        reason,
                    )
