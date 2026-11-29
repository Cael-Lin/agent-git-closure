import json
import logging
import os
import shutil
import socket
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from agent_git_closure.app.settings import Settings
from agent_git_closure.db.task_store import Task, TaskStore
from agent_git_closure.execution.container import TaskContainer, cleanup_stale_containers
from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.workspace import prepare_workspace

logger = logging.getLogger(__name__)

DEFAULT_WORKSPACE_ROOT = Path(".agc")
# 租约从领取时开始计算，要覆盖检出、镜像拉取和全部检查，避免准备阶段被误判为过期。
MIN_LEASE_SECONDS = 1800
LEASE_BUFFER_SECONDS = 600


def create_task(
    settings: Settings,
    repository: str,
    issue_number: int,
    image: str,
    checks: list[str],
    check_timeout_seconds: int,
) -> tuple[Task, bool]:
    # 校验人工输入后创建任务；同一 issue 已有活动任务时直接复用。
    repository = repository.strip()
    image = image.strip()
    commands = [command.strip() for command in checks if command.strip()]

    try:
        repository = Settings.validate_repositories([repository])[0]
    except ValueError as exc:
        raise ExecutionError(str(exc)) from None
    if issue_number <= 0:
        raise ExecutionError("issue 编号必须大于 0")
    if not image or len(image) > 300:
        raise ExecutionError("镜像名称不能为空，且不能超过 300 个字符")
    if not commands:
        raise ExecutionError("至少需要一条非空的检查命令")
    if check_timeout_seconds <= 0:
        raise ExecutionError("单条检查超时时间必须大于 0 秒")

    task, created = TaskStore(settings).create(
        repository, issue_number, image, commands, check_timeout_seconds
    )
    if created:
        logger.info(
            "任务已创建：id=%s 仓库=%s issue=%s 镜像=%s",
            task.id,
            task.repository,
            task.issue_number,
            task.image,
        )
    else:
        logger.info(
            "复用活动任务：id=%s 仓库=%s issue=%s",
            task.id,
            task.repository,
            task.issue_number,
        )
    return task, created


def run_task(
    settings: Settings, task_id: int, *, workspace_root: Path = DEFAULT_WORKSPACE_ROOT
) -> dict[str, Any]:
    # 领取任务后依次检出、启动容器、执行检查，最后写报告并结束任务。
    store = TaskStore(settings)
    task = store.get(task_id)
    # 三角色流程还没有接入执行命令，不能让基线流程领取 agent 任务。
    if task.flow != "baseline":
        raise ExecutionError(f"任务 {task_id} 属于 {task.flow} 流程，当前版本还不能执行")
    owner = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
    lease_seconds = max(
        MIN_LEASE_SECONDS,
        task.check_timeout_seconds * max(len(task.checks), 1) + LEASE_BUFFER_SECONDS,
    )
    task = store.claim(task_id, owner, lease_seconds)

    # 统一用绝对路径，换一个工作目录执行 tasks show 时仍能找到工作区、日志和报告。
    workspace_root = workspace_root.resolve()
    task_dir = workspace_root / "tasks" / str(task_id)
    log_dir = task_dir / "logs"
    report_path = task_dir / "report.json"

    started_at = datetime.now(UTC)
    check_results: list[dict[str, Any]] = []
    workspace = None
    container: TaskContainer | None = None
    status = "failed"
    error: str | None = None

    logger.info(
        "任务开始：id=%s 仓库=%s issue=%s 镜像=%s",
        task.id,
        task.repository,
        task.issue_number,
        task.image,
    )
    try:
        # 目录创建失败也要进入结束流程，避免任务停在 running 直到租约过期。
        # 重跑时清掉上一次的日志和报告，避免两次执行的证据混在同一目录。
        if log_dir.exists():
            shutil.rmtree(log_dir)
        report_path.unlink(missing_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)
        cleanup_stale_containers(task.id)
        workspace = prepare_workspace(settings, task.id, task.repository, root=workspace_root)
        store.record_context(
            task.id,
            owner,
            str(workspace.path),
            workspace.base_branch,
            workspace.base_sha,
        )
        logger.info(
            "工作区已准备：task=%s 分支=%s 提交=%s",
            task.id,
            workspace.base_branch,
            workspace.base_sha,
        )

        container = TaskContainer(task.id, task.image)
        container.start(workspace.path)

        passed = True
        for index, command in enumerate(task.checks, start=1):
            check_log = log_dir / f"check-{index}.log"
            check_started = datetime.now(UTC)
            result = container.exec(command, task.check_timeout_seconds, check_log)
            check_finished = datetime.now(UTC)
            check_results.append(
                {
                    "command": command,
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                    "log_path": str(check_log),
                    "started_at": check_started.isoformat(),
                    "finished_at": check_finished.isoformat(),
                }
            )
            logger.info(
                "检查完成：task=%s 序号=%s 退出码=%s 超时=%s",
                task.id,
                index,
                result.exit_code,
                result.timed_out,
            )
            if result.timed_out:
                error = f"检查命令超时：{command}"
                passed = False
                break
            if result.exit_code != 0:
                error = f"检查命令失败（退出码 {result.exit_code}）：{command}"
                passed = False
                break
        if passed:
            status = "succeeded"
    except ExecutionError as exc:
        error = str(exc)
        logger.warning("任务执行失败：id=%s 原因=%s", task.id, exc)
    except KeyboardInterrupt:
        error = "任务已取消"
        raise
    except Exception as exc:
        error = f"执行异常：{exc}"
        raise
    finally:
        if container is not None:
            container.close()

        finished_at = datetime.now(UTC)
        report: dict[str, Any] = {
            "task_id": task.id,
            "repository": task.repository,
            "issue_number": task.issue_number,
            "issue_title": task.issue_title,
            "image": task.image,
            "base_branch": workspace.base_branch if workspace else None,
            "base_sha": workspace.base_sha if workspace else None,
            "workspace": str(workspace.path) if workspace else None,
            "status": status,
            "error": error,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "checks": check_results,
        }
        report_written = _write_report(report_path, report)

        try:
            owned = store.finish(
                task.id, owner, status, error, str(report_path) if report_written else None
            )
            if not owned:
                logger.warning("任务 %s 的租约已失效，未写入结束状态", task.id)
        except Exception:
            # 数据库收尾失败要暴露出来，不能让调用方误以为任务已正常结束。
            logger.exception("任务 %s 结束状态写入失败", task.id)
            raise

    logger.info("任务结束：id=%s 状态=%s", task.id, status)
    return {"task": store.get(task.id).to_dict(), "report": report}


def _write_report(path: Path, report: dict[str, Any]) -> bool:
    # 报告写入失败只记录日志，任务结果仍以数据库状态为准。
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("报告写入失败：%s %s", path, exc)
        return False
    return True
