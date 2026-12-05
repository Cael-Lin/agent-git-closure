import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.process import CommandResult, output_tail, run_command

logger = logging.getLogger(__name__)

DOCKER_PROBE_TIMEOUT_SECONDS = 15
DOCKER_START_TIMEOUT_SECONDS = 120
DOCKER_STOP_TIMEOUT_SECONDS = 60
CONTAINER_HOME = "/tmp/agc-home"
IDENTITY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")
KIND_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,20}$")


@dataclass(frozen=True)
class Mount:
    # 挂载到容器的宿主机目录，只读挂载用于提示等不可修改的输入。
    source: Path
    target: str
    read_only: bool = False


def _kind_name(kind: str) -> str:
    # 为日志和错误提示提供可读的容器类型名称。
    return {"task": "任务", "probe": "验证"}.get(kind, kind)


def _identity_label(kind: str, identity: int | str) -> str:
    # 任务和验证使用不同的标签，重启后可以按各自身份清理遗留容器。
    return f"agc.{kind}_id={identity}"


def _validate_kind(kind: str) -> None:
    # 容器类型会进入名称和标签，只允许简单的稳定标识。
    if not KIND_PATTERN.fullmatch(kind):
        raise ValueError(f"容器类型无效：{kind}")


def _validate_identity(identity: int | str) -> str:
    # 身份会进入容器名称和标签，不能包含空格、斜杠或路径片段。
    value = str(identity)
    if not IDENTITY_PATTERN.fullmatch(value):
        raise ValueError(f"容器身份无效：{value}")
    return value


def cleanup_stale_containers(identity: int | str, *, kind: str = "task") -> None:
    # 进程崩溃可能留下同身份的容器，重跑前先删除，避免两个容器同时改同一工作区。
    _validate_kind(kind)
    value = _validate_identity(identity)
    label = _identity_label(kind, value)
    listed = run_command(
        ["docker", "ps", "-aq", "--filter", f"label={label}"],
        timeout=DOCKER_PROBE_TIMEOUT_SECONDS,
    )
    if listed.timed_out or listed.exit_code != 0:
        raise ExecutionError(f"检查遗留{_kind_name(kind)}容器失败：{output_tail(listed)}")
    names = listed.output.split()
    if not names:
        return
    removed = run_command(["docker", "rm", "-f", *names], timeout=DOCKER_STOP_TIMEOUT_SECONDS)
    if removed.timed_out or removed.exit_code != 0:
        raise ExecutionError(f"删除遗留{_kind_name(kind)}容器失败：{output_tail(removed)}")


def inspect_image(image: str) -> str:
    # 镜像必须已经存在，避免任务执行时隐式拉取或重新安装执行器。
    result = run_command(
        ["docker", "image", "inspect", image, "--format", "{{.Id}}"],
        timeout=DOCKER_PROBE_TIMEOUT_SECONDS,
    )
    if result.timed_out or result.exit_code != 0:
        raise ExecutionError(
            f"镜像 {image} 不存在或 Docker 不可用；请先构建 agc-pi 镜像：{output_tail(result)}"
        )
    image_id = result.output.strip()
    if not image_id:
        raise ExecutionError(f"无法读取镜像 {image} 的 ID")
    return image_id


class TaskContainer:
    # 管理一个专属容器：启动常驻进程、执行命令、结束时强制删除。

    def __init__(self, identity: int | str, image: str, *, kind: str = "task") -> None:
        # 容器名带随机后缀，同一身份重跑时不会撞上残留容器。
        _validate_kind(kind)
        self.identity = _validate_identity(identity)
        self.kind = kind
        self.image = image
        self.name = f"agc-{kind}-{self.identity}-{uuid4().hex[:8]}"
        self._may_exist = False

    def _client_env(
        self,
        env: Mapping[str, str] | None,
        env_names: Sequence[str],
    ) -> dict[str, str] | None:
        # Docker 客户端从自己的环境读取 -e NAME 的值，密钥只走这条通道。
        names = list(dict.fromkeys(env_names))
        for name in names:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ExecutionError(f"环境变量名称无效：{name}")
            if env is None or name not in env:
                raise ExecutionError(f"环境变量 {name} 没有提供值")
        if env is None:
            return None
        return {**os.environ, **env}

    def start(
        self,
        workspace: Path,
        *,
        env: Mapping[str, str] | None = None,
        env_names: Sequence[str] = (),
        mounts: Sequence[Mount] = (),
        add_hosts: Sequence[str] = (),
    ) -> None:
        # 确认 Docker 可用后启动常驻容器，并把工作区和额外输入挂载到固定路径。
        probe = run_command(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            timeout=DOCKER_PROBE_TIMEOUT_SECONDS,
        )
        if probe.timed_out or probe.exit_code != 0:
            raise ExecutionError(f"Docker 不可用：{output_tail(probe)}")

        workspace = workspace.resolve()
        if not workspace.is_dir():
            raise ExecutionError(f"工作区不存在或不是目录：{workspace}")
        names = list(dict.fromkeys(env_names))
        client_env = self._client_env(env, names)

        args = [
            "docker",
            "run",
            "-d",
            "--name",
            self.name,
            "--label",
            _identity_label(self.kind, self.identity),
            "--label",
            "agc.managed=true",
            "-v",
            f"{workspace}:/workspace",
            "-w",
            "/workspace",
            "-e",
            f"HOME={CONTAINER_HOME}",
        ]
        for name in names:
            args += ["-e", name]
        for mount in mounts:
            source = mount.source.resolve()
            if not source.exists():
                raise ExecutionError(f"挂载源不存在：{source}")
            target = mount.target
            if (
                not target.startswith("/")
                or ":" in target
                or any(character.isspace() for character in target)
            ):
                raise ExecutionError(f"挂载目标无效：{target}")
            if target == "/workspace":
                raise ExecutionError("额外挂载不能覆盖 /workspace")
            suffix = ":ro" if mount.read_only else ""
            args += ["-v", f"{source}:{target}{suffix}"]
        for value in add_hosts:
            if not value or any(character.isspace() for character in value) or ":" not in value:
                raise ExecutionError(f"附加主机项无效：{value}")
            args += ["--add-host", value]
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
        result = run_command(args, timeout=DOCKER_START_TIMEOUT_SECONDS, env=client_env)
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

    def exec_argv(
        self,
        argv: Sequence[str],
        *,
        timeout: int,
        stdout_path: Path | None = None,
        stderr_path: Path | None = None,
        env: Mapping[str, str] | None = None,
        env_names: Sequence[str] = (),
        sensitive: Sequence[str] = (),
    ) -> CommandResult:
        # 直接执行 argv，不经过 shell；密钥只通过环境变量名称注入。
        if not argv:
            raise ValueError("容器命令不能为空")
        if any("\x00" in argument for argument in argv):
            raise ValueError("容器命令不能包含 NUL 字符")
        names = list(dict.fromkeys(env_names))
        client_env = self._client_env(env, names)
        args = ["docker", "exec", "--workdir", "/workspace"]
        for name in names:
            args += ["-e", name]
        args.append(self.name)
        args.extend(argv)
        return run_command(
            args,
            timeout=timeout,
            env=client_env,
            sensitive=sensitive,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )

    def close(self) -> None:
        # 强制删除容器；清理失败只记日志，不覆盖验证结果。
        if not self._may_exist:
            return
        try:
            result = run_command(
                ["docker", "rm", "-f", self.name], timeout=DOCKER_STOP_TIMEOUT_SECONDS
            )
            if result.exit_code != 0 and "No such container" not in result.output:
                logger.warning("删除容器失败：%s %s", self.name, output_tail(result))
        except ExecutionError as exc:
            logger.warning("删除容器失败：%s %s", self.name, exc)
        finally:
            self._may_exist = False
