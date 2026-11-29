from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from agent_git_closure.app.settings import Settings
from agent_git_closure.db.connection import DatabaseError, connect_database
from agent_git_closure.db.issue_store import INSTANCE
from agent_git_closure.db.migrate import verify_versions

TASK_SELECT = """
    SELECT t.id, t.instance, t.repository_id, r.full_name AS repository,
           t.issue_number, i.snapshot->>'title' AS issue_title,
           t.status, t.flow, t.config_snapshot, t.current_round, t.candidate_sha,
           t.budget, t.used_cost_usd, t.cancel_requested_at,
           t.image, t.checks, t.check_timeout_seconds,
           t.workspace, t.base_branch, t.base_sha, t.report_path, t.error,
           t.lease_owner, t.lease_expires_at,
           t.created_at, t.updated_at, t.started_at, t.finished_at
      FROM agc_tasks AS t
      JOIN agc_repositories AS r
        ON r.instance = t.instance AND r.repository_id = t.repository_id
      JOIN agc_issues AS i
        ON i.instance = t.instance AND i.repository_id = t.repository_id
       AND i.number = t.issue_number
"""

# 活动任务唯一索引的谓词；创建冲突和查询必须与 004 迁移里的定义一致。
ACTIVE_TASK_PREDICATE = "status NOT IN ('succeeded', 'failed', 'cancelled', 'change_opened')"
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled", "change_opened")
BASELINE_FLOW = "baseline"
AGENT_FLOW = "agent"
# 这些状态表示 agent 任务正在执行，租约过期后可以被重新领取。
AGENT_ACTIVE_STATUSES = (
    "triaging",
    "preparing",
    "reproducing",
    "coding",
    "testing",
    "reviewing",
    "publishing",
)
AGENT_STATUSES = AGENT_ACTIVE_STATUSES + (
    "needs_human",
    "succeeded",
    "change_opened",
    "failed",
    "cancelled",
)


@dataclass(frozen=True)
class Task:
    # 一次基线任务的冻结配置、执行上下文和状态。
    id: int
    instance: str
    repository_id: int
    repository: str
    issue_number: int
    issue_title: str | None
    status: str
    flow: str
    config_snapshot: dict[str, Any] | None
    current_round: int
    candidate_sha: str | None
    budget: dict[str, Any] | None
    used_cost_usd: Decimal
    cancel_requested_at: datetime | None
    image: str
    checks: list[str]
    check_timeout_seconds: int
    workspace: str | None
    base_branch: str | None
    base_sha: str | None
    report_path: str | None
    error: str | None
    lease_owner: str | None
    lease_expires_at: datetime | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "Task":
        # 把 psycopg 的字段映射成固定结构，隔离调用方与查询列名。
        return cls(
            id=row["id"],
            instance=row["instance"],
            repository_id=row["repository_id"],
            repository=row["repository"],
            issue_number=row["issue_number"],
            issue_title=row["issue_title"],
            status=row["status"],
            flow=row["flow"],
            config_snapshot=(
                dict(row["config_snapshot"]) if row["config_snapshot"] is not None else None
            ),
            current_round=row["current_round"],
            candidate_sha=row["candidate_sha"],
            budget=dict(row["budget"]) if row["budget"] is not None else None,
            used_cost_usd=row["used_cost_usd"],
            cancel_requested_at=row["cancel_requested_at"],
            image=row["image"],
            checks=list(row["checks"]),
            check_timeout_seconds=row["check_timeout_seconds"],
            workspace=row["workspace"],
            base_branch=row["base_branch"],
            base_sha=row["base_sha"],
            report_path=row["report_path"],
            error=row["error"],
            lease_owner=row["lease_owner"],
            lease_expires_at=row["lease_expires_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        # 输出给 CLI 的 JSON 使用 UTC ISO 时间，检查命令保持创建时的顺序。
        return {
            "id": self.id,
            "instance": self.instance,
            "repository_id": self.repository_id,
            "repository": self.repository,
            "issue_number": self.issue_number,
            "issue_title": self.issue_title,
            "status": self.status,
            "flow": self.flow,
            "config_snapshot": self.config_snapshot,
            "current_round": self.current_round,
            "candidate_sha": self.candidate_sha,
            "budget": self.budget,
            "used_cost_usd": str(self.used_cost_usd),
            "cancel_requested_at": _isoformat(self.cancel_requested_at),
            "image": self.image,
            "checks": list(self.checks),
            "check_timeout_seconds": self.check_timeout_seconds,
            "workspace": self.workspace,
            "base_branch": self.base_branch,
            "base_sha": self.base_sha,
            "report_path": self.report_path,
            "error": self.error,
            "lease_owner": self.lease_owner,
            "lease_expires_at": _isoformat(self.lease_expires_at),
            "created_at": _isoformat(self.created_at),
            "updated_at": _isoformat(self.updated_at),
            "started_at": _isoformat(self.started_at),
            "finished_at": _isoformat(self.finished_at),
        }


def _isoformat(value: datetime | None) -> str | None:
    # 统一输出带时区的 UTC 时间。
    return value.isoformat() if value else None


class TaskStore:
    # 保存基线与 agent 任务，用唯一索引和租约控制创建与执行权。

    def __init__(self, settings: Settings) -> None:
        # 保留连接配置，业务启动不建表。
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

    def create(
        self,
        repository_name: str,
        issue_number: int,
        image: str,
        checks: list[str],
        check_timeout_seconds: int,
        *,
        flow: str = BASELINE_FLOW,
        config_snapshot: dict[str, Any] | None = None,
        budget: dict[str, Any] | None = None,
    ) -> tuple[Task, bool]:
        # 为已同步的 issue 创建 queued 任务；已有活动任务时复用并返回 created=False。
        if flow not in (BASELINE_FLOW, AGENT_FLOW):
            raise ValueError(f"未知的任务流程：{flow}")
        if flow == AGENT_FLOW and not isinstance(config_snapshot, dict):
            raise ValueError("agent 任务必须提供配置快照")
        if flow == BASELINE_FLOW and config_snapshot is not None:
            raise ValueError("基线任务不使用配置快照")
        if flow == BASELINE_FLOW and budget is not None:
            raise ValueError("基线任务不使用预算快照")
        now = datetime.now(UTC)
        with self.connect() as connection:
            repository = connection.execute(
                """SELECT repository_id FROM agc_repositories
                   WHERE instance=%s AND lower(full_name)=lower(%s)
                   ORDER BY repository_id LIMIT 1""",
                (INSTANCE, repository_name),
            ).fetchone()
            if repository is None:
                raise DatabaseError(f"仓库 {repository_name} 尚未同步；请先执行 issues sync")
            repository_id = repository["repository_id"]

            issue = connection.execute(
                """SELECT 1 AS found FROM agc_issues
                   WHERE instance=%s AND repository_id=%s AND number=%s""",
                (INSTANCE, repository_id, issue_number),
            ).fetchone()
            if issue is None:
                raise DatabaseError(f"issue #{issue_number} 尚未同步；请先执行 issues sync")

            # 活动任务唯一索引冲突说明已有任务在排队或执行，直接复用。
            # 冲突行可能恰好结束，此时再插入一次，避免把可创建误判成重复。
            for _ in range(2):
                inserted = connection.execute(
                    f"""INSERT INTO agc_tasks (
                           instance, repository_id, issue_number, status, flow,
                           config_snapshot, budget, image, checks,
                           check_timeout_seconds, created_at, updated_at
                       ) VALUES (%s, %s, %s, 'queued', %s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (instance, repository_id, issue_number)
                       WHERE {ACTIVE_TASK_PREDICATE} DO NOTHING
                       RETURNING id""",
                    (
                        INSTANCE,
                        repository_id,
                        issue_number,
                        flow,
                        Jsonb(config_snapshot) if config_snapshot is not None else None,
                        Jsonb(budget) if budget is not None else None,
                        image,
                        Jsonb(checks),
                        check_timeout_seconds,
                        now,
                        now,
                    ),
                ).fetchone()
                if inserted is not None:
                    return self._load(connection, inserted["id"]), True

                active = connection.execute(
                    f"""SELECT id FROM agc_tasks
                       WHERE instance=%s AND repository_id=%s AND issue_number=%s
                         AND {ACTIVE_TASK_PREDICATE}""",
                    (INSTANCE, repository_id, issue_number),
                ).fetchone()
                if active is not None:
                    return self._load(connection, active["id"]), False

            raise DatabaseError("任务创建发生并发冲突，请重试")

    def get(self, task_id: int) -> Task:
        # 读取单个任务，不存在时给出可展示的错误。
        with self.connect() as connection:
            return self._load(connection, task_id)

    def list(self, limit: int) -> list[Task]:
        # 按编号倒序返回最近的任务。
        with self.connect() as connection:
            rows = connection.execute(
                TASK_SELECT + " ORDER BY t.id DESC LIMIT %s", (limit,)
            ).fetchall()
        return [Task.from_row(row) for row in rows]

    def claim(self, task_id: int, owner: str, lease_seconds: int) -> Task:
        # 按任务流程领取排队任务或租约已过期的任务，写入执行者和到期时间。
        if lease_seconds <= 0:
            raise ValueError("租约时间必须大于 0 秒")
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=lease_seconds)
        with self.connect() as connection:
            task = self._load(connection, task_id)
            if task.flow == BASELINE_FLOW:
                return self._claim_baseline(connection, task, owner, now, expires_at)
            return self._claim_agent(connection, task, owner, now, expires_at)

    def _claim_baseline(
        self,
        connection: psycopg.Connection,
        task: Task,
        owner: str,
        now: datetime,
        expires_at: datetime,
    ) -> Task:
        # 基线任务领取后进入 running，租约过期允许重领。
        claimed = connection.execute(
            """UPDATE agc_tasks
                  SET status='running', lease_owner=%s, lease_expires_at=%s,
                      started_at=%s, updated_at=%s, error=NULL
                WHERE id=%s AND flow='baseline'
                  AND (status='queued'
                       OR (status='running'
                           AND (lease_expires_at IS NULL OR lease_expires_at < %s)))
                RETURNING id""",
            (owner, expires_at, now, now, task.id, now),
        ).fetchone()
        if claimed is not None:
            return self._load(connection, task.id)

        current = self._load(connection, task.id)
        if current.status in TERMINAL_STATUSES:
            raise DatabaseError(
                f"任务 {task.id} 已结束（{current.status}），不能重复执行；请重新创建任务"
            )
        raise DatabaseError(f"任务 {task.id} 正在被其他执行者处理，租约到期后可重试")

    def _claim_agent(
        self,
        connection: psycopg.Connection,
        task: Task,
        owner: str,
        now: datetime,
        expires_at: datetime,
    ) -> Task:
        # agent 任务第一次领取进入 triaging，恢复时保留原阶段供调用方续跑。
        claimed = connection.execute(
            """UPDATE agc_tasks
                  SET status=CASE WHEN status='queued' THEN 'triaging' ELSE status END,
                      lease_owner=%s, lease_expires_at=%s,
                      started_at=COALESCE(started_at, %s), updated_at=%s, error=NULL
                WHERE id=%s AND flow='agent'
                  AND (status='queued'
                       OR (status = ANY(%s)
                           AND (lease_expires_at IS NULL OR lease_expires_at < %s)))
                RETURNING id""",
            (
                owner,
                expires_at,
                now,
                now,
                task.id,
                list(AGENT_ACTIVE_STATUSES),
                now,
            ),
        ).fetchone()
        if claimed is not None:
            return self._load(connection, task.id)

        current = self._load(connection, task.id)
        if current.status in TERMINAL_STATUSES:
            raise DatabaseError(
                f"任务 {task.id} 已结束（{current.status}），不能重复执行；请重新创建任务"
            )
        if current.status == "needs_human":
            raise DatabaseError(f"任务 {task.id} 等待人工处理；请先执行 tasks resume")
        if current.cancel_requested_at is not None:
            raise DatabaseError(f"任务 {task.id} 已请求取消，不能重新领取")
        raise DatabaseError(f"任务 {task.id} 正在被其他执行者处理，租约到期后可重试")

    def resume(self, task_id: int) -> Task:
        # 人工处理后的任务重新排队；累计预算和轮次保持不变。
        now = datetime.now(UTC)
        with self.connect() as connection:
            resumed = connection.execute(
                """UPDATE agc_tasks
                      SET status='queued', lease_owner=NULL, lease_expires_at=NULL,
                          finished_at=NULL, updated_at=%s
                    WHERE id=%s AND flow='agent' AND status='needs_human'
                      AND cancel_requested_at IS NULL
                    RETURNING id""",
                (now, task_id),
            ).fetchone()
            if resumed is not None:
                return self._load(connection, task_id)

            task = self._load(connection, task_id)
            if task.flow != AGENT_FLOW:
                raise DatabaseError(f"任务 {task_id} 不是 agent 任务，不能恢复")
            if task.cancel_requested_at is not None:
                raise DatabaseError(f"任务 {task_id} 已请求取消，不能恢复")
            raise DatabaseError(
                f"任务 {task_id} 当前状态为 {task.status}，只有 needs_human 可以恢复"
            )

    def cancel(self, task_id: int) -> Task:
        # 排队或等待人工的任务直接取消；运行中的 agent 任务只写取消标记。
        now = datetime.now(UTC)
        with self.connect() as connection:
            task = self._load(connection, task_id)
            if task.status in TERMINAL_STATUSES:
                raise DatabaseError(f"任务 {task_id} 已结束（{task.status}），不能取消")
            if task.flow == BASELINE_FLOW and task.status not in ("queued", "needs_human"):
                raise DatabaseError(f"任务 {task_id} 是运行中的基线任务，不能在数据库里取消")

            if task.status in ("queued", "needs_human"):
                cancelled = connection.execute(
                    """UPDATE agc_tasks
                          SET status='cancelled',
                              cancel_requested_at=COALESCE(cancel_requested_at, %s),
                              finished_at=%s, updated_at=%s,
                              lease_owner=NULL, lease_expires_at=NULL
                        WHERE id=%s AND status IN ('queued', 'needs_human')
                        RETURNING id""",
                    (now, now, now, task_id),
                ).fetchone()
                if cancelled is not None:
                    return self._load(connection, task_id)

            # 状态在两次操作之间变化时，重新读取后再决定标记还是拒绝。
            current = self._load(connection, task_id)
            if current.status in TERMINAL_STATUSES:
                raise DatabaseError(f"任务 {task_id} 已结束（{current.status}），不能取消")
            if current.flow == BASELINE_FLOW:
                raise DatabaseError(f"任务 {task_id} 是运行中的基线任务，不能在数据库里取消")
            flagged = connection.execute(
                """UPDATE agc_tasks
                      SET cancel_requested_at=COALESCE(cancel_requested_at, %s),
                          updated_at=%s
                    WHERE id=%s AND status NOT IN
                          ('succeeded', 'change_opened', 'failed', 'cancelled')
                    RETURNING id""",
                (now, now, task_id),
            ).fetchone()
            if flagged is not None:
                return self._load(connection, task_id)
            raise DatabaseError(f"任务 {task_id} 状态已变化，请重试")

    def set_status(
        self,
        task_id: int,
        owner: str,
        status: str,
        *,
        error: str | None = None,
        candidate_sha: str | None = None,
        report_path: str | None = None,
    ) -> Task:
        # 持有租约的执行者推进 agent 状态；终态和人工处理会释放租约。
        if status not in AGENT_STATUSES:
            raise ValueError(f"未知的 agent 状态：{status}")
        terminal = status in TERMINAL_STATUSES
        clear_lease = terminal or status == "needs_human"
        now = datetime.now(UTC)
        with self.connect() as connection:
            updated = connection.execute(
                """UPDATE agc_tasks
                      SET status=%s, error=%s,
                          candidate_sha=COALESCE(%s, candidate_sha),
                          report_path=COALESCE(%s, report_path),
                          finished_at=CASE WHEN %s THEN %s ELSE finished_at END,
                          lease_owner=CASE WHEN %s THEN NULL ELSE lease_owner END,
                          lease_expires_at=CASE WHEN %s THEN NULL ELSE lease_expires_at END,
                          updated_at=%s
                    WHERE id=%s AND flow='agent' AND lease_owner=%s
                      AND status NOT IN ('succeeded', 'change_opened', 'failed', 'cancelled')
                      AND (cancel_requested_at IS NULL
                           OR %s IN ('succeeded', 'change_opened', 'failed', 'cancelled'))
                    RETURNING id""",
                (
                    status,
                    error,
                    candidate_sha,
                    report_path,
                    terminal,
                    now,
                    clear_lease,
                    clear_lease,
                    now,
                    task_id,
                    owner,
                    status,
                ),
            ).fetchone()
            if updated is not None:
                return self._load(connection, task_id)

            task = self._load(connection, task_id)
            if task.status in TERMINAL_STATUSES:
                raise DatabaseError(f"任务 {task_id} 已结束（{task.status}），不能继续推进")
            if task.lease_owner != owner:
                raise DatabaseError(f"任务 {task_id} 的租约已失效，停止执行")
            if task.cancel_requested_at is not None and not terminal:
                raise DatabaseError(f"任务 {task_id} 已请求取消，不能转为 {status}")
            raise DatabaseError(f"任务 {task_id} 当前状态为 {task.status}，不能转为 {status}")

    def record_context(
        self, task_id: int, owner: str, workspace: str, base_branch: str, base_sha: str
    ) -> None:
        # 容器启动前保存检出结果，保证失败任务也有基线证据。
        with self.connect() as connection:
            updated = connection.execute(
                """UPDATE agc_tasks
                      SET workspace=%s, base_branch=%s, base_sha=%s, updated_at=%s
                    WHERE id=%s AND lease_owner=%s
                    RETURNING id""",
                (workspace, base_branch, base_sha, datetime.now(UTC), task_id, owner),
            ).fetchone()
        if updated is None:
            raise DatabaseError(f"任务 {task_id} 的租约已失效，停止执行")

    def finish(
        self,
        task_id: int,
        owner: str,
        status: str,
        error: str | None = None,
        report_path: str | None = None,
    ) -> bool:
        # 只有仍持有租约的执行者能结束基线任务，防止过期执行者覆盖新执行者的结果。
        if status not in ("succeeded", "failed"):
            raise ValueError("任务只能结束为 succeeded 或 failed")
        now = datetime.now(UTC)
        with self.connect() as connection:
            finished = connection.execute(
                """UPDATE agc_tasks
                      SET status=%s, error=%s, report_path=%s, finished_at=%s,
                          updated_at=%s, lease_owner=NULL, lease_expires_at=NULL
                    WHERE id=%s AND flow='baseline' AND lease_owner=%s
                    RETURNING id""",
                (status, error, report_path, now, now, task_id, owner),
            ).fetchone()
        return finished is not None

    @staticmethod
    def _load(connection: psycopg.Connection, task_id: int) -> Task:
        # 在现有事务中读取任务，避免创建或领取后再开一次连接。
        row = connection.execute(TASK_SELECT + " WHERE t.id=%s", (task_id,)).fetchone()
        if row is None:
            raise DatabaseError(f"任务 {task_id} 不存在")
        return Task.from_row(row)
