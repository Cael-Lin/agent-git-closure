import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agent_git_closure.execution.errors import ExecutionError

ERROR_TAIL_CHARS = 4000


@dataclass(frozen=True)
class CommandResult:
    # 一次子进程的退出码、合并输出和超时标记；超时没有退出码。
    exit_code: int | None
    output: str
    timed_out: bool = False


def sanitize(text: str, sensitive: Sequence[str] = ()) -> str:
    # 把令牌等敏感值替换掉，避免写进日志、报告或错误提示。
    for value in sensitive:
        if value:
            text = text.replace(value, "***")
    return text


def output_tail(result: CommandResult, limit: int = ERROR_TAIL_CHARS) -> str:
    # 只保留输出末尾，错误提示里不塞整段构建日志。
    text = result.output.strip()
    if len(text) > limit:
        text = "..." + text[-limit:]
    return text or "无输出"


def run_command(
    args: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    sensitive: Sequence[str] = (),
) -> CommandResult:
    # 执行外部命令并合并标准错误；超时作为结果返回，由调用方决定是否算任务失败。
    try:
        completed = subprocess.run(
            list(args),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        return CommandResult(
            exit_code=None,
            output=sanitize(output, sensitive) + "\n[agc] 命令超时\n",
            timed_out=True,
        )
    except FileNotFoundError:
        raise ExecutionError(f"找不到程序：{args[0]}") from None
    except OSError as exc:
        raise ExecutionError(f"无法启动程序：{args[0]}（{exc.strerror or exc}）") from None
    return CommandResult(
        exit_code=completed.returncode,
        output=sanitize(completed.stdout or "", sensitive),
    )
