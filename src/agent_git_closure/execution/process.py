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


def _sanitize_file(path: Path, sensitive: Sequence[str]) -> None:
    # 重定向输出可能带出密钥，落盘后立即替换，避免产物直接保留原文。
    if not sensitive or not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    safe = sanitize(text, sensitive)
    if safe != text:
        path.write_text(safe, encoding="utf-8")


def run_command(
    args: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    sensitive: Sequence[str] = (),
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
) -> CommandResult:
    # 执行外部命令；默认合并标准错误，指定文件时把标准输出和错误分开保存。
    if (stdout_path is None) != (stderr_path is None):
        raise ValueError("stdout_path 和 stderr_path 必须同时提供")
    if stdout_path is not None and stdout_path == stderr_path:
        raise ValueError("stdout_path 和 stderr_path 不能是同一个文件")
    if stdout_path is not None and stderr_path is not None:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        timed_out = False
        completed: subprocess.CompletedProcess[str] | None = None
        with (
            stdout_path.open("w", encoding="utf-8") as stdout_file,
            stderr_path.open("w", encoding="utf-8") as stderr_file,
        ):
            try:
                completed = subprocess.run(
                    list(args),
                    cwd=str(cwd) if cwd is not None else None,
                    env=dict(env) if env is not None else None,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                timed_out = True
            except FileNotFoundError:
                raise ExecutionError(f"找不到程序：{args[0]}") from None
            except OSError as exc:
                raise ExecutionError(f"无法启动程序：{args[0]}（{exc.strerror or exc}）") from None
        _sanitize_file(stdout_path, sensitive)
        _sanitize_file(stderr_path, sensitive)
        if timed_out:
            return CommandResult(exit_code=None, output="[agc] 命令超时\n", timed_out=True)
        assert completed is not None
        # 分开保存时不在内存里再合并，调用方直接读取两个文件。
        return CommandResult(exit_code=completed.returncode, output="")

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
