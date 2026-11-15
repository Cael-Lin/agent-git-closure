import json
from collections.abc import Iterator
from datetime import UTC, datetime
from http.client import HTTPException
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, Field, field_validator


class GitHubError(Exception):
    # 表示可向调用方展示的平台请求错误。
    pass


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


class GitHubClient:
    # 查询可信仓库身份，并分页读取当前可访问的问题快照。

    def __init__(self, token: str | None = None, timeout: float = 30) -> None:
        # 保存可选认证令牌和单次请求超时，不在初始化时发起请求。
        self.token = token
        self.timeout = timeout

    def _get(self, path: str) -> object:
        # 读取 API JSON，将网络和协议错误转为不含凭据的提示。
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "issue-ingestion-client",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = Request(f"https://api.github.com{path}", headers=headers)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            # 只展示状态码和限流头，不回显可能含敏感内容的响应正文。
            retry_after = exc.headers.get("Retry-After")
            reset = exc.headers.get("X-RateLimit-Reset")
            hint = ""
            if exc.code in {403, 429}:
                hint = f"；检查权限或限流（Retry-After={retry_after}, reset={reset}）"
            raise GitHubError(f"GitHub API 返回 HTTP {exc.code}{hint}") from None
        except (URLError, TimeoutError, OSError, HTTPException):
            raise GitHubError("GitHub API 网络请求失败，请检查网络后重试") from None
        except (ValueError, UnicodeError):
            raise GitHubError("GitHub API 返回了无效 JSON") from None

    def repository(self, name: str) -> Repository:
        # 按仓库名称查询稳定 ID，并校验 API 返回的必要字段。
        return Repository.model_validate(self._get(f"/repos/{name}"))

    def issue_pages(
        self, repository: Repository, since: datetime | None = None
    ) -> Iterator[list[Issue]]:
        # 按稳定 ID 查询，避免仓库改名或原名称被复用后混入其他仓库的数据。
        params = {"state": "all", "sort": "created", "direction": "asc", "per_page": 100}
        if since is not None:
            if since.tzinfo is None:
                raise ValueError("同步时间必须包含时区")
            params["since"] = since.astimezone(UTC).isoformat(timespec="seconds")
        page = 1
        while True:
            payload = self._get(
                f"/repositories/{repository.id}/issues?{urlencode({**params, 'page': page})}"
            )
            if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
                raise GitHubError("GitHub issue 列表格式无效")
            # 是否继续分页按原始条数判断，全是 PR 的一页也不能提前停止。
            yield [Issue.model_validate(item) for item in payload if "pull_request" not in item]
            if len(payload) < 100:
                return
            page += 1
