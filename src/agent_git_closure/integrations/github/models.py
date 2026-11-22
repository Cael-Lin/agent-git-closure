from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Repository(BaseModel):
    # 保存仓库稳定 ID 和展示名称，仓库改名不改变身份。

    id: int = Field(gt=0)
    full_name: str


class Issue(BaseModel):
    # 校验问题的必要字段，同时保留 GitHub 返回的附加字段。

    # 快照保留标签等附加数据，避免落库时丢掉当前流程尚未使用的字段。
    model_config = ConfigDict(extra="allow")

    id: int = Field(gt=0)
    number: int = Field(gt=0)
    title: str
    body: str | None = None
    state: Literal["open", "closed"]
    html_url: str
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        # 拒绝没有时区的时间，并统一转为 UTC 供存储和比较。
        if value.tzinfo is None:
            raise ValueError("GitHub 时间必须包含时区")
        return value.astimezone(UTC)
