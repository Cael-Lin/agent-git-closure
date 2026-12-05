# agent-git-closure

基于 Agno 构建的多仓库 issue 自动处理服务。目标是通过配置管理多个 GitHub、GitLab 仓库，接收 issue 创建、编辑、关闭和重开 webhook，在隔离容器内完成问题复现、开发修复、测试和独立评审，并在满足验收条件后推送分支，创建 draft PR/MR。

当前支持 github.com issue 全量与增量同步，接收 `issues/opened`、`edited`、`closed`、`reopened` webhook，并在服务启动和收到新事件时后台补拉。官方 `gh-webhook` 扩展保持 WebSocket 连接，将事件转发到本地 HTTP 接收器；快照、delivery 去重记录和同步进度保存在 PostgreSQL。项目还提供显式数据库迁移、配置检查、无工具的 Agno Agent 示例，以及人工创建任务后在专属容器和工作区中检出基线提交、运行检查命令并保存证据的基线执行。服务内部已经实现判断和开发阶段：判断 Agent 输出结构化结果，信息不足时转人工且不启动容器；判断通过后在任务专属工作区和容器内调用 pi 开发执行器，校验并生成候选提交，任务停在 `testing`。这两个阶段尚未接入 `tasks run` 和任务创建。另有一个临时的 `pi probe`，在隔离容器内验证 pi 能否读取 issue 并修改代码，产物只写 `.agc/probes/`，不进入任务状态机。基线执行不调用模型，也不修改代码；正式开发阶段会发起真实模型运行。应用不运行定时轮询。完整多平台仓库配置、GitLab 接入、复现、测试执行、修复循环、独立评审和自动发布仍处于规划阶段，具体设计见 [实施规划](docs/plans/项目规划入口.md)。

## 目标能力

规划中的目标仓库配置登记平台实例、仓库标识、目标分支、触发条件和测试要求。服务接收 issue 创建事件后，持久化任务并交由 Agno 工作流调度；当前接入只保存快照，基线任务需人工创建，尚无自动修复任务调度。

- **多平台、多仓库**：同时管理 GitHub、GitLab 及自托管实例，通过平台适配器统一 issue、分支和 PR/MR 操作。
- **复现与修复循环**：判断问题、复现故障、开发修复、运行检查、独立评审；有失败证据时继续修复，受轮次、时间和费用上限约束。
- **默认容器隔离**：每个任务使用独立容器、工作区和分支，开发执行器与测试在目标仓库的运行环境中执行。
- **可配置开发执行器**：使用全局默认执行器，允许目标仓库覆盖；通过适配器接入 pi、Codex CLI、Claude Code 等 coding agent，具体兼容性在实现时验证。
- **可核查交付**：保存复现、测试和评审证据，创建 draft PR/MR 供维护者审查。创建 PR/MR 与 issue 最终解决分别记录。

配置采用“全局默认值 + 仓库覆盖”，执行器配置档定义工具与模型，仓库配置定义运行镜像和验证命令。设计示例与继承规则见 [多仓库与执行器配置](docs/plans/仓库执行配置.md)；该示例尚不能由当前程序加载。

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

`forward` 每次只接受一个仓库；配置数组恰好有一个仓库时可以省略 `--repo`，多个仓库需分别运行转发命令。接收器和转发进程必须同时运行。转发进程退出时，命令转交其退出码；Ctrl+C 会终止该命令创建的子进程。也可直接运行原始 `gh webhook forward`，但需要自行传入 secret，且不会自动写入项目日志。完整步骤、原始命令示例、token 权限和失败处理见 [Git issue 接入](docs/Git%20issue%20接入.md)。可在另一终端手动同步并查询快照：

```bash
uv run agent-git-closure issues sync --repo owner/repo
uv run agent-git-closure issues list --limit 20
# 强制全量复核当前仍可访问的 issue。
uv run agent-git-closure issues sync --repo owner/repo --full
```

`sync` 的 `--repo` 可重复，覆盖环境配置中的仓库列表，不要求 webhook secret 或模型凭据。各仓库独立保存完整扫描的进度，增量默认重叠 120 秒，通过 `AGC_ISSUE_SYNC_OVERLAP_SECONDS` 调整；全部分页成功后才推进进度，旧页面不会覆盖较新的快照。

Webhook 接收创建、编辑、关闭和重开动作，快照、delivery 去重记录和同步请求在同一事务中提交后返回 202，补拉在后台按仓库合并执行。重复 delivery 不增加请求；失败保留旧进度与待处理请求，通过新事件、重启或手动同步重试。应用不运行定时轮询；最后一个事件丢失且没有后续事件时，需要手动同步或重启接收服务。同步只恢复当前快照，不能恢复完整事件历史；需要事件记录时在 GitHub 手动重投失败 delivery。

项目表、迁移记录表、索引及约束统一使用 `agc_` 前缀。`001_issue_store.sql` 创建初始结构，`002_business_ids.sql` 为四张业务表增加自增 `id` 主键，原有业务联合键保留为唯一约束，`003_tasks.sql` 增加 `agc_tasks` 任务表，`004_executor_flow.sql` 为后续三角色流程增加任务流程列、轮次、角色调用和检查证据表，并把活动任务索引改为排除终态；迁移记录表仍以 `version` 为主键。升级前备份，在维护窗口执行 `db migrate`，已有快照、delivery、同步进度和基线任务保留。新库依次应用版本 1～4，已有库只应用尚未执行的后续版本。迁移失败整体回滚，不删库。表结构与升级步骤见 [Git issue 接入](docs/Git%20issue%20接入.md#数据库准备与升级)。

## 创建并执行基线任务

基线任务把已同步的 issue 变成一次可追溯的验证：使用指定镜像启动任务专属容器，在宿主机检出仓库默认分支后挂载到容器，按创建时给出的命令逐条运行并保存日志和报告。该流程需要本地可用的 Docker 和 `git`，私有仓库还需要配置有读取权限的 `GITHUB_TOKEN` 或 `GH_TOKEN`。

```bash
# 先确保目标 issue 已同步。
uv run agent-git-closure tasks create --repo owner/repo --issue 8 --image node:22-bookworm \
  --check "node --version" --check "test -f package.json"
uv run agent-git-closure tasks run --id 1
uv run agent-git-closure tasks list --limit 10
uv run agent-git-closure tasks show --id 1
```

同一个 issue 同时只允许一个 `queued` 或 `running` 任务，重复创建会复用已有任务并输出 `created=false`；任务结束后可以重新创建。工作区、逐条检查日志和 `report.json` 保存在 `.agc/tasks/<id>/`，检查命令失败或超时时任务为 `failed`，`tasks run` 以退出码 1 结束。单条检查超时默认 900 秒，可用 `AGC_TASK_CHECK_TIMEOUT_SECONDS` 调整；创建任务时也可以通过 `--timeout-seconds` 为单个任务指定。Docker 不可用、检出失败或容器启动失败都会让任务明确失败，不会改在宿主机执行仓库命令。当前不调用模型、不修改代码，也不创建 PR/MR。完整设计与失败处理见 [任务执行闭环](docs/任务执行闭环.md)。

## 验证 pi 执行器（临时）

`pi probe` 用于正式执行器接入前的最小验证：读取已同步 issue，在专属容器和 `.agc/probes/<id>/repo` 工作区中运行一次 pi，保存事件、diff 和报告。它不写 `agc_tasks`，不提交、不推送，也不创建 PR/MR。

```bash
# 构建固定版本的验证镜像。
docker build -t agc-pi:1.7.0 -f docker/pi.Dockerfile docker/

# 只检查镜像、容器工具和网关连通性，不调用模型。
uv run agent-git-closure pi probe --repo owner/repo --issue 1 \
  --image agc-pi:1.7.0 --check-only

# 完整验证会发起真实模型运行，可能产生费用。
uv run agent-git-closure pi probe --repo owner/repo --issue 1 \
  --image agc-pi:1.7.0 --timeout-seconds 1800
```

网关地址、供应商、模型、镜像、超时和可选网关 key 由 `.env` 中的 `AGC_PI_*` 配置；base URL 必须是容器内可达地址，不能写容器自己的 `127.0.0.1`。报告和产物在 `.agc/probes/<id>/`，该目录已被 Git 忽略。验证结果只说明 pi 能在隔离容器中改代码，不代表开发执行器已接入；范围、失败处理和验收条件见 [pi 执行器验证](docs/plans/pi%20执行器验证.md)，选型理由见 [ADR-0007](docs/adr/0007-首个执行器选pi.md)。

## 运行日志说明

应用日志与 `issues forward` 收集的转发日志默认按天写入 `logs/`，同时输出到终端。目录配置、文件命名、查看命令、模块职责、脱敏和排障见 [运行日志说明](docs/运行日志说明.md)。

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

依赖版本由 `uv.lock` 锁定。运行数据、凭据和虚拟环境不纳入版本控制。数据库测试使用真实 PostgreSQL 和随机隔离 schema，运行前需准备可连接的测试数据库及创建 schema 的权限；测试只清理自己创建的 schema。接入、同步与存储测试覆盖签名验证、跨仓库隔离、并发去重、事务确认、版本迁移、全量与增量边界、分页失败、空结果、扫描期间新请求和重启恢复；任务测试覆盖活动任务唯一性、创建复用、租约领取与过期、结束权限、容器参数和日志写入。测试使用模拟事件与 API 替身，不写 GitHub；真实 Docker 任务需单独验证。完整工作流测试范围和验收条件见 [实施阶段](docs/plans/项目实施路线.md)。

## 文档

- [术语表](GLOSSARY.md)：项目固定说法、各自不用的近义词。
- [决策记录](docs/adr/README.md)：决策索引、实现情况与已定方案的理由。
- [代码目录说明](docs/代码目录说明.md)：当前代码目录、模块职责、依赖方向和目录调整的兼容约定。
- [Git issue 接入](docs/Git%20issue%20接入.md)：PostgreSQL 准备与升级、全量与增量同步、WebSocket 转发、webhook 与失败恢复。
- [任务执行闭环](docs/任务执行闭环.md)：任务创建、专属工作区与容器、基线检查、日志与报告、失败处理。
- [运行日志说明](docs/运行日志说明.md)：应用与转发日志、目录配置、按天分文件、查看方式、脱敏与排障。
- [规划入口](docs/plans/项目规划入口.md)：阅读顺序与当前范围。
- [架构规划](docs/plans/系统架构规划.md)：多平台接入、Agno 编排、容器与执行器职责。
- [多仓库与执行器配置](docs/plans/仓库执行配置.md)：默认值、仓库覆盖、执行器适配及配置示意。
- [三角色执行方案](docs/plans/三角色执行方案.md)：判断、开发、评审三个角色的状态机、数据模型、证据与恢复规则。
- [工作流与可靠性](docs/plans/流程可靠保障.md)：状态转换、测试与评审门禁、恢复和发布约束。
- [实施阶段](docs/plans/项目实施路线.md)：交付顺序、验收条件和待定事项。
