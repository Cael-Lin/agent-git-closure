import logging
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from agent_git_closure.agents.triage import TriageResult
from agent_git_closure.app.settings import Settings
from agent_git_closure.db.connection import DatabaseError
from agent_git_closure.db.run_store import RunStore, TaskRound
from agent_git_closure.db.task_store import Task, TaskStore
from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.executor import (
    Executor,
    ExecutorConfig,
    ExecutorRequest,
    ExecutorResult,
    build_development_prompt,
)
from agent_git_closure.execution.workspace import (
    PreparedWorkspace,
    finalize_candidate,
    prepare_workspace,
)
from agent_git_closure.integrations.github.models import Issue

logger = logging.getLogger(__name__)

DEFAULT_MAX_ROUNDS = 3
TASK_BRANCH_PREFIX = "agc/task-"


@dataclass(frozen=True)
class DevelopmentOutcome:
    # 开发阶段的结果；状态仍由 task_flow 统一写入任务和报告。
    status: str
    error: str | None = None
    note: str | None = None
    candidate_sha: str | None = None
    workspace: dict[str, Any] | None = None
    development: dict[str, Any] | None = None


def run_development_stage(
    settings: Settings,
    task: Task,
    owner: str,
    *,
    workspace_root: Path,
    issue: Issue,
    triage_result: TriageResult,
    executor: Executor,
    config: ExecutorConfig,
) -> DevelopmentOutcome:
    # 准备任务工作区、开始开发轮次、调用执行器并生成候选提交。
    tasks = TaskStore(settings)
    runs = RunStore(settings)
    task_dir = (workspace_root.resolve() / "tasks" / str(task.id)).resolve()
    secrets = tuple(settings.secret_values())

    current = tasks.get(task.id)
    if current.cancel_requested_at is not None:
        return DevelopmentOutcome("cancelled", "任务已请求取消")

    active = runs.active_round(task.id)
    stale_run = runs.active_agent_run(task.id, "development")
    if stale_run is not None:
        runs.finish_agent_run(stale_run.id, "failed", error="上次开发调用中断")

    if active is not None and active.status == "testing" and active.candidate_sha:
        # 候选提交已落库但任务状态没来得及推进时，直接补写 testing，不重复调用执行器。
        if current.status == "coding":
            workspace_info = {
                "path": current.workspace,
                "branch": f"{TASK_BRANCH_PREFIX}{task.id}",
                "base_branch": current.base_branch,
                "base_sha": active.base_sha,
            }
            return DevelopmentOutcome(
                "testing",
                note="候选提交已记录，补写任务状态；测试阶段尚未实现。",
                candidate_sha=active.candidate_sha,
                workspace=workspace_info,
                development={
                    "round_id": active.id,
                    "round_number": active.round_number,
                    "trigger": active.trigger,
                    "adapter": config.adapter,
                    "adapter_version": config.version,
                    "image": config.image,
                    "provider": config.provider,
                    "model": config.model,
                    "status": "recovered",
                    "summary": "候选提交已记录，补写任务状态",
                    "candidate_sha": active.candidate_sha,
                    "changed_files": [],
                    "usage": {},
                    "cost_usd": None,
                    "error": None,
                    "artifacts": {},
                    "workspace": workspace_info,
                },
            )
        return DevelopmentOutcome(
            "failed",
            f"轮次 {active.id} 已进入 {active.status}，当前版本只实现开发阶段",
        )

    if active is not None and active.status != "coding":
        return DevelopmentOutcome(
            "failed",
            f"轮次 {active.id} 已进入 {active.status}，当前版本只实现开发阶段",
        )

    if active is not None and current.status == "coding":
        # 进程中断后不沿用可能只改了一半的工作区，结束旧轮次后重新准备。
        _finish_round_safely(runs, active.id, "failed", "上次开发阶段中断，重新准备")
        active = None

    prepared: PreparedWorkspace | None = None
    if active is None:
        try:
            max_rounds = _max_rounds(current)
        except ExecutionError as exc:
            return DevelopmentOutcome("failed", str(exc))
        if current.current_round >= max_rounds:
            return DevelopmentOutcome(
                "needs_human",
                f"任务已达到轮次上限 {max_rounds}，需要人工检查后再继续",
            )
        try:
            prepared = prepare_workspace(
                settings,
                task.id,
                task.repository,
                root=workspace_root,
            )
        except ExecutionError as exc:
            return DevelopmentOutcome("needs_human", f"准备工作区失败：{exc}")
        try:
            tasks.record_context(
                task.id,
                owner,
                str(prepared.path),
                prepared.base_branch,
                prepared.base_sha,
            )
        except DatabaseError as exc:
            return DevelopmentOutcome("needs_human", f"保存工作区信息失败：{exc}")
        trigger = "initial" if current.current_round == 0 else "manual_retry"
        try:
            active = runs.start_round(task.id, trigger, prepared.base_sha)
        except DatabaseError as exc:
            return DevelopmentOutcome("needs_human", f"开始开发轮次失败：{exc}")
        try:
            tasks.set_status(task.id, owner, "coding")
        except DatabaseError:
            latest = tasks.get(task.id)
            if latest.cancel_requested_at is not None:
                _finish_round_safely(runs, active.id, "cancelled", "任务已请求取消")
                return DevelopmentOutcome("cancelled", "任务已请求取消")
            raise
    else:
        if not current.workspace or not current.base_branch:
            return DevelopmentOutcome("failed", "活动轮次存在，但任务缺少工作区信息")
        workspace_path = Path(current.workspace).resolve()
        if not workspace_path.is_relative_to(task_dir) or not workspace_path.is_dir():
            return DevelopmentOutcome("failed", f"任务工作区不可用或越界：{workspace_path}")
        prepared = PreparedWorkspace(
            path=workspace_path,
            base_branch=current.base_branch,
            base_sha=active.base_sha,
        )
        if current.status == "preparing":
            try:
                tasks.set_status(task.id, owner, "coding")
            except DatabaseError:
                latest = tasks.get(task.id)
                if latest.cancel_requested_at is not None:
                    _finish_round_safely(runs, active.id, "cancelled", "任务已请求取消")
                    return DevelopmentOutcome("cancelled", "任务已请求取消")
                raise

    current = tasks.get(task.id)
    if current.cancel_requested_at is not None:
        _finish_round_safely(runs, active.id, "cancelled", "任务已请求取消")
        return DevelopmentOutcome("cancelled", "任务已请求取消")

    workspace_info = {
        "path": str(prepared.path),
        "branch": f"{TASK_BRANCH_PREFIX}{task.id}",
        "base_branch": prepared.base_branch,
        "base_sha": prepared.base_sha,
    }
    previous = [run.attempt for run in runs.list_agent_runs(task.id) if run.role == "development"]
    attempt = max(previous, default=0) + 1
    try:
        prompt = build_development_prompt(
            task.repository,
            issue,
            triage_result,
            round_number=active.round_number,
            base_sha=active.base_sha,
        )
        run = runs.start_agent_run(
            task.id,
            "development",
            attempt,
            config.model,
            round_id=active.id,
            provider=config.provider,
            adapter=config.adapter,
            adapter_version=config.version,
            input_summary={
                "repository": task.repository,
                "issue_number": task.issue_number,
                "round_number": active.round_number,
                "base_sha": active.base_sha,
                "attempt": attempt,
            },
        )
    except DatabaseError as exc:
        _finish_round_safely(runs, active.id, "failed", f"写入开发调用失败：{exc}")
        return DevelopmentOutcome("needs_human", f"写入开发调用失败：{exc}")
    except ExecutionError as exc:
        _finish_round_safely(runs, active.id, "failed", str(exc))
        return DevelopmentOutcome("failed", str(exc))

    request = ExecutorRequest(
        task_id=task.id,
        round_id=active.id,
        round_number=active.round_number,
        attempt=attempt,
        workspace=prepared.path,
        base_sha=active.base_sha,
        prompt=prompt,
        config=config,
        artifact_dir=task_dir / f"round-{active.round_number}",
        secrets=secrets,
        api_key=settings.pi_api_key.get_secret_value().strip() if settings.pi_api_key else "",
    )
    logger.info(
        "开发阶段开始：id=%s 轮次=%s 执行器=%s 镜像=%s 模型=%s",
        task.id,
        active.round_number,
        config.adapter,
        config.image,
        config.model,
    )
    try:
        result = executor.run(request)
    except KeyboardInterrupt:
        _finish_run_safely(runs, run.id, "cancelled", error="任务已取消")
        _finish_round_safely(runs, active.id, "cancelled", "任务已取消")
        raise
    except ExecutionError as exc:
        _finish_run_safely(runs, run.id, "failed", error=str(exc))
        _finish_round_safely(runs, active.id, "failed", str(exc))
        return DevelopmentOutcome("failed", str(exc))
    except Exception as exc:
        error = f"开发执行器异常：{type(exc).__name__}"
        logger.exception("开发执行器异常：id=%s 轮次=%s", task.id, active.round_number)
        _finish_run_safely(runs, run.id, "failed", error=error)
        _finish_round_safely(runs, active.id, "failed", error)
        return DevelopmentOutcome("failed", error)

    latest = tasks.get(task.id)
    if latest.cancel_requested_at is not None or result.status == "cancelled":
        _finish_run_safely(
            runs,
            run.id,
            "cancelled",
            result=_result_dict(result),
            usage=result.usage,
            cost_usd=result.cost_usd,
            error="任务已取消",
        )
        _finish_round_safely(runs, active.id, "cancelled", "任务已取消")
        return DevelopmentOutcome("cancelled", "任务已取消")

    hit_paths = _redact_artifacts(result, secrets)
    development = _development_dict(active, attempt, result, workspace_info, config)
    if hit_paths:
        error = "开发产物中发现已配置密钥，已原地脱敏；请检查并轮换"
        _finish_run_safely(
            runs,
            run.id,
            "failed",
            result=_result_dict(result),
            usage=result.usage,
            cost_usd=result.cost_usd,
            error=error,
        )
        _finish_round_safely(runs, active.id, "failed", error)
        development["secret_scan"] = hit_paths
        development["error"] = error
        return DevelopmentOutcome(
            "failed",
            error,
            workspace=workspace_info,
            development=development,
        )

    if result.status == "no_changes":
        _finish_run_safely(
            runs,
            run.id,
            "succeeded",
            result=_result_dict(result),
            usage=result.usage,
            cost_usd=result.cost_usd,
        )
        _finish_round_safely(
            runs,
            active.id,
            "failed",
            result.error or "执行器没有产生代码改动",
        )
        development = _development_dict(active, attempt, result, workspace_info, config)
        return DevelopmentOutcome(
            "needs_human",
            result.error or "执行器没有产生代码改动，任务需要人工检查",
            workspace=workspace_info,
            development=development,
        )

    if result.status == "succeeded":
        try:
            candidate = finalize_candidate(
                prepared.path,
                active.base_sha,
                f"{TASK_BRANCH_PREFIX}{task.id}",
                f"agc: 处理 issue #{task.issue_number}（第 {active.round_number} 轮）",
            )
        except ExecutionError as exc:
            _finish_run_safely(
                runs,
                run.id,
                "failed",
                result=_result_dict(result),
                usage=result.usage,
                cost_usd=result.cost_usd,
                error=str(exc),
            )
            _finish_round_safely(runs, active.id, "failed", str(exc))
            development["error"] = str(exc)
            return DevelopmentOutcome(
                "failed",
                str(exc),
                workspace=workspace_info,
                development=development,
            )
        if candidate.status == "no_changes":
            result = replace(
                result,
                status="no_changes",
                candidate_sha=None,
                error="执行器没有产生代码改动",
            )
            _finish_run_safely(
                runs,
                run.id,
                "succeeded",
                result=_result_dict(result),
                usage=result.usage,
                cost_usd=result.cost_usd,
            )
            _finish_round_safely(runs, active.id, "failed", "执行器没有产生代码改动")
            development = _development_dict(active, attempt, result, workspace_info, config)
            development["error"] = result.error
            return DevelopmentOutcome(
                "needs_human",
                "执行器没有产生代码改动，任务需要人工检查",
                workspace=workspace_info,
                development=development,
            )

        result = replace(
            result,
            candidate_sha=candidate.head_sha,
            changed_files=candidate.changed_files or result.changed_files,
        )
        _finish_run_safely(
            runs,
            run.id,
            "succeeded",
            result=_result_dict(result),
            usage=result.usage,
            cost_usd=result.cost_usd,
        )
        try:
            runs.record_candidate(active.id, candidate.head_sha)
        except DatabaseError as exc:
            _finish_round_safely(runs, active.id, "failed", f"记录候选提交失败：{exc}")
            return DevelopmentOutcome(
                "failed",
                f"记录候选提交失败：{exc}",
                workspace=workspace_info,
                development=development,
            )
        development = _development_dict(active, attempt, result, workspace_info, config)
        logger.info(
            "开发阶段完成：id=%s 轮次=%s 候选=%s 文件=%s",
            task.id,
            active.round_number,
            candidate.head_sha,
            len(result.changed_files),
        )
        return DevelopmentOutcome(
            "testing",
            note="开发完成并生成候选提交；测试阶段尚未实现，任务停在 testing。",
            candidate_sha=candidate.head_sha,
            workspace=workspace_info,
            development=development,
        )

    run_status = "timed_out" if result.status == "timed_out" else "failed"
    _finish_run_safely(
        runs,
        run.id,
        run_status,
        result=_result_dict(result),
        usage=result.usage,
        cost_usd=result.cost_usd,
        error=result.error,
    )
    _finish_round_safely(
        runs,
        active.id,
        "failed",
        result.error or f"开发执行器返回 {result.status}",
    )
    development = _development_dict(active, attempt, result, workspace_info, config)
    return DevelopmentOutcome(
        "needs_human",
        result.error or f"开发执行器返回 {result.status}",
        workspace=workspace_info,
        development=development,
    )


def _max_rounds(task: Task) -> int:
    # 轮次上限来自任务预算，未配置时使用默认值。
    budget = task.budget or {}
    value = budget.get("max_rounds", DEFAULT_MAX_ROUNDS)
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 10:
        raise ExecutionError("任务预算中的 max_rounds 必须是 1 到 10 之间的整数")
    return value


def _result_dict(result: ExecutorResult) -> dict[str, Any]:
    # 落库的结果必须是 JSON 可序列化结构，费用单独按字符串保存。
    data = asdict(result)
    data["cost_usd"] = str(result.cost_usd) if result.cost_usd is not None else None
    return data


def _development_dict(
    round_: TaskRound,
    attempt: int,
    result: ExecutorResult,
    workspace: dict[str, Any],
    config: ExecutorConfig,
) -> dict[str, Any]:
    # 报告只保留开发阶段的摘要和证据路径，不复制完整事件内容。
    return {
        "round_id": round_.id,
        "round_number": round_.round_number,
        "trigger": round_.trigger,
        "attempt": attempt,
        "adapter": config.adapter,
        "adapter_version": config.version,
        "image": config.image,
        "provider": config.provider,
        "model": config.model,
        "status": result.status,
        "summary": result.summary,
        "candidate_sha": result.candidate_sha,
        "changed_files": list(result.changed_files),
        "usage": result.usage,
        "cost_usd": str(result.cost_usd) if result.cost_usd is not None else None,
        "error": result.error,
        "artifacts": dict(result.artifacts),
        "workspace": workspace,
    }


def _redact_artifacts(result: ExecutorResult, secrets: tuple[str, ...]) -> list[str]:
    # 扫描开发产物，命中密钥时原地替换并返回路径。
    hits: list[str] = []
    for value in result.artifacts.values():
        path = Path(value)
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        safe = text
        for secret in secrets:
            if secret:
                safe = safe.replace(secret, "[已隐藏]")
        if safe != text:
            path.write_text(safe, encoding="utf-8")
            hits.append(str(path))
    return sorted(set(hits))


def _finish_run_safely(
    runs: RunStore,
    run_id: int,
    status: str,
    *,
    result: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
    cost_usd: Any = None,
    error: str | None = None,
) -> None:
    # 收尾失败只记录日志，保留现场供恢复时核对，不覆盖主要错误。
    try:
        runs.finish_agent_run(
            run_id,
            status,
            result=result,
            usage=usage,
            cost_usd=cost_usd,
            error=error,
        )
    except DatabaseError as exc:
        logger.warning("结束开发调用失败：run=%s 状态=%s 原因=%s", run_id, status, exc)


def _finish_round_safely(runs: RunStore, round_id: int, status: str, error: str) -> None:
    # 轮次可能已经被取消或结束，收尾失败不阻止任务状态继续推进。
    try:
        runs.finish_round(round_id, status, error=error)
    except DatabaseError as exc:
        logger.warning("结束开发轮次失败：round=%s 状态=%s 原因=%s", round_id, status, exc)
