import re
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _validate_gateway_url(value: str, *, field_name: str, allow_loopback: bool) -> str:
    # 只接受不带凭据、查询参数和片段的 http/https 网关地址。
    value = value.strip().rstrip("/")
    if not value:
        return ""
    if any(character.isspace() for character in value):
        raise ValueError(f"{field_name} 不能包含空白字符")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{field_name} 必须是 http/https 地址")
    if parsed.username or parsed.password:
        raise ValueError(f"{field_name} 不能包含用户名或密码")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{field_name} 不能包含查询参数或片段")
    host = (parsed.hostname or "").lower()
    loopback = host in {"localhost", "127.0.0.1", "0.0.0.0", "::1", "::"} or host.startswith("127.")
    if loopback and not allow_loopback:
        raise ValueError(f"{field_name} 不能使用容器自身的回环地址")
    try:
        parsed.port
    except ValueError:
        raise ValueError(f"{field_name} 端口无效") from None
    return value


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
    pi_base_url: str = ""
    pi_provider: str = Field(default="magpie", min_length=1)
    pi_model: str = Field(default="opencode-go/deepseek-v4.1-flash", min_length=1)
    pi_image: str = Field(default="agc-pi:1.7.0", min_length=1, max_length=300)
    pi_timeout_seconds: int = Field(default=1800, ge=1)
    pi_thinking: str = Field(default="high", pattern=r"^(off|minimal|low|medium|high|xhigh|max)$")
    pi_api_key: SecretStr | None = None
    triage_provider: str = Field(default="magpie", min_length=1)
    triage_model: str | None = Field(default=None, min_length=1)
    # 判断 Agent 在宿主机调用网关；容器内地址不一定能从宿主机解析，可单独覆盖。
    triage_base_url: str = ""
    triage_timeout_seconds: int = Field(default=120, ge=1, le=3600)
    triage_max_attempts: int = Field(default=2, ge=1, le=5)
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

    @field_validator("triage_model", mode="before")
    @classmethod
    def empty_triage_model_is_unset(cls, value: object) -> object:
        # 空值表示沿用执行器模型，避免 .env 中留空导致启动失败。
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("pi_base_url")
    @classmethod
    def validate_pi_base_url(cls, value: str) -> str:
        # 只接受容器内可达的 http/https 地址，拒绝凭据、查询参数和容器自身回环。
        return _validate_gateway_url(value, field_name="AGC_PI_BASE_URL", allow_loopback=False)

    @field_validator("triage_base_url")
    @classmethod
    def validate_triage_base_url(cls, value: str) -> str:
        # 判断 Agent 在宿主机执行，允许使用本机回环地址访问网关。
        return _validate_gateway_url(value, field_name="AGC_TRIAGE_BASE_URL", allow_loopback=True)

    @field_validator("pi_api_key")
    @classmethod
    def validate_pi_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        # 空值表示网关不要求鉴权；非空值至少 8 个字符，避免脱敏时误伤普通文本。
        if value is None:
            return None
        text = value.get_secret_value().strip()
        if not text:
            return None
        if len(text) < 8:
            raise ValueError("AGC_PI_API_KEY 至少需要 8 个字符")
        return value

    @property
    def has_pi_api_key(self) -> bool:
        # 检查网关密钥是否非空，供连通性检查和模型配置使用。
        return bool(self.pi_api_key and self.pi_api_key.get_secret_value().strip())

    @property
    def effective_triage_model(self) -> str:
        # 判断模型默认与执行器模型相同，避免为同一网关重复配置。
        return self.triage_model or self.pi_model

    @property
    def effective_triage_base_url(self) -> str:
        # 未单独配置判断网关时沿用执行器地址。
        return self.triage_base_url or self.pi_base_url

    def secret_values(self) -> list[str]:
        # 收集所有已配置密钥，供日志和产物统一脱敏。
        values = (
            self.github_token,
            self.github_webhook_secret,
            self.database_password,
            self.openai_api_key,
            self.pi_api_key,
        )
        return [value.get_secret_value() for value in values if value and value.get_secret_value()]
