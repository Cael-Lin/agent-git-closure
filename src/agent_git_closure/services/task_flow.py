import json
import logging
import os
import socket
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import uuid4

from agent_git_closure.agents.triage import (
    TriageCall,
    TriageError,
    TriageResult,
    build_triage_agent,
    build_triage_config,
    build_triage_prompt,
    call_triage_agent,
    evaluate_triage,
    parse_triage_result,
)
from agent_git_closure.app.settings import Settings
from agent_git_closure.db.connection import DatabaseError
from agent_git_closure.db.issue_store import IssueStore
from agent_git_closure.db.run_store import RunStore
from agent_git_closure.db.task_store import AGENT_FLOW, TERMINAL_STATUSES, Task, TaskStore
from agent_git_closure.execution.errors import ExecutionError

logger = logging.getLogger(__name__)

DEFAULT_WORKSPACE_ROOT = Path(".agc")
MIN_TRIAGE_LEASE_SECONDS = 600
LEASE_BUFFER_SECONDS = 120
# 当前版本只有判断阶段，后续准备容器和开发阶段尚未接入。
TRIAGE_ONLY_STATUSES = ("queued", "triaging")


def run_agent_task(
    settings: Settings,
    task_id: int,
    *,
    workspace_root: Path = DEFAULT_WORKSPACE_ROOT,
    triage_caller: Callable[[str], TriageCall] | None = None,
) -> dict[str, Any]:
    # 领取 agent 任务并执行判断阶段；信息不足时停在 needs_human，不启动容器。
    tasks = TaskStore(settings)
    runs = RunStore(settings)
    task = tasks.get(task_id)
    if task.flow != AGENT_FLOW:
        raise ExecutionError(f"任务 {task_id} 属于 {task.flow} 流程，不能按 agent 任务执行")
    if task.status in TERMINAL_STATUSES:
        raise ExecutionError(f"任务 {task_id} 已结束（{task.status}），不能重复执行")
    if task.status == "needs_human":
        raise ExecutionError(f"任务 {task_id} 等待人工处理；请先执行 tasks resume")
    if task.status not in TRIAGE_ONLY_STATUSES:
        raise ExecutionError(f"任务 {task_id} 当前状态为 {task.status}，当前版本只能执行判断阶段")

    try:
        config = build_triage_config(settings, task.config_snapshot)
    except TriageError as exc:
        raise ExecutionError(str(exc)) from None

    owner = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
    lease_seconds = max(
        MIN_TRIAGE_LEASE_SECONDS,
        config.timeout_seconds * config.max_attempts + LEASE_BUFFER_SECONDS,
    )
    task = tasks.claim(task_id, owner, lease_seconds)
    if task.status != "triaging":
        # 领取后不应出现其他状态；如果状态机被外部改动，直接停下而不是继续调用模型。
        raise ExecutionError(f"任务 {task_id} 领取后状态为 {task.status}，停止执行")

    workspace_root = workspace_root.resolve()
    task_dir = workspace_root / "tasks" / str(task_id)
    report_path = task_dir / "report.json"
    report_path.unlink(missing_ok=True)
    started_at = datetime.now(UTC)
    attempts: list[dict[str, Any]] = []

    logger.info(
        "判断阶段开始：id=%s 仓库=%s issue=%s 模型=%s",
        task.id,
        task.repository,
        task.issue_number,
        config.model,
    )

    try:
        if task.cancel_requested_at is not None:
            return _finish_task(
                tasks,
                task,
                owner,
                "cancelled",
                "任务已请求取消",
                report_path,
                started_at,
                None,
                attempts,
            )

        budget_reason = _budget_reason(task)
        if budget_reason:
            return _finish_task(
                tasks,
                task,
                owner,
                "needs_human",
                budget_reason,
                report_path,
                started_at,
                None,
                attempts,
            )

        stored = IssueStore(settings).get_issue(task.repository, task.issue_number)
        prompt = build_triage_prompt(task.repository, stored.issue)
        caller = triage_caller
        if caller is None:
            agent = build_triage_agent(settings, config)

            def caller(text: str) -> TriageCall:
                # 默认调用 Agno 判断 Agent；测试可以注入替身。
                return call_triage_agent(agent, text)

        # 进程中断会留下 running 的判断调用，先标为失败再开始新的 attempt。
        stale = runs.active_agent_run(task.id, "triage")
        if stale is not None:
            runs.finish_agent_run(stale.id, "failed", error="上次判断调用中断")
        previous = [run.attempt for run in runs.list_agent_runs(task.id) if run.role == "triage"]
        attempt_number = max(previous, default=0) + 1
        last_error: str | None = None

        for _ in range(config.max_attempts):
            current = tasks.get(task.id)
            if current.cancel_requested_at is not None:
                return _finish_task(
                    tasks,
                    current,
                    owner,
                    "cancelled",
                    "任务已请求取消",
                    report_path,
                    started_at,
                    None,
                    attempts,
                )

            run = runs.start_agent_run(
                task.id,
                "triage",
                attempt_number,
                config.model,
                provider=config.provider,
                input_summary={
                    "repository": task.repository,
                    "issue_number": task.issue_number,
                    "issue_title": task.issue_title,
                    "attempt": attempt_number,
                },
            )
            call: TriageCall | None = None
            try:
                call = caller(prompt)
                result = parse_triage_result(call.content)
                evaluation = evaluate_triage(result)
            except TriageError as exc:
                runs.finish_agent_run(
                    run.id,
                    "invalid_output",
                    usage=call.usage if call is not None else None,
                    cost_usd=call.cost_usd if call is not None else None,
                    error=str(exc),
                )
                attempts.append(
                    {
                        "attempt": attempt_number,
                        "status": "invalid_output",
                        "error": str(exc),
                        "usage": call.usage if call is not None else {},
                        "cost_usd": (
                            str(call.cost_usd)
                            if call is not None and call.cost_usd is not None
                            else None
                        ),
                    }
                )
                last_error = str(exc)
                attempt_number += 1
                continue
            except Exception as exc:
                timed_out = isinstance(exc, TimeoutError)
                run_status = "timed_out" if timed_out else "failed"
                error_text = "判断调用超时" if timed_out else f"判断调用失败：{exc}"
                runs.finish_agent_run(
                    run.id,
                    run_status,
                    usage=call.usage if call is not None else None,
                    cost_usd=call.cost_usd if call is not None else None,
                    error=error_text,
                )
                attempts.append(
                    {
                        "attempt": attempt_number,
                        "status": run_status,
                        "error": error_text,
                        "usage": call.usage if call is not None else {},
                        "cost_usd": (
                            str(call.cost_usd)
                            if call is not None and call.cost_usd is not None
                            else None
                        ),
                    }
                )
                last_error = error_text
                attempt_number += 1
                continue

            runs.finish_agent_run(
                run.id,
                "succeeded",
                result=result.model_dump(),
                usage=call.usage,
                cost_usd=call.cost_usd,
            )
            attempts.append(
                {
                    "attempt": attempt_number,
                    "status": "succeeded",
                    "outcome": evaluation.outcome,
                    "usage": call.usage,
                    "cost_usd": str(call.cost_usd) if call.cost_usd is not None else None,
                }
            )

            current = tasks.get(task.id)
            if current.cancel_requested_at is not None:
                return _finish_task(
                    tasks,
                    current,
                    owner,
                    "cancelled",
                    "任务已请求取消",
                    report_path,
                    started_at,
                    result,
                    attempts,
                )

            if evaluation.outcome == "pass":
                return _finish_task(
                    tasks,
                    current,
                    owner,
                    "preparing",
                    None,
                    report_path,
                    started_at,
                    result,
                    attempts,
                )
            if evaluation.outcome == "needs_human":
                return _finish_task(
                    tasks,
                    current,
                    owner,
                    "needs_human",
                    evaluation.reason,
                    report_path,
                    started_at,
                    result,
                    attempts,
                )
            last_error = evaluation.reason
            attempt_number += 1

        message = last_error or "判断调用未完成"
        return _finish_task(
            tasks,
            tasks.get(task.id),
            owner,
            "needs_human",
            f"判断未完成，已尝试 {config.max_attempts} 次：{message}",
            report_path,
            started_at,
            None,
            attempts,
        )
    except KeyboardInterrupt:
        try:
            _finish_task(
                tasks,
                tasks.get(task.id),
                owner,
                "cancelled",
                "任务已取消",
                report_path,
                started_at,
                None,
                attempts,
            )
        except Exception:
            logger.exception("判断阶段取消失败：id=%s", task.id)
        raise
    except Exception as exc:
        # 判断阶段异常也要结束活动状态，避免任务一直占用租约。
        logger.exception("判断阶段异常：id=%s", task.id)
        try:
            _finish_task(
                tasks,
                tasks.get(task.id),
                owner,
                "failed",
                f"判断阶段异常：{exc}",
                report_path,
                started_at,
                None,
                attempts,
            )
        except Exception:
            logger.exception("判断阶段失败状态写入失败：id=%s", task.id)
        raise ExecutionError(f"判断阶段异常：{exc}") from exc


def _finish_task(
    tasks: TaskStore,
    task: Task,
    owner: str,
    status: str,
    error: str | None,
    report_path: Path,
    started_at: datetime,
    result: TriageResult | None,
    attempts: list[dict[str, Any]],
) -> dict[str, Any]:
    # 写判断报告并推进任务状态；取消请求优先于其他非终态结果。
    if task.cancel_requested_at is not None and status != "cancelled":
        status = "cancelled"
        error = "任务已请求取消"
    finished_at = datetime.now(UTC)
    report: dict[str, Any] = {
        "task_id": task.id,
        "flow": task.flow,
        "stage": "triage",
        "status": status,
        "repository": task.repository,
        "issue_number": task.issue_number,
        "issue_title": task.issue_title,
        "triage": result.model_dump() if result is not None else None,
        "attempts": attempts,
        "error": error,
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
    }
    if status == "preparing":
        report["note"] = "判断已通过；准备容器与工作区尚未实现，任务停在 preparing。"
    report_written = _write_report(report_path, report)

    try:
        tasks.set_status(
            task.id,
            owner,
            status,
            error=error,
            report_path=str(report_path) if report_written else None,
        )
    except DatabaseError:
        # 状态在读取后被取消时，改为按取消收尾；租约失效等其他错误继续抛出。
        current = tasks.get(task.id)
        if current.cancel_requested_at is None or status == "cancelled":
            raise
        status = "cancelled"
        error = "任务已请求取消"
        report["status"] = status
        report["error"] = error
        report_written = _write_report(report_path, report)
        tasks.set_status(
            task.id,
            owner,
            status,
            error=error,
            report_path=str(report_path) if report_written else None,
        )

    logger.info("判断阶段结束：id=%s 状态=%s", task.id, status)
    return {"task": tasks.get(task.id).to_dict(), "report": report}


def _budget_reason(task: Task) -> str | None:
    # 只按任务冻结的预算判断，没有预算的任务不在判断阶段拦停。
    budget = task.budget or {}
    max_cost = budget.get("max_cost_usd")
    if max_cost is not None:
        try:
            limit = Decimal(str(max_cost))
        except (InvalidOperation, ValueError):
            raise ExecutionError("任务预算中的 max_cost_usd 不是有效数字") from None
        if limit < 0:
            raise ExecutionError("任务预算中的 max_cost_usd 不能为负数")
        if task.used_cost_usd >= limit:
            return f"任务累计费用 {task.used_cost_usd} 已达到上限 {limit}"

    max_seconds = budget.get("max_seconds")
    if max_seconds is not None and task.started_at is not None:
        if not isinstance(max_seconds, int) or isinstance(max_seconds, bool) or max_seconds < 1:
            raise ExecutionError("任务预算中的 max_seconds 必须是正整数")
        elapsed = (datetime.now(UTC) - task.started_at).total_seconds()
        if elapsed >= max_seconds:
            return f"任务已运行 {int(elapsed)} 秒，达到上限 {max_seconds} 秒"
    return None


def _write_report(path: Path, report: dict[str, Any]) -> bool:
    # 报告写入失败只记录日志，任务状态仍以数据库为准。
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("判断报告写入失败：%s %s", path, exc)
        return False
    return True
