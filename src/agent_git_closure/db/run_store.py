from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from agent_git_closure.app.settings import Settings
from agent_git_closure.db.connection import DatabaseError, connect_database

ROUND_TRIGGERS = ("initial", "test_failed", "review_blocked", "manual_retry")
ROUND_ACTIVE_STATUSES = ("coding", "testing", "reviewing")
ROUND_TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
AGENT_ROLES = ("triage", "development", "review")
AGENT_RUN_TERMINAL_STATUSES = (
    "succeeded",
    "failed",
    "timed_out",
    "cancelled",
    "invalid_output",
)
CHECK_SCOPES = ("baseline", "candidate")
CHECK_KINDS = ("install", "reproduce", "verify")

ROUND_SELECT = """
    SELECT id, task_id, round_number, trigger, status, base_sha, candidate_sha,
           started_at, finished_at, error
      FROM agc_task_rounds
"""

AGENT_RUN_SELECT = """
    SELECT id, task_id, round_id, role, attempt, status, provider, model,
           adapter, adapter_version, input_summary, result, usage, cost_usd,
           started_at, finished_at, error
      FROM agc_agent_runs
"""

CHECK_SELECT = """
    SELECT id, task_id, round_id, scope, kind, sequence, command, commit_sha,
           exit_code, timed_out, log_path, started_at, finished_at
      FROM agc_task_checks
"""


def _isoformat(value: datetime | None) -> str | None:
    # 统一输出带时区的 UTC 时间。
    return value.isoformat() if value else None


@dataclass(frozen=True)
class TaskRound:
    # 一次从开发到评审的尝试，记录本轮基线和候选提交。
    id: int
    task_id: int
    round_number: int
    trigger: str
    status: str
    base_sha: str
    candidate_sha: str | None
    started_at: datetime
    finished_at: datetime | None
    error: str | None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "TaskRound":
        # 把 psycopg 字段映射成固定结构。
        return cls(**{field: row[field] for field in cls.__dataclass_fields__})

    def to_dict(self) -> dict[str, Any]:
        # 输出给 CLI 的 JSON 使用 UTC ISO 时间。
        return {
            "id": self.id,
            "task_id": self.task_id,
            "round_number": self.round_number,
            "trigger": self.trigger,
            "status": self.status,
            "base_sha": self.base_sha,
            "candidate_sha": self.candidate_sha,
            "started_at": _isoformat(self.started_at),
            "finished_at": _isoformat(self.finished_at),
            "error": self.error,
        }


@dataclass(frozen=True)
class AgentRun:
    # 一次判断、开发或评审调用的输入摘要、结果和用量。
    id: int
    task_id: int
    round_id: int | None
    role: str
    attempt: int
    status: str
    provider: str | None
    model: str
    adapter: str | None
    adapter_version: str | None
    input_summary: dict[str, Any]
    result: dict[str, Any] | None
    usage: dict[str, Any]
    cost_usd: Decimal | None
    started_at: datetime
    finished_at: datetime | None
    error: str | None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "AgentRun":
        # JSONB 字段在这里固定成字典，避免调用方再判断类型。
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            round_id=row["round_id"],
            role=row["role"],
            attempt=row["attempt"],
            status=row["status"],
            provider=row["provider"],
            model=row["model"],
            adapter=row["adapter"],
            adapter_version=row["adapter_version"],
            input_summary=dict(row["input_summary"]),
            result=dict(row["result"]) if row["result"] is not None else None,
            usage=dict(row["usage"]),
            cost_usd=row["cost_usd"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            error=row["error"],
        )

    def to_dict(self) -> dict[str, Any]:
        # 费用按字符串输出，避免二进制浮点误差。
        return {
            "id": self.id,
            "task_id": self.task_id,
            "round_id": self.round_id,
            "role": self.role,
            "attempt": self.attempt,
            "status": self.status,
            "provider": self.provider,
            "model": self.model,
            "adapter": self.adapter,
            "adapter_version": self.adapter_version,
            "input_summary": self.input_summary,
            "result": self.result,
            "usage": self.usage,
            "cost_usd": str(self.cost_usd) if self.cost_usd is not None else None,
            "started_at": _isoformat(self.started_at),
            "finished_at": _isoformat(self.finished_at),
            "error": self.error,
        }


@dataclass(frozen=True)
class TaskCheck:
    # 一条安装、复现或验证命令的结果，命令以 argv 数组保存。
    id: int
    task_id: int
    round_id: int | None
    scope: str
    kind: str
    sequence: int
    command: list[str]
    commit_sha: str
    exit_code: int | None
    timed_out: bool
    log_path: str
    started_at: datetime
    finished_at: datetime | None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "TaskCheck":
        # 检查命令保持创建时的顺序。
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            round_id=row["round_id"],
            scope=row["scope"],
            kind=row["kind"],
            sequence=row["sequence"],
            command=list(row["command"]),
            commit_sha=row["commit_sha"],
            exit_code=row["exit_code"],
            timed_out=row["timed_out"],
            log_path=row["log_path"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        # 输出给 CLI 的 JSON 使用 UTC ISO 时间。
        return {
            "id": self.id,
            "task_id": self.task_id,
            "round_id": self.round_id,
            "scope": self.scope,
            "kind": self.kind,
            "sequence": self.sequence,
            "command": list(self.command),
            "commit_sha": self.commit_sha,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "log_path": self.log_path,
            "started_at": _isoformat(self.started_at),
            "finished_at": _isoformat(self.finished_at),
        }


class RunStore:
    # 保存轮次、角色调用和检查证据；业务状态由调用方在短事务里推进。

    def __init__(self, settings: Settings) -> None:
        # 保留连接配置，业务启动不建表。
        self.settings = settings

    def connect(self) -> AbstractContextManager[psycopg.Connection]:
        # 为一次操作创建事务连接，退出时释放资源。
        return connect_database(self.settings)

    def start_round(self, task_id: int, trigger: str, base_sha: str) -> TaskRound:
        # 锁住任务行计算下一轮编号，同时只允许一个活动轮次。
        if trigger not in ROUND_TRIGGERS:
            raise ValueError(f"未知的轮次触发原因：{trigger}")
        if not base_sha.strip():
            raise ValueError("轮次基线提交不能为空")
        now = datetime.now(UTC)
        try:
            with self.connect() as connection:
                task = connection.execute(
                    "SELECT current_round FROM agc_tasks WHERE id=%s FOR UPDATE",
                    (task_id,),
                ).fetchone()
                if task is None:
                    raise DatabaseError(f"任务 {task_id} 不存在")
                active = connection.execute(
                    """SELECT id FROM agc_task_rounds
                       WHERE task_id=%s AND status IN ('coding', 'testing', 'reviewing')""",
                    (task_id,),
                ).fetchone()
                if active is not None:
                    raise DatabaseError(f"任务 {task_id} 已有活动轮次，不能重复开始")

                round_number = task["current_round"] + 1
                inserted = connection.execute(
                    """INSERT INTO agc_task_rounds (
                           task_id, round_number, trigger, status, base_sha, started_at
                       ) VALUES (%s, %s, %s, 'coding', %s, %s)
                       RETURNING id, task_id, round_number, trigger, status, base_sha,
                                 candidate_sha, started_at, finished_at, error""",
                    (task_id, round_number, trigger, base_sha, now),
                ).fetchone()
                connection.execute(
                    "UPDATE agc_tasks SET current_round=%s, updated_at=%s WHERE id=%s",
                    (round_number, now, task_id),
                )
        except psycopg.errors.UniqueViolation:
            # 并发开始轮次时由部分唯一索引兜底，转换为可展示的业务错误。
            raise DatabaseError(f"任务 {task_id} 已有活动轮次，不能重复开始") from None
        return TaskRound.from_row(inserted)

    def get_round(self, round_id: int) -> TaskRound:
        # 读取单个轮次，不存在时给出可展示的错误。
        with self.connect() as connection:
            row = connection.execute(ROUND_SELECT + " WHERE id=%s", (round_id,)).fetchone()
        if row is None:
            raise DatabaseError(f"轮次 {round_id} 不存在")
        return TaskRound.from_row(row)

    def active_round(self, task_id: int) -> TaskRound | None:
        # 恢复任务时读取未结束的轮次，没有则返回空。
        with self.connect() as connection:
            row = connection.execute(
                ROUND_SELECT
                + """ WHERE task_id=%s AND status IN ('coding', 'testing', 'reviewing')
                      ORDER BY round_number DESC LIMIT 1""",
                (task_id,),
            ).fetchone()
        return TaskRound.from_row(row) if row else None

    def list_rounds(self, task_id: int) -> list[TaskRound]:
        # 按轮次编号正序返回，便于查看整个修复过程。
        with self.connect() as connection:
            rows = connection.execute(
                ROUND_SELECT + " WHERE task_id=%s ORDER BY round_number", (task_id,)
            ).fetchall()
        return [TaskRound.from_row(row) for row in rows]

    def set_round_status(self, round_id: int, status: str) -> TaskRound:
        # 只推进未结束的轮次；结束状态必须走 finish_round。
        if status not in ROUND_ACTIVE_STATUSES:
            raise ValueError("轮次进行中的状态只能是 coding、testing 或 reviewing")
        with self.connect() as connection:
            row = connection.execute(
                """UPDATE agc_task_rounds SET status=%s
                   WHERE id=%s AND status IN ('coding', 'testing', 'reviewing')
                   RETURNING id, task_id, round_number, trigger, status, base_sha,
                             candidate_sha, started_at, finished_at, error""",
                (status, round_id),
            ).fetchone()
            if row is None:
                raise DatabaseError(f"轮次 {round_id} 不存在或已结束")
        return TaskRound.from_row(row)

    def record_candidate(self, round_id: int, candidate_sha: str) -> TaskRound:
        # 开发结束后在同一事务里写入候选提交并推进到 testing，避免只写一半。
        if not candidate_sha.strip():
            raise ValueError("候选提交 SHA 不能为空")
        with self.connect() as connection:
            row = connection.execute(
                """UPDATE agc_task_rounds
                      SET status='testing', candidate_sha=%s
                    WHERE id=%s AND status='coding'
                    RETURNING id, task_id, round_number, trigger, status, base_sha,
                              candidate_sha, started_at, finished_at, error""",
                (candidate_sha, round_id),
            ).fetchone()
        if row is None:
            raise DatabaseError(f"轮次 {round_id} 不存在或不在 coding 状态")
        return TaskRound.from_row(row)

    def finish_round(
        self,
        round_id: int,
        status: str,
        *,
        candidate_sha: str | None = None,
        error: str | None = None,
    ) -> TaskRound:
        # 结束活动轮次并记录候选提交；已结束的轮次不能被改写。
        if status not in ROUND_TERMINAL_STATUSES:
            raise ValueError("轮次结束状态只能是 succeeded、failed 或 cancelled")
        now = datetime.now(UTC)
        with self.connect() as connection:
            row = connection.execute(
                """UPDATE agc_task_rounds
                      SET status=%s, candidate_sha=COALESCE(%s, candidate_sha),
                          error=%s, finished_at=%s
                    WHERE id=%s AND status IN ('coding', 'testing', 'reviewing')
                    RETURNING id, task_id, round_number, trigger, status, base_sha,
                              candidate_sha, started_at, finished_at, error""",
                (status, candidate_sha, error, now, round_id),
            ).fetchone()
        if row is None:
            raise DatabaseError(f"轮次 {round_id} 不存在或已结束")
        return TaskRound.from_row(row)

    def start_agent_run(
        self,
        task_id: int,
        role: str,
        attempt: int,
        model: str,
        *,
        round_id: int | None = None,
        provider: str | None = None,
        adapter: str | None = None,
        adapter_version: str | None = None,
        input_summary: dict[str, Any] | None = None,
    ) -> AgentRun:
        # 调用前先落一条 running 记录；同一任务同一角色只允许一个运行中的调用。
        if role not in AGENT_ROLES:
            raise ValueError(f"未知的角色：{role}")
        if attempt < 1:
            raise ValueError("调用序号必须大于 0")
        if not model.strip():
            raise ValueError("模型名称不能为空")
        if role == "triage" and round_id is not None:
            raise ValueError("判断调用不关联轮次")
        if role != "triage" and round_id is None:
            raise ValueError("开发和评审调用必须关联轮次")
        now = datetime.now(UTC)
        try:
            with self.connect() as connection:
                active = connection.execute(
                    """SELECT id FROM agc_agent_runs
                       WHERE task_id=%s AND role=%s AND status='running'""",
                    (task_id, role),
                ).fetchone()
                if active is not None:
                    raise DatabaseError(f"任务 {task_id} 的 {role} 已有运行中的调用")
                row = connection.execute(
                    """INSERT INTO agc_agent_runs (
                           task_id, round_id, role, attempt, status, provider, model,
                           adapter, adapter_version, input_summary, started_at
                       ) VALUES (%s, %s, %s, %s, 'running', %s, %s, %s, %s, %s, %s)
                       RETURNING id, task_id, round_id, role, attempt, status, provider, model,
                                 adapter, adapter_version, input_summary, result, usage,
                                 cost_usd, started_at, finished_at, error""",
                    (
                        task_id,
                        round_id,
                        role,
                        attempt,
                        provider,
                        model,
                        adapter,
                        adapter_version,
                        Jsonb(input_summary or {}),
                        now,
                    ),
                ).fetchone()
        except psycopg.errors.UniqueViolation:
            raise DatabaseError(f"任务 {task_id} 的 {role} 已有运行中的调用") from None
        except psycopg.errors.ForeignKeyViolation:
            raise DatabaseError(f"任务 {task_id} 或轮次 {round_id} 不存在") from None
        return AgentRun.from_row(row)

    def finish_agent_run(
        self,
        run_id: int,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        usage: dict[str, Any] | None = None,
        cost_usd: Decimal | None = None,
        error: str | None = None,
    ) -> AgentRun:
        # 结束运行中的调用，并把费用累加到任务；已结束的调用不能被覆盖。
        if status not in AGENT_RUN_TERMINAL_STATUSES:
            raise ValueError(f"调用结束状态无效：{status}")
        if cost_usd is not None and cost_usd < 0:
            raise ValueError("调用费用不能为负数")
        now = datetime.now(UTC)
        with self.connect() as connection:
            row = connection.execute(
                """UPDATE agc_agent_runs
                      SET status=%s, result=COALESCE(%s, result),
                          usage=COALESCE(%s, usage), cost_usd=COALESCE(%s, cost_usd),
                          error=%s, finished_at=%s
                    WHERE id=%s AND status='running'
                    RETURNING id, task_id, round_id, role, attempt, status, provider, model,
                              adapter, adapter_version, input_summary, result, usage,
                              cost_usd, started_at, finished_at, error""",
                (
                    status,
                    Jsonb(result) if result is not None else None,
                    Jsonb(usage) if usage is not None else None,
                    cost_usd,
                    error,
                    now,
                    run_id,
                ),
            ).fetchone()
            if row is None:
                raise DatabaseError(f"调用 {run_id} 不存在或已结束")
            if cost_usd is not None:
                connection.execute(
                    """UPDATE agc_tasks
                          SET used_cost_usd=used_cost_usd + %s, updated_at=%s
                        WHERE id=%s""",
                    (cost_usd, now, row["task_id"]),
                )
        return AgentRun.from_row(row)

    def get_agent_run(self, run_id: int) -> AgentRun:
        # 读取单次调用，不存在时给出可展示的错误。
        with self.connect() as connection:
            row = connection.execute(AGENT_RUN_SELECT + " WHERE id=%s", (run_id,)).fetchone()
        if row is None:
            raise DatabaseError(f"调用 {run_id} 不存在")
        return AgentRun.from_row(row)

    def active_agent_run(self, task_id: int, role: str) -> AgentRun | None:
        # 恢复任务时读取未结束的调用，没有则返回空。
        with self.connect() as connection:
            row = connection.execute(
                AGENT_RUN_SELECT + " WHERE task_id=%s AND role=%s AND status='running' LIMIT 1",
                (task_id, role),
            ).fetchone()
        return AgentRun.from_row(row) if row else None

    def list_agent_runs(self, task_id: int) -> list[AgentRun]:
        # 按编号正序返回，判断、开发、评审都按发生顺序排列。
        with self.connect() as connection:
            rows = connection.execute(
                AGENT_RUN_SELECT + " WHERE task_id=%s ORDER BY id", (task_id,)
            ).fetchall()
        return [AgentRun.from_row(row) for row in rows]

    def record_check(
        self,
        task_id: int,
        scope: str,
        kind: str,
        sequence: int,
        command: list[str],
        commit_sha: str,
        log_path: str,
        *,
        round_id: int | None = None,
        exit_code: int | None = None,
        timed_out: bool = False,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
    ) -> TaskCheck:
        # 保存一条命令证据；基线检查不挂轮次，候选检查必须挂轮次。
        if scope not in CHECK_SCOPES:
            raise ValueError(f"未知的检查范围：{scope}")
        if kind not in CHECK_KINDS:
            raise ValueError(f"未知的检查类型：{kind}")
        if sequence < 1:
            raise ValueError("检查序号必须大于 0")
        if not command or any(not part.strip() for part in command):
            raise ValueError("检查命令必须是非空的 argv 数组")
        if not commit_sha.strip():
            raise ValueError("检查对应的提交不能为空")
        if not log_path.strip():
            raise ValueError("检查日志路径不能为空")
        if scope == "baseline" and round_id is not None:
            raise ValueError("基线检查不关联轮次")
        if scope == "candidate" and round_id is None:
            raise ValueError("候选检查必须关联轮次")
        started = started_at or datetime.now(UTC)
        try:
            with self.connect() as connection:
                row = connection.execute(
                    """INSERT INTO agc_task_checks (
                           task_id, round_id, scope, kind, sequence, command, commit_sha,
                           exit_code, timed_out, log_path, started_at, finished_at
                       ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                       RETURNING id, task_id, round_id, scope, kind, sequence, command,
                                 commit_sha, exit_code, timed_out, log_path,
                                 started_at, finished_at""",
                    (
                        task_id,
                        round_id,
                        scope,
                        kind,
                        sequence,
                        Jsonb(command),
                        commit_sha,
                        exit_code,
                        timed_out,
                        log_path,
                        started,
                        finished_at,
                    ),
                ).fetchone()
        except psycopg.errors.UniqueViolation:
            raise DatabaseError(
                f"任务 {task_id} 的 {scope}/{kind} 第 {sequence} 条检查已存在"
            ) from None
        except psycopg.errors.ForeignKeyViolation:
            raise DatabaseError(f"任务 {task_id} 或轮次 {round_id} 不存在") from None
        return TaskCheck.from_row(row)

    def list_checks(self, task_id: int, *, round_id: int | None = None) -> list[TaskCheck]:
        # 按记录顺序返回检查证据，可按轮次过滤。
        if round_id is None:
            query = CHECK_SELECT + " WHERE task_id=%s ORDER BY id"
            params = (task_id,)
        else:
            query = CHECK_SELECT + " WHERE task_id=%s AND round_id=%s ORDER BY id"
            params = (task_id, round_id)
        with self.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return [TaskCheck.from_row(row) for row in rows]
