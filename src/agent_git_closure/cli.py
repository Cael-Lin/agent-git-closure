import argparse
import json
from importlib.metadata import version

from pydantic import ValidationError

from agent_git_closure.config import Settings


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="agent-git-closure",
        description="Agno 项目骨架：检查配置或手动运行问题规划示例。",
    )
    parser.add_argument("--version", action="version", version=version("agent-git-closure"))
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("doctor", help="检查本地配置和 Agno 导入，不发送模型请求")
    demo = subparsers.add_parser("demo", help="发送模型请求，生成问题处理建议")
    demo.add_argument("prompt", help="问题描述；该命令不会操作 GitHub 或本地仓库")
    args = parser.parse_args()

    try:
        settings = Settings()
    except ValidationError as exc:
        messages = "; ".join(
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        parser.error(messages)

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
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if not settings.has_api_key:
        parser.error("请在环境变量或 .env 中配置 OPENAI_API_KEY。")

    from agent_git_closure.agents import build_demo_agent

    build_demo_agent(settings).print_response(args.prompt, stream=False)
