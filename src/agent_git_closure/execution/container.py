import logging
import os
from pathlib import Path
from uuid import uuid4

from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.process import CommandResult, output_tail, run_command

logger = logging.getLogger(__name__)

DOCKER_PROBE_TIMEOUT_SECONDS = 15
DOCKER_START_TIMEOUT_SECONDS = 120
DOCKER_STOP_TIMEOUT_SECONDS = 60
CONTAINER_HOME = "/tmp/agc-home"


def cleanup_stale_containers(task_id: int) -> None:
    # 进程崩溃可能留下同任务的容器，重跑前先删除，避免两个容器同时改同一工作区。
    listed = run_command(
        ["docker", "ps", "-aq", "--filter", f"label=agc.task_id={task_id}"],
        timeout=DOCKER_PROBE_TIMEOUT_SECONDS,
    )
    if listed.timed_out or listed.exit_code != 0:
        raise ExecutionError(f"检查遗留任务容器失败：{output_tail(listed)}")
    names = listed.output.split()
    if not names:
        return
    removed = run_command(["docker", "rm", "-f", *names], timeout=DOCKER_STOP_TIMEOUT_SECONDS)
    if removed.timed_out or removed.exit_code != 0:
        raise ExecutionError(f"删除遗留任务容器失败：{output_tail(removed)}")


class TaskContainer:
    # 管理一个任务专属容器：启动常驻进程、逐条执行命令、结束时强制删除。

    def __init__(self, task_id: int, image: str) -> None:
        # 容器名带随机后缀，同一任务重跑时不会撞上残留容器。
        self.task_id = task_id
        self.image = image
        self.name = f"agc-task-{task_id}-{uuid4().hex[:8]}"
        self._may_exist = False

    def start(self, workspace: Path) -> None:
        # 确认 Docker 可用后启动常驻容器，并把工作区挂载到 /workspace。
        probe = run_command(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            timeout=DOCKER_PROBE_TIMEOUT_SECONDS,
        )
        if probe.timed_out or probe.exit_code != 0:
            raise ExecutionError(f"Docker 不可用：{output_tail(probe)}")

        args = [
            "docker",
            "run",
            "-d",
            "--name",
            self.name,
            "--label",
            f"agc.task_id={self.task_id}",
            "--label",
            "agc.managed=true",
            "-v",
            f"{workspace.resolve()}:/workspace",
            "-w",
            "/workspace",
            "-e",
            f"HOME={CONTAINER_HOME}",
        ]
        if hasattr(os, "getuid"):
            # 使用宿主机当前用户，避免挂载目录里的文件变成 root 所有。
            args += ["--user", f"{os.getuid()}:{os.getgid()}"]
        args += [
            self.image,
            "sh",
            "-c",
            f"mkdir -p {CONTAINER_HOME}; while :; do sleep 3600; done",
        ]

        # docker run 可能已经创建容器后才失败，收尾时仍尝试强制删除。
        self._may_exist = True
        result = run_command(args, timeout=DOCKER_START_TIMEOUT_SECONDS)
        if result.timed_out or result.exit_code != 0:
            raise ExecutionError(f"容器启动失败：{output_tail(result)}")

    def exec(self, command: str, timeout: int, log_path: Path) -> CommandResult:
        # 在容器内执行一条检查命令，并把命令与合并输出写入独立日志。
        log_path.parent.mkdir(parents=True, exist_ok=True)
        header = f"$ {command}\n"
        try:
            result = run_command(
                [
                    "docker",
                    "exec",
                    "--workdir",
                    "/workspace",
                    self.name,
                    "sh",
                    "-lc",
                    command,
                ],
                timeout=timeout,
            )
        except ExecutionError as exc:
            log_path.write_text(header + f"[agc] 启动失败：{exc}\n", encoding="utf-8")
            raise
        text = header + result.output
        if result.timed_out:
            text += "\n[agc] 命令超时，容器将被删除\n"
        log_path.write_text(text, encoding="utf-8")
        return result

    def close(self) -> None:
        # 强制删除容器；清理失败只记日志，不覆盖任务结果。
        if not self._may_exist:
            return
        try:
            result = run_command(
                ["docker", "rm", "-f", self.name], timeout=DOCKER_STOP_TIMEOUT_SECONDS
            )
            if result.exit_code != 0 and "No such container" not in result.output:
                logger.warning("删除任务容器失败：%s %s", self.name, output_tail(result))
        except ExecutionError as exc:
            logger.warning("删除任务容器失败：%s %s", self.name, exc)
        finally:
            self._may_exist = False
