from agno.agent import Agent
from agno.models.openai import OpenAIChat

from agent_git_closure.app.settings import Settings


def build_demo_agent(settings: Settings) -> Agent:
    # 构建无工具的问题规划示例，缺少模型密钥时直接报错。
    if not settings.has_api_key:
        raise ValueError("请在环境变量或 .env 中配置 OPENAI_API_KEY。")

    return Agent(
        name="issue-planning-demo",
        model=OpenAIChat(
            id=settings.model,
            api_key=settings.openai_api_key.get_secret_value(),
            timeout=settings.model_timeout_seconds,
            max_retries=0,
        ),
        instructions=[
            "使用中文回答，保留代码标识符原文。",
            "根据用户描述整理问题、待确认信息、验收条件和建议步骤。",
            "你没有仓库或命令执行工具，不得声称已经读取代码、修复问题或运行测试。",
        ],
        markdown=True,
    )
