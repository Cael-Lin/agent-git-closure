import argparse
import json
import logging
from importlib.metadata import version

import psycopg
from pydantic import ValidationError
from pydantic_settings import SettingsError

from agent_git_closure.app.logging import runtime_logging
from agent_git_closure.app.settings import Settings
from agent_git_closure.db.connection import DatabaseError

logger = logging.getLogger(__name__)


def main() -> None:
    # 解析 CLI 并展示中文结果，避免把连接凭据写入错误输出。
    parser = argparse.ArgumentParser(
        prog="agent-git-closure",
        description=(
            "GitHub issue 接入、基线任务执行、pi 执行器验证、数据库管理与 Agno 问题规划示例。"
        ),
    )
    parser.add_argument("--version", action="version", version=version("agent-git-closure"))
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("doctor", help="检查本地配置和 Agno 导入，不发送模型请求")
    demo = subparsers.add_parser("demo", help="发送模型请求，生成问题处理建议")
    demo.add_argument("prompt", help="问题描述；该命令不会操作 GitHub 或本地仓库")
    issues = subparsers.add_parser("issues", help="同步、查看 GitHub issue 或接收 webhook")
    issue_commands = issues.add_subparsers(dest="issue_command", required=True)
    serve = issue_commands.add_parser("serve", help="接收签名 webhook，启动并后台补拉 issue")
    serve.add_argument("--repo", action="append", help="owner/repo，可重复；覆盖环境配置")
    serve.add_argument("--port", type=int, default=8000)
    forward = issue_commands.add_parser("forward", help="转发单仓库 webhook 并按天保存扩展日志")
    forward.add_argument("--repo", help="owner/repo；未指定时配置中必须只有一个仓库")
    forward.add_argument("--port", type=int, default=8000)
    sync = issue_commands.add_parser("sync", help="首次全量或按独立进度增量同步 issue")
    sync.add_argument("--repo", action="append", help="owner/repo，可重复；覆盖环境配置")
    sync.add_argument("--full", action="store_true", help="忽略时间下限，复核全部当前快照")
    listing = issue_commands.add_parser("list", help="查看 PostgreSQL 中保存的 issue 快照")
    listing.add_argument("--limit", type=int, default=20)
    tasks = subparsers.add_parser("tasks", help="创建、执行和查看基线任务")
    task_commands = tasks.add_subparsers(dest="task_command", required=True)
    task_create = task_commands.add_parser("create", help="为已同步 issue 创建基线任务")
    task_create.add_argument("--repo", required=True, help="owner/repo，必须已经同步")
    task_create.add_argument("--issue", type=int, required=True, help="issue 编号")
    task_create.add_argument("--image", required=True, help="任务容器镜像，例如 node:22-bookworm")
    task_create.add_argument(
        "--check", action="append", required=True, help="检查命令，可重复；按给出顺序执行"
    )
    task_create.add_argument("--timeout-seconds", type=int, help="单条检查超时；默认读取配置")
    task_run = task_commands.add_parser("run", help="领取任务并在专属容器中执行基线检查")
    task_run.add_argument("--id", type=int, required=True, dest="task_id", help="任务编号")
    task_list = task_commands.add_parser("list", help="查看最近的任务记录")
    task_list.add_argument("--limit", type=int, default=20)
    task_show = task_commands.add_parser("show", help="查看单个任务记录")
    task_show.add_argument("--id", type=int, required=True, dest="task_id", help="任务编号")
    pi = subparsers.add_parser("pi", help="验证 pi 执行器在专属容器中的运行")
    pi_commands = pi.add_subparsers(dest="pi_command", required=True)
    pi_probe = pi_commands.add_parser(
        "probe", help="读取已同步 issue，在容器内运行一次 pi 并保存证据"
    )
    pi_probe.add_argument("--repo", required=True, help="owner/repo，必须已经同步")
    pi_probe.add_argument("--issue", type=int, required=True, help="issue 编号")
    pi_probe.add_argument("--image", help="验证镜像；默认读取 AGC_PI_IMAGE")
    pi_probe.add_argument("--timeout-seconds", type=int, help="pi 墙钟超时；默认读取配置")
    pi_probe.add_argument("--probe-id", help="验证目录名；不指定时自动生成")
    pi_probe.add_argument(
        "--check-only", action="store_true", help="只检查镜像、容器、工具和网关，不调用模型"
    )
    database = subparsers.add_parser("db", help="显式迁移 PostgreSQL 表结构")
    database_commands = database.add_subparsers(dest="database_command", required=True)
    database_commands.add_parser("migrate", help="应用版本迁移，不删除或重建业务表")
    args = parser.parse_args()

    try:
        settings = Settings()
    except ValidationError as exc:
        # 配置错误只展示字段和原因，不回显可能包含令牌或密码的输入值。
        messages = "; ".join(
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        parser.error(messages)
    except SettingsError:
        parser.error("配置解析失败；AGC_GITHUB_REPOSITORIES 必须使用 JSON 数组")

    try:
        with runtime_logging(settings):
            command = " ".join(
                str(value)
                for value in (
                    args.command,
                    getattr(args, "issue_command", None),
                    getattr(args, "task_command", None),
                    getattr(args, "pi_command", None),
                    getattr(args, "database_command", None),
                )
                if value
            )
            logger.info("命令开始：%s", command)
            try:
                run_command(parser, args, settings)
            except BaseException as exc:
                # 不记录完整参数或异常正文，避免 prompt、token 和数据库信息进入日志。
                code = exc.code if isinstance(exc, SystemExit) else type(exc).__name__
                level = (
                    logging.INFO
                    if code == 130 or isinstance(exc, KeyboardInterrupt)
                    else logging.ERROR
                )
                logger.log(level, "命令结束：%s 退出状态=%s", command, code)
                raise
            else:
                logger.info("命令完成：%s", command)
    except OSError:
        parser.exit(1, "运行失败；请检查日志目录是否可写，以及所需程序是否可用。\n")


def run_command(
    parser: argparse.ArgumentParser, args: argparse.Namespace, settings: Settings
) -> None:
    # 在统一日志上下文中执行命令，机器可读结果继续输出到标准输出。
    if args.command == "doctor":
        from agno.agent import Agent
        from agno.workflow import Workflow

        print(
            json.dumps(
                {
                    "project_version": version("agent-git-closure"),
                    "agno_version": version("agno"),
                    "agno_components": [Agent.__name__, Workflow.__name__],
                    "model": settings.model,
                    "model_timeout_seconds": settings.model_timeout_seconds,
                    "openai_api_key_configured": settings.has_api_key,
                    "database_backend": "PostgreSQL",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.command in {"issues", "db", "tasks", "pi"}:
        from agent_git_closure.execution.errors import ExecutionError
        from agent_git_closure.integrations.github.client import GitHubError

        try:
            if args.command == "db":
                run_database(args, settings)
            elif args.command == "tasks":
                run_tasks(parser, args, settings)
            elif args.command == "pi":
                run_pi(parser, args, settings)
            else:
                run_issues(parser, args, settings)
        except KeyboardInterrupt:
            logger.info("已停止当前操作")
            raise SystemExit(130) from None
        except psycopg.Error as exc:
            # 驱动原始错误可能包含连接参数或问题正文，只展示错误类型和 SQLSTATE。
            logger.error(
                "数据库操作失败：类型=%s SQLSTATE=%s", type(exc).__name__, exc.sqlstate or "无"
            )
            parser.exit(
                1,
                f"数据库操作失败（{type(exc).__name__}，SQLSTATE={exc.sqlstate or '无'}）；"
                "请检查 PostgreSQL 服务、连接配置与权限，并确认已执行 db migrate。\n",
            )
        except (DatabaseError, GitHubError, ExecutionError, OSError) as exc:
            logger.error(
                "操作失败：%s", exc if not isinstance(exc, OSError) else type(exc).__name__
            )
            parser.exit(1, f"操作失败：{exc}\n")
        except ValidationError:
            logger.error("平台响应或数据字段格式无效")
            parser.exit(1, "平台响应或数据字段格式无效。\n")
        return

    # 接入和数据库命令已在前面返回，只有 demo 才要求模型密钥并发起模型请求。
    if not settings.has_api_key:
        parser.error("请在环境变量或 .env 中配置 OPENAI_API_KEY。")

    from agent_git_closure.agents.demo import build_demo_agent

    build_demo_agent(settings).print_response(args.prompt, stream=False)


def run_database(args: argparse.Namespace, settings: Settings) -> None:
    # 显式升级数据库，不在日常接入时隐式迁移。
    from agent_git_closure.db.migrate import migrate_database

    changed = migrate_database(settings)
    logger.info("数据库迁移完成：应用版本=%s", changed)
    print(json.dumps({"applied_versions": changed}, ensure_ascii=False))


def run_tasks(
    parser: argparse.ArgumentParser, args: argparse.Namespace, settings: Settings
) -> None:
    # 校验任务参数，再创建、执行或查询任务；检查失败用退出码 1 表示。
    from agent_git_closure.db.task_store import TaskStore
    from agent_git_closure.services.task_run import create_task, run_task

    if args.task_command == "create":
        if args.timeout_seconds is not None and args.timeout_seconds <= 0:
            parser.error("--timeout-seconds 必须大于 0")
    elif args.task_command == "list":
        if args.limit <= 0:
            parser.error("--limit 必须大于 0")
    elif args.task_id <= 0:
        parser.error("--id 必须大于 0")

    store = TaskStore(settings)
    store.check_ready()

    if args.task_command == "create":
        timeout = (
            args.timeout_seconds
            if args.timeout_seconds is not None
            else settings.task_check_timeout_seconds
        )
        task, created = create_task(
            settings, args.repo, args.issue, args.image, args.check, timeout
        )
        print(
            json.dumps(
                {"task": task.to_dict(), "created": created},
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.task_command == "run":
        result = run_task(settings, args.task_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result["task"]["status"] != "succeeded":
            raise SystemExit(1)
        return
    if args.task_command == "list":
        print(
            json.dumps(
                [task.to_dict() for task in store.list(args.limit)],
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    print(json.dumps(store.get(args.task_id).to_dict(), ensure_ascii=False, indent=2))


def run_pi(parser: argparse.ArgumentParser, args: argparse.Namespace, settings: Settings) -> None:
    # 校验验证参数，读取 issue 后运行一次 pi；只有预检通过或修改成功才返回 0。
    from agent_git_closure.db.issue_store import IssueStore
    from agent_git_closure.services.pi_probe import run_pi_probe

    if args.issue <= 0:
        parser.error("--issue 必须大于 0")
    if args.timeout_seconds is not None and args.timeout_seconds <= 0:
        parser.error("--timeout-seconds 必须大于 0")
    if not settings.pi_base_url:
        parser.error("请配置 AGC_PI_BASE_URL，指向容器内可达的模型网关")

    IssueStore(settings).check_ready()
    report = run_pi_probe(
        settings,
        args.repo,
        args.issue,
        image=args.image,
        timeout_seconds=args.timeout_seconds,
        probe_id=args.probe_id,
        check_only=args.check_only,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["status"] not in ("checked", "succeeded"):
        raise SystemExit(1)


def run_issues(
    parser: argparse.ArgumentParser, args: argparse.Namespace, settings: Settings
) -> None:
    # 验证参数和数据库，再查询快照、执行补拉或运行本地接收器。
    from agent_git_closure.db.issue_store import IssueStore
    from agent_git_closure.integrations.github.client import GitHubClient, GitHubError
    from agent_git_closure.integrations.github.webhooks import create_webhook_server
    from agent_git_closure.services.issue_sync import SyncWorker, sync_repository

    if args.issue_command == "forward":
        from agent_git_closure.integrations.github.forwarding import forward_webhooks

        try:
            names = Settings.validate_repositories(
                [args.repo] if args.repo is not None else settings.github_repositories
            )
        except ValueError as exc:
            parser.error(str(exc))
        if len(names) != 1:
            parser.error("每个转发进程需要一个仓库；请使用 --repo owner/repo 指定")
        if not 1 <= args.port <= 65535:
            parser.error("--port 必须介于 1 与 65535 之间")
        if not settings.github_webhook_secret or not (
            settings.github_webhook_secret.get_secret_value().strip()
        ):
            parser.error("转发 webhook 必须配置 AGC_GITHUB_WEBHOOK_SECRET")
        code = forward_webhooks(settings, names[0], args.port)
        if code:
            raise SystemExit(code)
        return
    if args.issue_command == "list":
        if args.limit < 1:
            parser.error("--limit 必须大于 0")
    else:
        try:
            repositories = Settings.validate_repositories(
                args.repo if args.repo is not None else settings.github_repositories
            )
        except ValueError as exc:
            parser.error(str(exc))
        if not repositories:
            parser.error("请使用 --repo owner/repo 或 AGC_GITHUB_REPOSITORIES 指定仓库")
        if args.issue_command == "serve":
            if not 1 <= args.port <= 65535:
                parser.error("--port 必须介于 1 与 65535 之间")
            if not settings.github_webhook_secret or not (
                settings.github_webhook_secret.get_secret_value().strip()
            ):
                parser.error("接收 webhook 必须配置 AGC_GITHUB_WEBHOOK_SECRET")
    # 数据库版本检查先于仓库 API 请求和端口监听，避免在不可落库时开始接收。
    store = IssueStore(settings)
    store.check_ready()
    if args.issue_command == "list":
        print(json.dumps(store.list_issues(args.limit), ensure_ascii=False, indent=2))
        return
    token = settings.github_token.get_secret_value().strip() if settings.github_token else None
    client = GitHubClient(token=token, timeout=settings.github_timeout_seconds)
    if args.issue_command == "sync":
        successful = True
        for name in repositories:
            try:
                repository = client.repository(name)
                store.request_sync(repository)
                result = sync_repository(client, store, repository, full=args.full)
                successful = successful and result["status"] == "completed"
            except (GitHubError, DatabaseError, psycopg.Error, ValidationError, OSError) as exc:
                # 一个仓库失败不阻止其余仓库，驱动和校验错误不回显原始输入。
                reason = (
                    str(exc)
                    if isinstance(exc, (GitHubError, DatabaseError))
                    else type(exc).__name__
                )
                result = {"repository": name, "status": "failed", "error": reason}
                logger.error("手动同步失败：仓库=%s 原因=%s", name, reason)
                successful = False
            print(json.dumps(result, ensure_ascii=False), flush=True)
        if not successful:
            raise SystemExit(1)
        return
    # 启动时把配置名称解析为稳定 ID，后续按 ID 判断回调是否来自已登记仓库。
    registered = [client.repository(name) for name in repositories]
    worker = SyncWorker(client, store, registered)
    server = create_webhook_server(
        store,
        registered,
        settings.github_webhook_secret.get_secret_value(),
        args.port,
        notify_sync=worker.notify,
    )
    with server:
        worker.start()
        try:
            logger.info(
                "正在接收 http://127.0.0.1:%s/webhooks/github 的 issue 事件，"
                "后台正在补拉存量或增量快照；仓库=%s",
                args.port,
                repositories,
            )
            server.serve_forever()
        finally:
            worker.close()
