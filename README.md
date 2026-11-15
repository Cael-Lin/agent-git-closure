# agent-git-closure

基于 Agno 构建的多仓库 issue 自动处理服务。目标是通过配置管理多个 GitHub、GitLab 仓库，接收 issue 创建、编辑、关闭和重开 webhook，在隔离容器内完成问题复现、开发修复、测试和独立评审，并在满足验收条件后推送分支，创建 draft PR/MR。

当前支持 github.com issue 全量与增量同步，接收 `issues/opened`、`edited`、`closed`、`reopened` webhook，并在服务启动和收到新事件时后台补拉。官方 `gh-webhook` 扩展保持 WebSocket 连接，将事件转发到本地 HTTP 接收器；快照、delivery 去重记录和同步进度保存在 PostgreSQL。项目还提供显式数据库迁移、配置检查和无工具的 Agno Agent 示例。Issue 接入不调用模型，也不执行修复；应用不运行定时轮询。完整多平台仓库配置、GitLab 接入、容器执行、开发执行器、修复循环和自动发布仍处于规划阶段，具体设计见 [实施规划](docs/plans/README.md)。

## 目标能力

规划中的目标仓库配置登记平台实例、仓库标识、目标分支、触发条件和测试要求。服务接收 issue 创建事件后，持久化任务并交由 Agno 工作流调度；当前接入只保存快照，尚无修复任务调度。

- **多平台、多仓库**：同时管理 GitHub、GitLab 及自托管实例，通过平台适配器统一 issue、分支和 PR/MR 操作。
- **复现与修复循环**：判断问题、复现故障、开发修复、运行检查、独立评审；有失败证据时继续修复，受轮次、时间和费用上限约束。
- **默认容器隔离**：每个任务使用独立容器、工作区和分支，开发执行器与测试在目标仓库的运行环境中执行。
- **可配置开发执行器**：使用全局默认执行器，允许目标仓库覆盖；通过适配器接入 pi、Codex CLI、Claude Code 等 coding agent，具体兼容性在实现时验证。
- **可核查交付**：保存复现、测试和评审证据，创建 draft PR/MR 供维护者审查。创建 PR/MR 与 issue 最终解决分别记录。

配置采用“全局默认值 + 仓库覆盖”，执行器配置档定义工具与模型，仓库配置定义运行镜像和验证命令。设计示例与继承规则见 [多仓库与执行器配置](docs/plans/repository-and-executor-configuration.md)；该示例尚不能由当前程序加载。

## 本地启动

需要安装 [uv](https://docs.astral.sh/uv/)。项目使用 Python 3.12，版本由 `.python-version` 指定；以下命令均在项目根目录执行。

```bash
uv sync --locked
uv run agent-git-closure doctor
```

`doctor` 输出项目版本、Agno 版本、组件导入结果及模型配置，不打印密钥，也不调用模型。未配置密钥时，`openai_api_key_configured` 为 `false`，仍可完成检查。也可以使用 `uv run python -m agent_git_closure doctor`。

## 同步与接收 GitHub issue

先准备本地 PostgreSQL，默认地址为 `127.0.0.1:5432`，默认数据库为 `agent_git_closure`。数据库和 schema 需提前存在，账号密码由部署配置提供；项目通过 Psycopg 3 的 binary 包访问数据库。在 `.env` 中配置仓库列表、webhook secret 和数据库连接，再显式迁移表结构：

```bash
cp -n .env.example .env
# 编辑 .env，设置 AGC_GITHUB_REPOSITORIES、AGC_GITHUB_WEBHOOK_SECRET 和数据库配置。
uv run agent-git-closure db migrate
uv run agent-git-closure issues serve
```

`AGC_GITHUB_REPOSITORIES` 是 JSON 数组，例如 `["owner/repo", "org/another-repo"]`。不带 `--repo` 时，`serve` 会使用数组中的全部仓库；重复传入 `--repo` 可以临时指定仓库，并覆盖配置文件中的列表。私有仓库必须配置有读取权限的 `GITHUB_TOKEN` 或 `GH_TOKEN`，否则查询仓库时可能收到 404。服务启动后会先查询每个仓库，再为它们登记补拉请求并开始监听；首次全量读取所有状态的 issue，排除 PR，已有同步进度时执行增量。接收器默认监听 `127.0.0.1:8000/webhooks/github`，业务启动只检查数据库版本，不自动建表。

另开终端安装官方 `gh-webhook` 扩展，再通过项目命令转发 GitHub 事件。命令读取同一份 `.env` 中的 `AGC_GITHUB_WEBHOOK_SECRET`，启动官方扩展并收集日志；转发账号需要仓库 webhook 管理权限：

```bash
gh auth login
gh extension install cli/gh-webhook
uv run agent-git-closure issues forward --repo owner/repo
# 接收器使用其他端口时，两端端口需一致。
# uv run agent-git-closure issues forward --repo owner/repo --port 8001
```

`forward` 每次只接受一个仓库；配置数组恰好有一个仓库时可以省略 `--repo`，多个仓库需分别运行转发命令。接收器和转发进程必须同时运行。转发进程退出时，命令转交其退出码；Ctrl+C 会终止该命令创建的子进程。也可直接运行原始 `gh webhook forward`，但需要自行传入 secret，且不会自动写入项目日志。完整步骤、原始命令示例、token 权限和失败处理见 [GitHub issue 接入](docs/GitHub%20issue%20接入.md)。可在另一终端手动同步并查询快照：

```bash
uv run agent-git-closure issues sync --repo owner/repo
uv run agent-git-closure issues list --limit 20
# 强制全量复核当前仍可访问的 issue。
uv run agent-git-closure issues sync --repo owner/repo --full
```

`sync` 的 `--repo` 可重复，覆盖环境配置中的仓库列表，不要求 webhook secret 或模型凭据。各仓库独立保存完整扫描的进度，增量默认重叠 120 秒，通过 `AGC_ISSUE_SYNC_OVERLAP_SECONDS` 调整；全部分页成功后才推进进度，旧页面不会覆盖较新的快照。

Webhook 接收创建、编辑、关闭和重开动作，快照、delivery 去重记录和同步请求在同一事务中提交后返回 202，补拉在后台按仓库合并执行。重复 delivery 不增加请求；失败保留旧进度与待处理请求，通过新事件、重启或手动同步重试。应用不运行定时轮询；最后一个事件丢失且没有后续事件时，需要手动同步或重启接收服务。同步只恢复当前快照，不能恢复完整事件历史；需要事件记录时在 GitHub 手动重投失败 delivery。

项目表、迁移记录表和索引统一使用 `agc_` 前缀，仅保留 `001_issue_store.sql`，一次创建完整初始结构。当前开发环境通过明确授权的删库重建应用该结构，旧快照、delivery 和同步进度不会迁入；重建前应备份，重建后执行 `db migrate`，下一次同步从全量开始。`db migrate` 本身不删库。表名与重建说明见 [GitHub issue 接入](docs/GitHub%20issue%20接入.md)。

## 运行日志

CLI 使用标准库 `logging`，默认在命令工作目录下创建 `logs/`，可用 `AGC_LOG_DIRECTORY` 指定其他目录。应用日志写入 `app_yyyy_mm_dd.log`；`issues forward` 收集官方扩展的标准输出和错误输出，写入 `gh_webhook_yyyy_mm_dd.log`。每条日志按宿主机本地日期选择文件，跨天自动换文件，同日追加，保留旧日志，同时输出到 stderr。

官方扩展带 `--url` 时不输出逐条成功事件，逐事件接收结果查看应用日志。已在运行的接收服务和原始 `gh` 转发进程不会自动获得新日志；需要用户重启接收服务，并改用 `issues forward` 启动转发。日志格式、脱敏与失败处理见 [运行日志设计与使用](docs/GitHub%20issue%20接入.md#运行日志设计与使用)。

## 手动运行 Agent 示例

复制配置示例，并在 `.env` 中填写自己的 `OPENAI_API_KEY`。进程环境变量优先于 `.env`；文件路径相对于命令的工作目录。模型需在所用账号中可用。

```bash
cp -n .env.example .env
# 编辑 .env，填写凭据并按需修改模型。
uv run agent-git-closure demo "登录接口偶发返回 500，请整理需要补充的信息和验收条件。"
```

`demo` 会发送真实模型请求并产生费用，输出问题处理建议。它没有文件、Shell 或 GitHub 工具，不执行代码修复。缺少密钥时命令以退出码 2 结束；认证、网络或模型权限错误需要检查对应配置。

| 配置 | 默认值 | 用途 |
|---|---|---|
| `OPENAI_API_KEY` | 未设置 | 仅模型调用必需；不会在配置检查中展示 |
| `AGC_MODEL` | `gpt-4.1-mini` | 示例 Agent 使用的 OpenAI 模型 |
| `AGC_MODEL_TIMEOUT_SECONDS` | `60` | 模型 HTTP 请求超时，单位为秒，必须大于 0；不是整条工作流的总时限 |

## 开发检查

```bash
uv run ruff check .
uv run ruff format --check .
uv run python -m unittest discover -s tests -v
```

依赖版本由 `uv.lock` 锁定。运行数据、凭据和虚拟环境不纳入版本控制。数据库测试使用真实 PostgreSQL 和随机隔离 schema，运行前需准备可连接的测试数据库及创建 schema 的权限；测试只清理自己创建的 schema。接入、同步与存储测试覆盖签名验证、跨仓库隔离、并发去重、事务确认、版本迁移、全量与增量边界、分页失败、空结果、扫描期间新请求和重启恢复，使用模拟事件与 API 替身，不写 GitHub。完整工作流测试范围和验收条件见 [实施阶段](docs/plans/implementation-roadmap.md)。

## 文档

- [GitHub issue 接入](docs/GitHub%20issue%20接入.md)：PostgreSQL 准备与升级、全量与增量同步、WebSocket 转发、webhook 与失败恢复。
- [规划入口](docs/plans/README.md)：阅读顺序与当前范围。
- [架构规划](docs/plans/architecture.md)：多平台接入、Agno 编排、容器与执行器职责。
- [多仓库与执行器配置](docs/plans/repository-and-executor-configuration.md)：默认值、仓库覆盖、执行器适配及配置示意。
- [工作流与可靠性](docs/plans/workflow-and-reliability.md)：状态转换、测试与评审门禁、恢复和发布约束。
- [实施阶段](docs/plans/implementation-roadmap.md)：交付顺序、验收条件和待定事项。
