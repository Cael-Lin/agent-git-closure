import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from agent_git_closure.app.settings import Settings
from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.process import CommandResult, output_tail, run_command

CLONE_TIMEOUT_SECONDS = 600
GIT_TIMEOUT_SECONDS = 60
ASKPASS_NAME = "askpass.sh"
# 用户名固定为 x-access-token，密码从环境变量读取，令牌不进入远端 URL。
ASKPASS_SCRIPT = """#!/bin/sh
case "$1" in
  *Username*) printf '%s\\n' "x-access-token" ;;
  *) printf '%s\\n' "$AGC_GIT_TOKEN" ;;
esac
"""


@dataclass(frozen=True)
class PreparedWorkspace:
    # 检出后的工作区路径、默认分支和基线提交。
    path: Path
    base_branch: str
    base_sha: str


def clone_url(repository: str) -> str:
    # github.com 仓库统一使用 HTTPS 克隆，凭据由 askpass 临时提供。
    return f"https://github.com/{repository}.git"


def _check(result: CommandResult, action: str) -> None:
    # 把 git 失败转换成带输出尾部的执行错误。
    if result.timed_out:
        raise ExecutionError(f"{action}超时：{output_tail(result)}")
    if result.exit_code != 0:
        raise ExecutionError(f"{action}失败：{output_tail(result)}")


def _git(
    args: list[str],
    cwd: Path,
    env: dict[str, str],
    sensitive: tuple[str, ...],
    action: str,
) -> str:
    # 在指定工作区执行 git 子命令并返回去掉首尾空白的输出。
    result = run_command(
        ["git", *args],
        timeout=GIT_TIMEOUT_SECONDS,
        cwd=cwd,
        env=env,
        sensitive=sensitive,
    )
    _check(result, action)
    return result.output.strip()


def prepare_checkout(
    settings: Settings,
    repository: str,
    *,
    checkout_dir: Path,
    allowed_root: Path,
    branch: str,
    remote_url: str | None = None,
) -> PreparedWorkspace:
    # 在宿主机克隆默认分支并切出指定分支，工作目录必须落在允许的根目录内。
    allowed_root = allowed_root.resolve()
    checkout_dir = checkout_dir.parent.resolve() / checkout_dir.name
    if not checkout_dir.is_relative_to(allowed_root):
        raise ExecutionError("工作区路径越界，拒绝清理或克隆")
    if checkout_dir.is_symlink():
        if not checkout_dir.resolve().is_relative_to(allowed_root):
            raise ExecutionError("工作区指向目录外，拒绝清理")
        checkout_dir.unlink()
    elif checkout_dir.exists():
        if not checkout_dir.is_dir():
            raise ExecutionError("工作区路径已存在且不是目录")
        if not checkout_dir.resolve().is_relative_to(allowed_root):
            raise ExecutionError("工作区指向目录外，拒绝清理")
        shutil.rmtree(checkout_dir)

    checkout_dir.parent.mkdir(parents=True, exist_ok=True)

    token = settings.github_token.get_secret_value() if settings.github_token else ""
    sensitive = (token,) if token else ()
    env = os.environ.copy()
    # 禁用交互式认证，缺凭据时立即失败，避免任务一直等输入。
    env["GIT_TERMINAL_PROMPT"] = "0"
    askpass: Path | None = None
    if token:
        askpass = checkout_dir.parent / ASKPASS_NAME
        askpass.write_text(ASKPASS_SCRIPT, encoding="utf-8")
        askpass.chmod(0o700)
        env["AGC_GIT_TOKEN"] = token
        env["GIT_ASKPASS"] = str(askpass.resolve())

    try:
        result = run_command(
            [
                "git",
                "clone",
                "--depth",
                "1",
                remote_url or clone_url(repository),
                str(checkout_dir),
            ],
            timeout=CLONE_TIMEOUT_SECONDS,
            env=env,
            sensitive=sensitive,
        )
        _check(result, "检出仓库")

        base_branch = _git(
            ["symbolic-ref", "--short", "HEAD"], checkout_dir, env, sensitive, "读取默认分支"
        )
        base_sha = _git(["rev-parse", "HEAD"], checkout_dir, env, sensitive, "读取基线提交")
        _git(
            ["checkout", "-b", branch],
            checkout_dir,
            env,
            sensitive,
            "创建分支",
        )
    except ExecutionError:
        shutil.rmtree(checkout_dir, ignore_errors=True)
        raise
    finally:
        if askpass is not None:
            askpass.unlink(missing_ok=True)

    return PreparedWorkspace(path=checkout_dir, base_branch=base_branch, base_sha=base_sha)


def prepare_workspace(
    settings: Settings,
    task_id: int,
    repository: str,
    *,
    root: Path = Path(".agc"),
    remote_url: str | None = None,
) -> PreparedWorkspace:
    # 在宿主机克隆默认分支并切出任务分支，返回基线分支和提交。
    tasks_root = (root / "tasks").resolve()
    task_dir = tasks_root / str(task_id)
    if not task_dir.is_relative_to(tasks_root):
        raise ExecutionError(f"任务 {task_id} 的工作区路径越界")
    return prepare_checkout(
        settings,
        repository,
        checkout_dir=task_dir / "repo",
        allowed_root=tasks_root,
        branch=f"agc/task-{task_id}",
        remote_url=remote_url,
    )
