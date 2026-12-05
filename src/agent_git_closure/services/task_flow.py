import json
import logging
import os
import socket
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import uuid4

from agent_git_closure.agents.triage import (
    TriageCall,
    TriageConfig,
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
from agent_git_closure.execution.executor import Executor, build_executor_config
from agent_git_closure.execution.pi import PiExecutor
from agent_git_closure.integrations.github.models import Issue
from agent_git_closure.services.task_development import run_development_stage

logger = logging.getLogger(__name__)

DEFAULT_WORKSPACE_ROOT = Path(".agc")
# 租约要覆盖判断、克隆、预检和开发调用，避免准备阶段被其他执行者误判为过期。
MIN_LEASE_SECONDS = 1800
PREPARATION_LEASE_SECONDS = 900
LEASE_BUFFER_SECONDS = 600
# 当前版本实现判断、准备和开发；测试及之后的状态不能从这里继续。
SUPPORTED_STATUSES = ("queued", "triaging", "preparing", "coding")


@dataclass(frozen=True)
class TriageStageOutcome:
    # 判断阶段的去向：继续开发、转人工或取消。
    status: str
    error: str | None = None
    result: TriageResult | None = None


def run_agent_task(
    settings: Settings,
    task_id: int,
    *,
    workspace_root: Path = DEFAULT_WORKSPACE_ROOT,
    triage_caller: Callable[[str], TriageCall] | None = None,
    executor: Executor | None = None,
) -> dict[str, Any]:
    # 领取 agent 任务，依次执行判断、准备和开发，成功后停在 testing。
    tasks = TaskStore(settings)
    runs = RunStore(settings)
    task = tasks.get(task_id)
    if task.flow != AGENT_FLOW:
        raise ExecutionError(f"任务 {task_id} 属于 {task.flow} 流程，不能按 agent 任务执行")
    if task.status in TERMINAL_STATUSES:
        raise ExecutionError(f"任务 {task_id} 已结束（{task.status}），不能重复执行")
    if task.status == "needs_human":
        raise ExecutionError(f"任务 {task_id} 等待人工处理；请先执行 tasks resume")
    if task.status not in SUPPORTED_STATUSES:
        raise ExecutionError(f"任务 {task_id} 当前状态为 {task.status}，测试及之后的阶段尚未实现")

    try:
        triage_config = build_triage_config(settings, task.config_snapshot)
        executor_config = build_executor_config(settings, task.config_snapshot)
    except (TriageError, ExecutionError) as exc:
        raise ExecutionError(str(exc)) from None

    owner = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
    lease_seconds = max(
        MIN_LEASE_SECONDS,
        triage_config.timeout_seconds * triage_config.max_attempts
        + PREPARATION_LEASE_SECONDS
        + executor_config.timeout_seconds
        + LEASE_BUFFER_SECONDS,
    )
    task = tasks.claim(task_id, owner, lease_seconds)
    if task.status not in ("triaging", "preparing", "coding"):
        # 领取后不应出现其他状态；如果状态机被外部改动，直接停下而不是继续调用模型。
        raise ExecutionError(f"任务 {task_id} 领取后状态为 {task.status}，停止执行")

    workspace_root = workspace_root.resolve()
    task_dir = workspace_root / "tasks" / str(task_id)
    report_path = task_dir / "report.json"
    report_path.unlink(missing_ok=True)
    started_at = datetime.now(UTC)
    report: dict[str, Any] = {
        "task_id": task.id,
        "flow": task.flow,
        "stage": "triage",
        "status": None,
        "repository": task.repository,
        "issue_number": task.issue_number,
        "issue_title": task.issue_title,
        "triage": None,
        "attempts": [],
        "workspace": None,
        "development": None,
        "candidate_sha": None,
        "error": None,
        "note": None,
        "started_at": started_at.isoformat(),
        "finished_at": None,
    }

    logger.info(
        "agent 任务开始：id=%s 仓库=%s issue=%s 判断模型=%s 执行器=%s",
        task.id,
        task.repository,
        task.issue_number,
        triage_config.model,
        executor_config.adapter,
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
                report,
                stage="triage",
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
                report,
                stage="triage",
            )

        stored = IssueStore(settings).get_issue(task.repository, task.issue_number)
        triage_result = _load_triage_result(runs, task.id)
        if task.status == "triaging":
            triage_outcome = _run_triage_stage(
                settings,
                tasks,
                runs,
                task,
                owner,
                triage_config,
                triage_caller,
                stored.issue,
                report["attempts"],
                existing=triage_result,
            )
            if triage_outcome.result is not None:
                triage_result = triage_outcome.result
                report["triage"] = triage_result.model_dump()
            if triage_outcome.status != "preparing":
                return _finish_task(
                    tasks,
                    tasks.get(task.id),
                    owner,
                    triage_outcome.status,
                    triage_outcome.error,
                    report_path,
                    report,
                    stage="triage",
                )
            try:
                tasks.set_status(task.id, owner, "preparing")
            except DatabaseError:
                latest = tasks.get(task.id)
                if latest.cancel_requested_at is not None:
                    return _finish_task(
                        tasks,
                        latest,
                        owner,
                        "cancelled",
                        "任务已请求取消",
                        report_path,
                        report,
                        stage="triage",
                    )
                raise ExecutionError(f"任务 {task.id} 无法进入准备阶段")
            task = tasks.get(task.id)
        else:
            if triage_result is not None:
                report["triage"] = triage_result.model_dump()

        if triage_result is None:
            return _finish_task(
                tasks,
                task,
                owner,
                "failed",
                "任务缺少可复用的判断结果，不能继续开发",
                report_path,
                report,
                stage="triage",
            )

        latest = tasks.get(task.id)
        budget_reason = _budget_reason(latest)
        if latest.cancel_requested_at is not None:
            return _finish_task(
                tasks,
                latest,
                owner,
                "cancelled",
                "任务已请求取消",
                report_path,
                report,
                stage="triage",
            )
        if budget_reason:
            return _finish_task(
                tasks,
                latest,
                owner,
                "needs_human",
                budget_reason,
                report_path,
                report,
                stage="triage",
            )

        report["stage"] = "development"
        development = run_development_stage(
            settings,
            latest,
            owner,
            workspace_root=workspace_root,
            issue=stored.issue,
            triage_result=triage_result,
            executor=executor if executor is not None else PiExecutor(),
            config=executor_config,
        )
        report["workspace"] = development.workspace
        report["development"] = development.development
        report["candidate_sha"] = development.candidate_sha
        report["note"] = development.note
        return _finish_task(
            tasks,
            tasks.get(task.id),
            owner,
            development.status,
            development.error,
            report_path,
            report,
            stage="development",
            candidate_sha=development.candidate_sha,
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
                report,
                stage=report["stage"],
            )
        except Exception:
            logger.exception("agent 任务取消失败：id=%s", task.id)
        raise
    except Exception as exc:
        # 未预期异常也要结束活动状态，避免任务一直占用租约。
        logger.exception("agent 任务异常：id=%s", task.id)
        try:
            _finish_task(
                tasks,
                tasks.get(task.id),
                owner,
                "failed",
                f"agent 任务异常：{exc}",
                report_path,
                report,
                stage=report["stage"],
            )
        except Exception:
            logger.exception("agent 任务失败状态写入失败：id=%s", task.id)
        raise ExecutionError(f"agent 任务异常：{exc}") from exc


def _run_triage_stage(
    settings: Settings,
    tasks: TaskStore,
    runs: RunStore,
    task: Task,
    owner: str,
    config: TriageConfig,
    triage_caller: Callable[[str], TriageCall] | None,
    issue: Issue,
    attempts: list[dict[str, Any]],
    *,
    existing: TriageResult | None,
) -> TriageStageOutcome:
    # 调用判断 Agent 并按结果决定继续、重试或转人工；已通过的调用不重复执行。
    if existing is not None and evaluate_triage(existing).outcome == "pass":
        return TriageStageOutcome("preparing", result=existing)

    caller = triage_caller
    if caller is None:
        agent = build_triage_agent(settings, config)

        def caller(text: str) -> TriageCall:
            # 默认调用 Agno 判断 Agent；测试可以注入替身。
            return call_triage_agent(agent, text)

    prompt = build_triage_prompt(task.repository, issue)
    stale = runs.active_agent_run(task.id, "triage")
    if stale is not None:
        runs.finish_agent_run(stale.id, "failed", error="上次判断调用中断")
    previous = [run.attempt for run in runs.list_agent_runs(task.id) if run.role == "triage"]
    attempt_number = max(previous, default=0) + 1
    last_error: str | None = None

    for _ in range(config.max_attempts):
        current = tasks.get(task.id)
        if current.cancel_requested_at is not None:
            return TriageStageOutcome("cancelled", "任务已请求取消")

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
            return TriageStageOutcome("cancelled", "任务已请求取消", result)

        if evaluation.outcome == "pass":
            return TriageStageOutcome("preparing", result=result)
        if evaluation.outcome == "needs_human":
            return TriageStageOutcome("needs_human", evaluation.reason, result)
        last_error = evaluation.reason
        attempt_number += 1

    message = last_error or "判断调用未完成"
    return TriageStageOutcome(
        "needs_human",
        f"判断未完成，已尝试 {config.max_attempts} 次：{message}",
    )


def _load_triage_result(runs: RunStore, task_id: int) -> TriageResult | None:
    # 恢复时只复用已成功的判断结果，格式不完整时让调用方停下。
    for run in reversed(runs.list_agent_runs(task_id)):
        if run.role != "triage" or run.status != "succeeded" or run.result is None:
            continue
        try:
            return TriageResult.model_validate(run.result)
        except Exception:
            return None
    return None


def _finish_task(
    tasks: TaskStore,
    task: Task,
    owner: str,
    status: str,
    error: str | None,
    report_path: Path,
    report: dict[str, Any],
    *,
    stage: str,
    candidate_sha: str | None = None,
) -> dict[str, Any]:
    # 写报告并推进任务状态；取消请求优先于其他非终态结果。
    if task.cancel_requested_at is not None and status != "cancelled":
        status = "cancelled"
        error = "任务已请求取消"
    report["stage"] = stage
    report["status"] = status
    report["error"] = error
    report["candidate_sha"] = candidate_sha or report.get("candidate_sha")
    report["finished_at"] = datetime.now(UTC).isoformat()
    report_written = _write_report(report_path, report)

    try:
        tasks.set_status(
            task.id,
            owner,
            status,
            error=error,
            candidate_sha=candidate_sha,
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
        report["finished_at"] = datetime.now(UTC).isoformat()
        report_written = _write_report(report_path, report)
        tasks.set_status(
            task.id,
            owner,
            status,
            error=error,
            report_path=str(report_path) if report_written else None,
        )

    logger.info("agent 任务结束：id=%s 阶段=%s 状态=%s", task.id, stage, status)
    return {"task": tasks.get(task.id).to_dict(), "report": report}


def _budget_reason(task: Task) -> str | None:
    # 只按任务冻结的预算判断，没有预算的任务不在阶段边界拦停。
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
        logger.warning("agent 报告写入失败：%s %s", path, exc)
        return False
    return True
