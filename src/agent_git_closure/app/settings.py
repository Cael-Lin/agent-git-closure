import re
from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # 从环境变量和 .env 读取模型、GitHub 接入及数据库配置。

    model_config = SettingsConfigDict(
        env_prefix="AGC_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    model: str = Field(default="gpt-4.1-mini", min_length=1)
    model_timeout_seconds: float = Field(default=60, gt=0)
    openai_api_key: SecretStr | None = Field(default=None, validation_alias="OPENAI_API_KEY")

    log_directory: Path = Path("logs")
    github_repositories: list[str] = Field(default_factory=list)
    github_token: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("GITHUB_TOKEN", "GH_TOKEN")
    )
    github_webhook_secret: SecretStr | None = None
    github_timeout_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    issue_sync_overlap_seconds: int = Field(default=120, ge=1)
    task_check_timeout_seconds: int = Field(default=900, ge=1)
    database_host: str = Field(default="127.0.0.1", min_length=1)
    database_port: int = Field(default=5432, ge=1, le=65535)
    database_name: str = Field(default="agent_git_closure", min_length=1)
    database_user: str | None = None
    database_password: SecretStr | None = None
    # schema 会进入连接 options，只允许长度受限的简单标识符，防止混入其他选项。
    database_schema: str = Field(default="public", pattern=r"^[a-z_][a-z0-9_]{0,62}$")
    database_connect_timeout_seconds: int = Field(default=5, ge=1)
    database_statement_timeout_ms: int = Field(default=5000, ge=1)
    database_lock_timeout_ms: int = Field(default=3000, ge=1)

    @field_validator("github_repositories")
    @classmethod
    def validate_repositories(cls, values: list[str]) -> list[str]:
        # 校验仓库路径并按忽略大小写的名称去重。
        repositories = []
        for value in values:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", value):
                raise ValueError("GitHub 仓库必须使用 owner/repo 格式")
            if value.split("/")[1] in {".", ".."}:
                raise ValueError("GitHub 仓库名称无效")
            if value.lower() not in {repo.lower() for repo in repositories}:
                repositories.append(value)
        return repositories

    @property
    def has_api_key(self) -> bool:
        # 检查模型密钥是否非空，供配置检查展示和 demo 启动判断。
        return bool(self.openai_api_key and self.openai_api_key.get_secret_value().strip())
