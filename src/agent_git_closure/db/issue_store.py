from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb

from agent_git_closure.app.settings import Settings
from agent_git_closure.db.connection import DatabaseError, connect_database
from agent_git_closure.db.migrate import verify_versions
from agent_git_closure.integrations.github.models import Issue, Repository

INSTANCE = "https://github.com"


@dataclass(frozen=True)
class SyncState:
    # 一次扫描领取的请求版本和时间边界，不代表扫描期间新来的请求。
    cursor: datetime | None
    requested: int
    completed: int
    started_at: datetime


@dataclass(frozen=True)
class StoredIssue:
    # 从快照表读取的仓库全名、问题编号和已校验的问题内容。
    repository: str
    number: int
    issue: Issue


class IssueStore:
    # 在 PostgreSQL 中保存仓库、issue 快照和投递去重记录。

    def __init__(self, settings: Settings) -> None:
        # 保留连接配置，不在业务启动时创建或修改表。
        self.settings = settings

    def connect(self) -> AbstractContextManager[psycopg.Connection]:
        # 为一次操作创建事务连接，退出时释放资源。
        return connect_database(self.settings)

    def check_ready(self) -> None:
        # 确认已显式迁移到程序要求的数据库版本。
        try:
            with self.connect() as connection:
                verify_versions(connection, require_all=True)
        except psycopg.errors.UndefinedTable:
            raise DatabaseError("数据库尚未初始化；请先执行 db migrate") from None

    @staticmethod
    def _repository(connection: psycopg.Connection, repository: Repository) -> None:
        # 按稳定仓库 ID 更新展示名称，仓库改名不改变快照和同步进度身份。
        connection.execute(
            """INSERT INTO agc_repositories (instance, repository_id, full_name) VALUES (%s, %s, %s)
               ON CONFLICT(instance, repository_id) DO UPDATE SET full_name=excluded.full_name""",
            (INSTANCE, repository.id, repository.full_name),
        )

    @staticmethod
    def _issue(connection: psycopg.Connection, repository_id: int, issue: Issue) -> int:
        # 写入不早于现有记录的快照，返回实际新增或更新的行数。
        # 时间比较和内容比较都在同一条 SQL 内完成，避免并发读写之间出现空档。
        # 同一更新时间允许内容变化；完全相同或时间更早的快照不更新。
        return connection.execute(
            """INSERT INTO agc_issues (instance, repository_id, number, updated_at, snapshot)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT(instance, repository_id, number) DO UPDATE SET
                   updated_at=excluded.updated_at, snapshot=excluded.snapshot
               WHERE excluded.updated_at >= agc_issues.updated_at
                   AND excluded.snapshot IS DISTINCT FROM agc_issues.snapshot""",
            (
                INSTANCE,
                repository_id,
                issue.number,
                issue.updated_at,
                Jsonb(issue.model_dump(mode="json")),
            ),
        ).rowcount

    @staticmethod
    def _delivery(
        connection: psycopg.Connection, repository_id: int, issue_number: int, delivery_id: str
    ) -> bool:
        # 插入 delivery，新增时返回 True；重复身份不一致则报错。
        # 唯一约束会协调并发投递，不能改成先查询是否存在、再决定是否插入。
        inserted = connection.execute(
            """INSERT INTO agc_deliveries (instance, delivery_id, repository_id, issue_number)
               VALUES (%s, %s, %s, %s) ON CONFLICT(instance, delivery_id) DO NOTHING""",
            (INSTANCE, delivery_id, repository_id, issue_number),
        ).rowcount
        if not inserted:
            # 重复标识必须仍指向同一个问题，不能把身份冲突当成正常重投。
            existing = connection.execute(
                "SELECT repository_id, issue_number FROM agc_deliveries "
                "WHERE instance=%s AND delivery_id=%s",
                (INSTANCE, delivery_id),
            ).fetchone()
            if existing != {"repository_id": repository_id, "issue_number": issue_number}:
                raise DatabaseError("同一 delivery ID 对应不同问题，请核对事件来源")
        return bool(inserted)

    def save_delivery(self, repository: Repository, issue: Issue, delivery_id: str) -> bool:
        # 原子保存去重记录和快照，提交后返回是否首次收到该 delivery。
        # 仓库、delivery 和快照共用事务；任一步失败都不留下已消费的标记。
        with self.connect() as connection:
            self._repository(connection, repository)
            inserted = self._delivery(connection, repository.id, issue.number, delivery_id)
            if inserted:
                # delivery 先于快照写入，关联外键延迟到提交时检查，允许二者在本事务内建立。
                self._issue(connection, repository.id, issue)
                # 同步请求与回调一起提交，进程在通知后台前退出也不会丢掉请求。
                self._request_sync(connection, repository.id)
        return inserted

    @staticmethod
    def _request_sync(connection: psycopg.Connection, repository_id: int) -> None:
        # 计数器保留扫描期间的新请求，不能简单在扫描结束时清空一个布尔标志。
        connection.execute(
            """INSERT INTO agc_issue_sync_state (instance, repository_id, requested)
               VALUES (%s, %s, 1)
               ON CONFLICT (instance, repository_id) DO UPDATE
                   SET requested=agc_issue_sync_state.requested + 1""",
            (INSTANCE, repository_id),
        )

    def request_sync(self, repository: Repository) -> None:
        # 为启动或手动操作登记持久请求；重复请求可在同一次扫描中合并完成。
        with self.connect() as connection:
            self._repository(connection, repository)
            self._request_sync(connection, repository.id)

    def sync_state(self, repository: Repository) -> SyncState:
        # 时间来自数据库，进度与本次扫描开始时间使用同一时钟。
        with self.connect() as connection:
            row = connection.execute(
                """SELECT sync_cursor, requested, completed, clock_timestamp() AS started_at
                   FROM agc_issue_sync_state WHERE instance=%s AND repository_id=%s""",
                (INSTANCE, repository.id),
            ).fetchone()
        if row is None:
            raise DatabaseError("仓库尚未登记同步请求")
        return SyncState(row["sync_cursor"], row["requested"], row["completed"], row["started_at"])

    @contextmanager
    def sync_lock(self, repository: Repository) -> Iterator[bool]:
        # 会话锁协调多个进程；拿锁后立即提交，HTTP 分页期间不持有数据库事务。
        key = f"issue-sync:{self.settings.database_schema}:{INSTANCE}:{repository.id}"
        with self.connect() as connection:
            acquired = connection.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS acquired", (key,)
            ).fetchone()["acquired"]
            connection.commit()
            # 连接关闭会释放会话锁，异常退出也无需留下过期锁记录。
            yield acquired

    def save_issue_page(self, repository: Repository, issues: list[Issue]) -> int:
        # 每页独立事务，失败只回滚当前页；尚未推进的进度让下次安全重读全部页面。
        with self.connect() as connection:
            self._repository(connection, repository)
            return sum(self._issue(connection, repository.id, issue) for issue in issues)

    def finish_sync(self, repository: Repository, state: SyncState) -> None:
        # 只完成扫描开始前领取的请求，新事件增加的计数留给下一次扫描。
        with self.connect() as connection:
            connection.execute(
                """UPDATE agc_issue_sync_state SET sync_cursor=greatest(sync_cursor, %s),
                       completed=greatest(completed, %s)
                   WHERE instance=%s AND repository_id=%s""",
                (state.started_at, state.requested, INSTANCE, repository.id),
            )

    def get_issue(self, repository_name: str, issue_number: int) -> StoredIssue:
        # 按仓库全名和编号读取单个快照；查询只读，不创建同步请求。
        with self.connect() as connection:
            repository = connection.execute(
                """SELECT repository_id, full_name FROM agc_repositories
                   WHERE instance=%s AND lower(full_name)=lower(%s)
                   ORDER BY repository_id LIMIT 1""",
                (INSTANCE, repository_name),
            ).fetchone()
            if repository is None:
                raise DatabaseError(f"仓库 {repository_name} 尚未同步；请先执行 issues sync")
            row = connection.execute(
                """SELECT number, snapshot FROM agc_issues
                   WHERE instance=%s AND repository_id=%s AND number=%s""",
                (INSTANCE, repository["repository_id"], issue_number),
            ).fetchone()
        if row is None:
            raise DatabaseError(f"issue #{issue_number} 尚未同步；请先执行 issues sync")
        return StoredIssue(
            repository=repository["full_name"],
            number=row["number"],
            issue=Issue.model_validate(row["snapshot"]),
        )

    def list_issues(self, limit: int = 20) -> list[dict]:
        # 按更新时间倒序读取有限数量的快照。
        if limit < 1:
            raise ValueError("查询数量必须大于 0")
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT i.instance, i.repository_id, r.full_name, i.snapshot
                   FROM agc_issues i JOIN agc_repositories r USING (instance, repository_id)
                   ORDER BY i.updated_at DESC, i.repository_id, i.number DESC LIMIT %s""",
                (limit,),
            ).fetchall()
        return [
            {
                "instance": row["instance"],
                "repository_id": row["repository_id"],
                "repository": row["full_name"],
                "issue": row["snapshot"],
            }
            for row in rows
        ]
