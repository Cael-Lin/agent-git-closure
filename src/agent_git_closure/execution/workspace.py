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


@dataclass(frozen=True)
class CandidateCommit:
    # 应用代码生成的候选提交；没有净改动时不产生新提交。
    status: str
    base_sha: str
    head_sha: str
    branch: str
    changed_files: list[str]
    commits: int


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


def finalize_candidate(
    repo: Path,
    base_sha: str,
    expected_branch: str,
    message: str,
) -> CandidateCommit:
    # 校验分支和基线祖先后提交工作区改动，最终 HEAD 作为候选提交。
    repo = repo.resolve()
    if not repo.is_dir():
        raise ExecutionError(f"工作区不存在或不是目录：{repo}")
    if not base_sha.strip():
        raise ExecutionError("候选提交的基线 SHA 不能为空")
    if not expected_branch.strip():
        raise ExecutionError("候选提交的预期分支不能为空")
    if not message.strip():
        raise ExecutionError("候选提交说明不能为空")

    def git(*args: str) -> CommandResult:
        # 在候选工作区执行 git，并把失败转换成可读错误。
        result = run_command(["git", *args], timeout=GIT_TIMEOUT_SECONDS, cwd=repo)
        if result.timed_out:
            raise ExecutionError(f"git {args[0]} 超时：{output_tail(result)}")
        return result

    branch = git("symbolic-ref", "--short", "HEAD")
    current_branch = branch.output.strip()
    if branch.exit_code != 0 or current_branch != expected_branch:
        actual = current_branch or "未知分支"
        raise ExecutionError(f"工作区分支已被切换：期望 {expected_branch}，实际 {actual}")

    ancestor = git("merge-base", "--is-ancestor", base_sha, "HEAD")
    if ancestor.exit_code != 0:
        raise ExecutionError("基线提交不是当前 HEAD 的祖先，工作区历史可能被改写")

    added = git("add", "-A")
    if added.exit_code != 0:
        raise ExecutionError(f"git add 失败：{output_tail(added)}")

    staged = git("diff", "--cached", "--quiet")
    if staged.exit_code not in (0, 1):
        raise ExecutionError(f"git diff 失败：{output_tail(staged)}")
    if staged.exit_code == 1:
        committed = git(
            "-c",
            "user.name=agent-git-closure",
            "-c",
            "user.email=agc@localhost",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--no-verify",
            "-m",
            message,
        )
        if committed.exit_code != 0:
            raise ExecutionError(f"生成候选提交失败：{output_tail(committed)}")

    head = git("rev-parse", "HEAD")
    head_sha = head.output.strip()
    if head.exit_code != 0 or not head_sha:
        raise ExecutionError(f"读取候选提交失败：{output_tail(head)}")

    branch_after = git("symbolic-ref", "--short", "HEAD")
    if branch_after.exit_code != 0 or branch_after.output.strip() != expected_branch:
        raise ExecutionError("生成候选提交后工作区分支发生变化")

    ancestor_after = git("merge-base", "--is-ancestor", base_sha, head_sha)
    if ancestor_after.exit_code != 0:
        raise ExecutionError("生成候选提交后基线不再是 HEAD 的祖先")

    changed = git("diff", "--quiet", base_sha, head_sha, "--")
    if changed.exit_code not in (0, 1):
        raise ExecutionError(f"比较候选提交失败：{output_tail(changed)}")
    if changed.exit_code == 0:
        return CandidateCommit(
            status="no_changes",
            base_sha=base_sha,
            head_sha=head_sha,
            branch=expected_branch,
            changed_files=[],
            commits=0,
        )

    files = git("diff", "--name-only", base_sha, head_sha)
    if files.exit_code != 0:
        raise ExecutionError(f"读取变更文件失败：{output_tail(files)}")
    count = git("rev-list", "--count", f"{base_sha}..{head_sha}")
    if count.exit_code != 0:
        raise ExecutionError(f"读取候选提交数量失败：{output_tail(count)}")
    return CandidateCommit(
        status="committed",
        base_sha=base_sha,
        head_sha=head_sha,
        branch=expected_branch,
        changed_files=sorted(line for line in files.output.splitlines() if line),
        commits=int(count.output.strip() or 0),
    )
