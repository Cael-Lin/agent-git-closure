import json
import logging
import platform
import re
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from agent_git_closure.app.settings import Settings
from agent_git_closure.db.issue_store import IssueStore
from agent_git_closure.execution.container import (
    Mount,
    TaskContainer,
    cleanup_stale_containers,
)
from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.pi import (
    GATEWAY_KEY_ENV,
    PI_AGENT_DIR,
    PI_PROMPT_PATH,
    PI_VERSION,
    build_pi_argv,
    build_pi_models,
    build_pi_prompt,
    collect_changes,
    parse_pi_events,
    redact_files,
    redact_text,
    write_pi_models,
)
from agent_git_closure.execution.process import output_tail, run_command
from agent_git_closure.execution.workspace import PreparedWorkspace, prepare_checkout

logger = logging.getLogger(__name__)

DEFAULT_WORKSPACE_ROOT = Path(".agc")
PROBE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DOCKER_PROBE_TIMEOUT_SECONDS = 15
PREFLIGHT_TIMEOUT_SECONDS = 30
CONNECTIVITY_TIMEOUT_SECONDS = 30
PI_HOST_TIMEOUT_BUFFER_SECONDS = 30
PREFLIGHT_COMMAND = (
    "set -e\n"
    "printf 'node='; node --version\n"
    "printf 'pi='; pi --version\n"
    "printf 'rg='; rg --version | head -n 1\n"
    "printf 'fdfind='; fdfind --version\n"
    "printf 'timeout='; timeout --version | head -n 1\n"
)
CONNECTIVITY_SCRIPT = """
const base = process.argv[1];
const key = process.env.MAGPIE_GATEWAY_KEY;
const headers = key ? { Authorization: `Bearer ${key}` } : {};
fetch(base + "/models", { headers })
  .then(async (response) => {
    console.log("HTTP_STATUS=" + response.status);
    const text = await response.text();
    console.log(text.slice(0, 500));
    process.exit(response.ok ? 0 : 1);
  })
  .catch((error) => {
    console.error("FETCH_ERROR=" + error.message);
    process.exit(2);
  });
"""


def _generate_probe_id() -> str:
    # 时间前缀便于排序，随机后缀避免同一秒内冲突。
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]


def _validate_probe_id(probe_id: str) -> str:
    # probe id 会进入目录、容器名和标签，只允许简单标识符。
    value = probe_id.strip()
    if not PROBE_ID_PATTERN.fullmatch(value):
        raise ExecutionError("probe id 只能包含字母、数字、下划线、点和短横线，且不能以符号开头")
    return value


def _inspect_image(image: str) -> str:
    # 镜像必须已存在，避免每次验证隐式拉取或重新安装 pi。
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


def _run_preflight(container: TaskContainer, log_path: Path) -> dict[str, str]:
    # 在容器内确认 Node、pi、ripgrep、fd 和 timeout 都存在且版本可用。
    result = container.exec(PREFLIGHT_COMMAND, PREFLIGHT_TIMEOUT_SECONDS, log_path)
    if result.timed_out or result.exit_code != 0:
        raise ExecutionError(f"容器预检失败：{output_tail(result)}")
    versions: dict[str, str] = {}
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" not in line:
            continue
        name, value = line.split("=", 1)
        if name in {"node", "pi", "rg", "fdfind", "timeout"}:
            versions[name] = value.strip()
    missing = sorted({"node", "pi", "rg", "fdfind", "timeout"} - versions.keys())
    if missing:
        raise ExecutionError(f"容器预检缺少工具：{', '.join(missing)}")
    if versions["pi"] != PI_VERSION:
        raise ExecutionError(f"容器内 pi 版本是 {versions['pi']}，需要 {PI_VERSION}")
    return versions


def _check_connectivity(container: TaskContainer, base_url: str, log_path: Path) -> dict[str, Any]:
    # 只请求模型列表确认网关可达和鉴权状态，不发送模型请求。
    command = f"node -e {shlex.quote(CONNECTIVITY_SCRIPT)} {shlex.quote(base_url)}"
    result = container.exec(command, CONNECTIVITY_TIMEOUT_SECONDS, log_path)
    text = log_path.read_text(encoding="utf-8", errors="replace")
    status = None
    for line in text.splitlines():
        match = re.fullmatch(r"HTTP_STATUS=(\d{3})", line.strip())
        if match:
            status = int(match.group(1))
            break
    if status in (401, 403):
        raise ExecutionError(f"网关返回 {status}，请在 .env 配置 AGC_PI_API_KEY 后重试")
    if status == 404:
        raise ExecutionError("网关返回 404，请检查 AGC_PI_BASE_URL 是否包含正确的 /v1 路径")
    if result.timed_out:
        raise ExecutionError(f"网关连通性检查超时：{output_tail(result)}")
    if result.exit_code != 0 or status != 200:
        raise ExecutionError(f"网关连通性检查失败：{output_tail(result)}")
    return {"status": status, "ok": True, "log_path": str(log_path)}


def _empty_changes(workspace: PreparedWorkspace) -> dict[str, Any]:
    # 预检模式没有运行 pi，仍给出完整的空 diff 结构。
    return {
        "changed": False,
        "patch": "",
        "files": [],
        "untracked": [],
        "head_sha": workspace.base_sha,
        "commits": 0,
        "status": "",
    }


def _write_report(path: Path, report: dict[str, Any]) -> None:
    # 先写临时文件再替换，避免进程中断留下半个 JSON。
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)


def _redact_structure(value: Any, secrets: list[str]) -> Any:
    # 递归清洗报告中的字符串，避免错误信息把密钥带进标准输出。
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, list):
        return [_redact_structure(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: _redact_structure(item, secrets) for key, item in value.items()}
    return value


def run_pi_probe(
    settings: Settings,
    repository: str,
    issue_number: int,
    *,
    image: str | None = None,
    timeout_seconds: int | None = None,
    workspace_root: Path = DEFAULT_WORKSPACE_ROOT,
    probe_id: str | None = None,
    check_only: bool = False,
) -> dict[str, Any]:
    # 读取 issue 后在专属容器中运行一次 pi，保存事件、diff 和报告。
    repository = repository.strip()
    try:
        repository = Settings.validate_repositories([repository])[0]
    except ValueError as exc:
        raise ExecutionError(str(exc)) from None
    if issue_number <= 0:
        raise ExecutionError("issue 编号必须大于 0")
    image = (image or settings.pi_image).strip()
    if not image or len(image) > 300:
        raise ExecutionError("镜像名称不能为空，且不能超过 300 个字符")
    timeout = timeout_seconds if timeout_seconds is not None else settings.pi_timeout_seconds
    if timeout <= 0:
        raise ExecutionError("pi 超时时间必须大于 0 秒")
    if not settings.pi_base_url:
        raise ExecutionError("请配置 AGC_PI_BASE_URL，指向容器内可达的模型网关")
    probe_id = _validate_probe_id(probe_id or _generate_probe_id())

    store = IssueStore(settings)
    # issue 读取失败时不创建 probe 目录，避免留下没有输入的半成品。
    stored = store.get_issue(repository, issue_number)
    repository = stored.repository

    workspace_root = workspace_root.resolve()
    probes_root = (workspace_root / "probes").resolve()
    probe_dir = probes_root / probe_id
    if not probe_dir.is_relative_to(probes_root):
        raise ExecutionError("probe 目录越界")
    artifacts_dir = probe_dir / "artifacts"
    prompt_path = probe_dir / "prompt.md"
    agent_dir = probe_dir / "pi-agent"
    report_path = probe_dir / "report.json"
    events_path = artifacts_dir / "pi-events.jsonl"
    stderr_path = artifacts_dir / "pi-stderr.log"
    preflight_path = artifacts_dir / "preflight.log"
    connectivity_path = artifacts_dir / "connectivity.log"
    patch_path = artifacts_dir / "changes.patch"

    api_key = settings.pi_api_key.get_secret_value().strip() if settings.pi_api_key else ""
    secrets = settings.secret_values()
    env = {GATEWAY_KEY_ENV: api_key} if api_key else None
    env_names = [GATEWAY_KEY_ENV] if api_key else []
    add_hosts = []
    if (
        urlsplit(settings.pi_base_url).hostname == "host.docker.internal"
        and platform.system() == "Linux"
    ):
        add_hosts.append("host.docker.internal:host-gateway")

    started_at = datetime.now(UTC)
    status = "failed"
    error: str | None = None
    prepared: PreparedWorkspace | None = None
    container: TaskContainer | None = None
    summary = None
    changes: dict[str, Any] | None = None
    preflight: dict[str, str] = {}
    connectivity: dict[str, Any] | None = None
    pi_result = None
    image_id: str | None = None
    models_path: Path | None = None
    probe_created = False
    run_ok = False

    logger.info(
        "pi 验证开始：probe=%s 仓库=%s issue=%s 镜像=%s",
        probe_id,
        repository,
        issue_number,
        image,
    )
    try:
        probes_root.mkdir(parents=True, exist_ok=True)
        try:
            probe_dir.mkdir(mode=0o700)
        except FileExistsError:
            raise ExecutionError(f"probe 目录已存在，拒绝覆盖：{probe_dir}") from None
        probe_created = True
        probe_dir.chmod(0o700)
        artifacts_dir.mkdir(mode=0o700)

        prompt_path.write_text(build_pi_prompt(stored.issue), encoding="utf-8")
        prompt_path.chmod(0o600)
        models_path = write_pi_models(agent_dir, build_pi_models(settings))

        image_id = _inspect_image(image)
        prepared = prepare_checkout(
            settings,
            repository,
            checkout_dir=probe_dir / "repo",
            allowed_root=probes_root,
            branch=f"agc/probe-{probe_id}",
        )
        cleanup_stale_containers(probe_id, kind="probe")
        container = TaskContainer(probe_id, image, kind="probe")
        container.start(
            prepared.path,
            env=env,
            env_names=env_names,
            mounts=[
                Mount(prompt_path, PI_PROMPT_PATH, read_only=True),
                Mount(agent_dir, PI_AGENT_DIR, read_only=False),
            ],
            add_hosts=add_hosts,
        )
        preflight = _run_preflight(container, preflight_path)
        connectivity = _check_connectivity(container, settings.pi_base_url, connectivity_path)

        if check_only:
            status = "checked"
        else:
            pi_argv = [
                "timeout",
                "-s",
                "TERM",
                "-k",
                "10",
                str(timeout),
                *build_pi_argv(settings),
            ]
            pi_result = container.exec_argv(
                pi_argv,
                timeout=timeout + PI_HOST_TIMEOUT_BUFFER_SECONDS,
                stdout_path=events_path,
                stderr_path=stderr_path,
                env=env,
                env_names=env_names,
                sensitive=secrets,
            )
            summary = parse_pi_events(events_path)
            if pi_result.timed_out:
                status = "timed_out"
                error = f"pi 运行超时（{timeout} 秒）"
            elif pi_result.exit_code in (124, 137):
                # 容器内的 timeout 在到期时返回 124，强制 KILL 时返回 137。
                status = "timed_out"
                error = f"pi 运行超时（{timeout} 秒），退出码 {pi_result.exit_code}"
            elif pi_result.exit_code != 0:
                status = "failed"
                error = f"pi 退出码 {pi_result.exit_code}"
            elif summary.parse_errors:
                status = "failed"
                error = "pi 事件解析失败：行号 " + ", ".join(
                    str(number) for number in summary.parse_errors
                )
            elif not summary.settled:
                status = "failed"
                error = "pi 没有发出 agent_settled，不能把退出码 0 当成完成"
            elif summary.aborted is None:
                status = "failed"
                error = "pi 的 agent_settled 缺少 aborted 状态"
            elif summary.aborted:
                status = "failed"
                error = "pi 运行被中止"
            elif summary.stop_reason != "stop":
                status = "failed"
                error = f"pi 结束原因为 {summary.stop_reason or '未知'}"
            else:
                run_ok = True
            if summary.error and status == "failed" and not error:
                error = f"pi 错误：{summary.error}"
            elif summary.error and status == "failed" and error:
                error = f"{error}；pi 错误：{summary.error}"
    except KeyboardInterrupt:
        status = "cancelled"
        error = "验证已取消"
        raise
    except ExecutionError as exc:
        status = "failed"
        error = str(exc)
        logger.warning("pi 验证失败：probe=%s 原因=%s", probe_id, exc)
    except Exception as exc:
        status = "failed"
        error = f"执行异常：{exc}"
        logger.exception("pi 验证发生未预期异常：probe=%s", probe_id)
        raise ExecutionError(error) from exc
    finally:
        if container is not None:
            container.close()
        if check_only and prepared is not None:
            changes = _empty_changes(prepared)
        elif prepared is not None:
            try:
                # 容器删除后再对比工作区，避免运行中的 pi 继续写入。
                changes = collect_changes(prepared.path, prepared.base_sha)
            except ExecutionError as exc:
                logger.warning("收集工作区改动失败：probe=%s 原因=%s", probe_id, exc)
                if run_ok:
                    status = "failed"
                    error = f"收集工作区改动失败：{exc}"
        if run_ok and changes is not None:
            if changes["changed"]:
                status = "succeeded"
                error = None
            else:
                status = "no_changes"
                error = "pi 正常结束但没有产生代码改动"
        if summary is None and events_path.is_file():
            summary = parse_pi_events(events_path)
        if changes is None and prepared is not None and not run_ok:
            changes = _empty_changes(prepared)
        if changes is not None and probe_created and artifacts_dir.is_dir():
            patch_path.write_text(changes["patch"], encoding="utf-8")
            patch_path.chmod(0o600)

        finished_at = datetime.now(UTC)
        report = {
            "probe_id": probe_id,
            "status": status,
            "error": redact_text(error, secrets) if error else None,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "repository": repository,
            "issue_number": issue_number,
            "issue_title": stored.issue.title,
            "issue_url": stored.issue.html_url,
            "issue_body_length": len(stored.issue.body or ""),
            "image": image,
            "image_id": image_id,
            "container": {
                "name": container.name if container is not None else None,
                "env_names": env_names,
                "mounts": [
                    {"target": PI_PROMPT_PATH, "read_only": True},
                    {"target": PI_AGENT_DIR, "read_only": False},
                ],
            },
            "pi": {
                "version": preflight.get("pi"),
                "provider": settings.pi_provider,
                "model": settings.pi_model,
                "base_url": settings.pi_base_url,
                "argv": build_pi_argv(settings) if not check_only else [],
                "exit_code": pi_result.exit_code if pi_result is not None else None,
                "timed_out": pi_result.timed_out if pi_result is not None else False,
                "summary": summary.to_dict() if summary is not None else None,
            },
            "preflight": preflight,
            "connectivity": connectivity,
            "workspace": {
                "path": str(prepared.path) if prepared is not None else None,
                "branch": f"agc/probe-{probe_id}",
                "base_branch": prepared.base_branch if prepared is not None else None,
                "base_sha": prepared.base_sha if prepared is not None else None,
                "head_sha": changes.get("head_sha") if changes else None,
                "commits": changes.get("commits") if changes else None,
            },
            "diff": {
                "changed": changes.get("changed", False) if changes else False,
                "files": changes.get("files", []) if changes else [],
                "untracked": changes.get("untracked", []) if changes else [],
                "patch_path": str(patch_path),
                "patch_bytes": patch_path.stat().st_size if patch_path.is_file() else 0,
            },
            "artifacts": {
                "probe_dir": str(probe_dir),
                "prompt": str(prompt_path),
                "models": str(models_path) if models_path is not None else None,
                "preflight": str(preflight_path),
                "connectivity": str(connectivity_path),
                "events": str(events_path),
                "stderr": str(stderr_path),
                "patch": str(patch_path),
                "report": str(report_path),
            },
            "secret_scan": [],
        }
        raw_report = json.dumps(report, ensure_ascii=False)
        report_had_secret = any(secret in raw_report for secret in secrets if secret)
        report = _redact_structure(report, secrets)
        if report_had_secret:
            report["status"] = "failed"
            reason = "报告中包含已配置密钥，已脱敏；请检查并轮换"
            report["error"] = redact_text(
                f"{reason}；原因：{report['error']}" if report["error"] else reason, secrets
            )

        hits: list[str] = []
        if probe_created:
            _write_report(report_path, report)
            artifact_paths = [
                path
                for path in (
                    prompt_path,
                    models_path,
                    preflight_path,
                    connectivity_path,
                    events_path,
                    stderr_path,
                    patch_path,
                    report_path,
                )
                if path is not None
            ]
            hits = redact_files(artifact_paths, secrets)
            # patch 可能被脱敏改写，报告里的字节数应以最终文件为准。
            if patch_path.is_file():
                report["diff"]["patch_bytes"] = patch_path.stat().st_size
        if report_had_secret:
            hits.append(str(report_path))
        if hits:
            report["secret_scan"] = sorted(set(hits))
            report["status"] = "failed"
            reason = "产物中发现已配置密钥，已原地脱敏；请检查并轮换"
            report["error"] = redact_text(
                f"{reason}；原因：{report['error']}" if report["error"] else reason, secrets
            )
            if probe_created:
                _write_report(report_path, report)
        if report["status"] != status:
            logger.warning("pi 验证产物命中密钥：probe=%s", probe_id)
        else:
            logger.info("pi 验证结束：probe=%s 状态=%s", probe_id, report["status"])
        return report
