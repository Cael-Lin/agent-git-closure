# GitHub issue 接入

## 目标与范围

通过首次全量同步补齐存量 issue，通过 webhook 更新快照，并在服务启动和收到事件时触发后台增量补拉。同步进度按仓库独立保存，不能从数据库里最大的 issue 更新时间推断。当前只支持 github.com，保存快照和 delivery 去重记录，不执行修复、不调用模型、不创建 PR。

应用不运行定时 GitHub 轮询。最后一个事件丢失且之后没有新事件时，需要手动同步或重启接收服务；无人值守的低频定时校对仍属于后续能力。API 同步恢复当前仍可访问的问题快照，不恢复完整事件历史，也不自动移除远端已删除或转出的旧快照。

## 设计与数据流

```mermaid
flowchart LR
    Start[服务启动或手动 issues sync] --> Request[PostgreSQL 持久化仓库同步请求]
    GitHub[GitHub issues webhook] --> WS[gh-webhook WebSocket 转发]
    WS --> HTTP[本地签名 HTTP 接收器]
    HTTP --> Commit[事务保存快照、delivery 和同步请求]
    Commit --> PG[(PostgreSQL)]
    Commit --> Ack[提交后返回 202]
    Commit --> Wake[唤醒后台同步线程]
    Request --> Worker[每仓库合并请求并串行同步]
    Wake --> Worker
    Worker --> API[分页获取 issues API]
    API --> Save[逐页保存快照]
    Save --> PG
    Save --> Cursor[全部成功后推进独立同步进度]
    Cursor --> PG
```

CLI 负责参数和输出，GitHub 客户端负责仓库查询和分页，存储模块负责事务和同步进度，`issue_sync.py` 负责补拉与后台唤醒。无需增加消息中间件：同步请求计数保存在 PostgreSQL，内存通知仅用于及时唤醒。进程退出后请求仍在，服务重启会为全部配置仓库再次请求同步。

| 路径 | 职责 |
|---|---|
| `src/agent_git_closure/cli.py` | `db migrate`、`issues serve/sync/list/forward` 和参数校验 |
| `src/agent_git_closure/config.py` | 数据库、GitHub 请求、webhook secret、重叠窗口和日志目录配置 |
| `src/agent_git_closure/github.py` | 按仓库稳定 ID 分页读取 issue，过滤 PR |
| `src/agent_git_closure/issue_ingestion.py` | 签名、事件校验、提交后确认和后台唤醒 |
| `src/agent_git_closure/issue_sync.py` | 单次同步、首次全量、增量补偿和后台线程 |
| `src/agent_git_closure/issue_store.py` | 快照、delivery、请求计数和同步进度 |
| `src/agent_git_closure/database.py` | 显式版本迁移和连接释放 |
| `src/agent_git_closure/migrations/` | 随包分发的版本 SQL |
| `tests/` | 协议替身及真实 PostgreSQL 隔离 schema 验证 |

## 数据库准备与升级

默认数据库为 `127.0.0.1:5432/agent_git_closure`。配置保存在环境变量或被 Git 忽略的 `.env`，不要提交真实凭据。

```bash
# 仅数据库尚未创建时执行；凭据使用本地部署配置。
createdb --host 127.0.0.1 --port 5432 agent_git_closure
cp -n .env.example .env
# 编辑 .env，配置数据库账号、目标仓库和 webhook secret。
uv sync --locked
uv run agent-git-closure db migrate
```

数据库和 schema 需提前存在，业务启动不建表。项目表、索引及约束统一使用 `agc_` 前缀，迁移记录表也遵循该约定；数据库名仍为 `agent_git_closure`。`001_issue_store.sql` 创建初始结构，`002_business_ids.sql` 为四张业务表增加内部自增主键；已应用的 SQL 不得修改。`database.py` 按版本管理迁移，`issue_store.py` 继续通过业务唯一键读写。

### 内部 ID 与业务唯一键

每张业务表使用 `id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY`。旧记录在升级时自动分配 ID，新记录由数据库生成。ID 只表示当前表中的内部身份，不保证连续，也不代表业务顺序；不同表的 ID 可以相同。内部 ID 便于后续任务和执行记录关联，本次不改列表输出，也不调整现有业务外键。

| 表 | 主键 | 业务唯一键 | 数据 |
|---|---|---|---|
| `agc_schema_migrations` | `version` | — | SQL 校验值和应用时间 |
| `agc_repositories` | `id` | `instance, repository_id` | 稳定仓库 ID 和当前仓库名 |
| `agc_issues` | `id` | `instance, repository_id, number` | UTC 更新时间和 JSONB 快照 |
| `agc_deliveries` | `id` | `instance, delivery_id` | 对应仓库和 issue 编号 |
| `agc_issue_sync_state` | `id` | `instance, repository_id` | 同步进度、请求计数和完成计数 |

自增 ID 不能代替业务去重。`issue_store.py` 的 `ON CONFLICT` 仍使用上表中的业务字段，更新快照、仓库改名和重复投递不会替换已有记录的 ID。仓库与 issue 的联合外键继续引用业务唯一键，delivery 外键仍延迟到事务提交时检查，允许同一事务先登记投递再保存快照。

```mermaid
flowchart LR
    A[已有版本 1 数据库或空 schema] --> B[database.py 校验版本并取得迁移锁]
    B --> C[001 建初始表，已有版本跳过]
    C --> D[002 增加自增 ID 并保留业务唯一键和外键]
    D --> E[提交结构与迁移记录]
    E --> F[issue_store.py 按业务唯一键读写]
```

### 升级顺序与失败处理

升级前确认目标数据库并备份，避免在持续收取事件或执行同步时升级。由用户安排现有服务和转发进程的维护窗口；应用不会自动停止其他进程。执行 `db migrate` 时，先取得事务级 advisory lock，再校验版本与校验值；`002` 显式移除三条依赖旧主键的外键，逐表增加自增 ID、把旧联合主键改成唯一约束、建立 ID 主键，最后恢复同名外键。整个过程和迁移记录在同一事务中提交，不使用 `CASCADE`，不删除业务数据，不重置游标或请求计数。

迁移会取得表锁；并发迁移通过 advisory lock 串行执行，普通读写可能短暂等待。锁等待或语句执行超时均按现有数据库配置终止，失败整体回滚到升级前结构，修复原因后可重试。不要通过删库解决普通升级失败。重复迁移返回无新增版本，校验值不匹配或出现未知版本时拒绝运行。事务提交后不能通过删除迁移记录回退；确需恢复时，应在维护窗口使用升级前备份及匹配的程序版本。

新库顺序应用版本 1、2；已有版本 1 的库只应用版本 2。方案涉及 `migrations/002_business_ids.sql`、`database.py` 的版本列表和 `tests/` 的隔离 schema 回归；业务接口、webhook 提交边界及后台补拉顺序保持一致，不产生平台写操作。

验证使用真实 PostgreSQL 隔离 schema，覆盖空库初始化、存量升级后所有旧字段保留、ID 自动生成及更新后稳定、业务唯一键与外键约束、delivery 延迟检查、并发和重复迁移、第二版中途失败整体回滚与重试，并运行现有 webhook 和同步回归。真实环境升级后核对版本、行数和原有数据；本次不提供 SQLite 导入。

## 手动同步存量和增量

```bash
uv run agent-git-closure issues sync --repo owner/repo
uv run agent-git-closure issues list --limit 20
# 手动复核全部当前可访问的问题，不使用时间下限。
uv run agent-git-closure issues sync --repo owner/repo --full
```

`--repo` 可重复，覆盖 `AGC_GITHUB_REPOSITORIES`。手动同步不要求 webhook secret，也不要求模型凭据。首次按 `state=all` 全量获取，包含已关闭 issue；后续默认增量。API 返回 PR 时过滤，不为补拉结果伪造 delivery。快照入库不代表创建修复任务。

执行顺序：检查数据库版本 → 查询可信仓库 ID → 持久化同步请求 → 尝试取得该仓库的会话级 advisory lock → 读取独立进度与本次开始时间 → 请求并保存所有分页 → 提交新进度及本次已处理的请求计数 → 释放连接和锁。同仓库另一个同步正在执行时返回 busy，手动调用需稍后重试；不同仓库可以独立同步。多仓库手动同步中个别失败不阻止其他仓库，最终退出码非零并分别报告结果。

增量请求使用 `since=上次完整成功扫描的开始时间－重叠窗口`，默认重叠 120 秒。时间统一 UTC，查询边界取整秒。每页写入短事务，HTTP 请求不占用数据库事务；全部页面成功后才推进同步进度。中途失败可以留下已保存的页面，但旧进度不变，重试安全重读。空结果也代表一次成功扫描，应推进进度。后续更晚的 webhook 快照不会被旧页面覆盖。

GitHub 列表分页不是一致性快照，扫描期间数据可能变化。使用创建顺序减少因更新时间变化产生的翻页移动，配合重叠窗口和后续扫描收敛；需要较高完整性时手动 `--full` 复核，不能承诺时间游标恢复所有历史事件。重叠窗口也不能覆盖任意程度的时钟偏差，宿主机应正常校时。

## 启动服务并接收 webhook

GitHub 不能直接访问你电脑上的 `localhost`。开发时，`gh-webhook` 扩展会从本机主动连接 GitHub，再把事件转给本地接收器，所以不需要公网 IP 或端口映射。接收器只监听 `127.0.0.1`，没有 TLS；正式部署应使用 GitHub 能访问的 HTTPS 地址。

### 1. 配置仓库、访问令牌和 secret

在项目根目录编辑 `.env`。`AGC_GITHUB_REPOSITORIES` 使用 JSON 数组；多个仓库写在同一个数组中：

```dotenv
AGC_GITHUB_REPOSITORIES=["owner/private-repo", "owner/another-repo"]
GITHUB_TOKEN=粘贴有这些仓库读取权限的token
AGC_GITHUB_WEBHOOK_SECRET=粘贴下一步生成的secret
```

用下面的命令生成 webhook secret：

```bash
openssl rand -hex 32
```

把命令输出的随机字符串填入 `.env` 的 `AGC_GITHUB_WEBHOOK_SECRET`。这是 webhook 验签密钥，不是 GitHub token。`.env` 已被 Git 忽略，不要把 token 或 secret 提交到仓库。

私有仓库必须配置 GitHub API token。Fine-grained token 需授权数组中的每个仓库，并授予 Metadata 读取和 Issues 读取权限；classic token 需要 `repo` 权限。也可以先用 `gh auth login` 登录有仓库读取权限的账号，再在启动服务的终端执行 `export GITHUB_TOKEN="$(gh auth token)"`。`gh` 的登录状态不会自动传给应用。

### 2. 启动接收服务

先按“数据库准备与升级”完成 PostgreSQL 配置和 `db migrate`。然后在第一个终端、项目根目录运行：

```bash
uv run agent-git-closure issues serve
```

不带 `--repo` 时，服务使用 `.env` 或环境变量中的 `AGC_GITHUB_REPOSITORIES` 全部仓库。需要临时指定仓库时，可以重复传入 `--repo`；只要传了 `--repo`，命令行列表就会覆盖配置文件列表：

```bash
uv run agent-git-closure issues serve \
  --repo owner/private-repo \
  --repo owner/another-repo
```

应用会先查询列表中的每个仓库，再监听本机端口。列表中任何一个仓库无法读取，服务都会在开始监听前失败。看到 `正在接收 http://127.0.0.1:8000/webhooks/github` 表示接收器已启动；随后服务会在后台同步存量 issue，不必等同步完成才启动转发。首次同步读取所有状态并排除 PR，之后按各仓库进度增量补拉。

### 3. 启动 GitHub 事件转发

第二个终端安装并登录 GitHub CLI 扩展：

```bash
gh auth login
gh auth status
gh extension install cli/gh-webhook
```

在项目根目录通过包装命令启动转发。它读取与接收器相同的 `.env` 和 `AGC_GITHUB_WEBHOOK_SECRET`，无需再在终端粘贴 secret：

```bash
uv run agent-git-closure issues forward --repo owner/private-repo
```

`forward` 每次只转发一个仓库，`--repo` 不可重复；仅当 `AGC_GITHUB_REPOSITORIES` 恰好配置一个仓库时，才可省略。目标地址默认是 `http://127.0.0.1:8000/webhooks/github`。接收器使用其他端口时，两端需保持一致，例如分别运行 `issues serve --port 8001` 和 `issues forward --repo owner/private-repo --port 8001`。

应用的 `GITHUB_TOKEN`、`gh` 登录凭据和 `AGC_GITHUB_WEBHOOK_SECRET` 用途不同：前者让应用读取私有仓库 issue；`gh` 登录凭据用于创建和转发开发 webhook，账号需要仓库 webhook 管理权限；secret 由接收器和转发端共同用于签名校验。

配置了多个仓库时，保持一个 `issues serve` 服务运行，并为每个仓库分别启动一条转发命令。例如两个仓库分别在两个终端运行：

```bash
uv run agent-git-closure issues forward --repo owner/private-repo
```

```bash
uv run agent-git-closure issues forward --repo owner/another-repo
```

包装命令启动官方 `gh webhook forward` 子进程，收集其标准输出和错误输出，并在退出时转交退出码。Ctrl+C 会终止该命令创建的子进程。每个仓库同时只能有一个开发转发；应用服务和所有转发进程都必须保持运行，停止任一进程都会中断相应的接收链路。

也可直接使用原始命令。`gh` 不会读取项目 `.env`，需在这个终端自行设置相同的 secret：

```bash
export AGC_GITHUB_WEBHOOK_SECRET='粘贴.env中相同的secret'
gh webhook forward --repo owner/private-repo --events issues \
  --url http://127.0.0.1:8000/webhooks/github \
  --secret "$AGC_GITHUB_WEBHOOK_SECRET"
```

原始命令不会自动写入项目日志文件。官方扩展带 `--url` 时不输出逐条成功事件，逐事件结果查看 `app_yyyy_mm_dd.log`。已有进程不会自动加载日志实现；需要用户重启接收服务，并用 `issues forward` 重新启动转发，详见[运行日志设计与使用](#运行日志设计与使用)。

接收 `issues/opened`、`edited`、`closed`、`reopened`；`ping`、其他事件、未处理的 action 和 PR 返回 200 后忽略。请求正文长度须在 1 字节到 2 MiB 之间，读取超时 10 秒，不接受 `Transfer-Encoding`。接收顺序：限制正文 → 对原始字节 HMAC-SHA256 验签 → 校验 delivery、事件动作、可信仓库 ID 和 issue → 同一事务保存快照、去重记录、同步请求 → 提交 → 唤醒后台线程并返回 202。回调不请求 GitHub 列表 API。

数据库唯一约束处理重复及并发投递，旧快照不能覆盖新快照。重复 delivery 返回 202，不再增加同步请求。后台按仓库合并已积累的请求；扫描期间收到新事件时，再执行下一次补拉，不把它误记为已完成。同一仓库已有扫描时，后台约 1 秒后重试，请求不会丢失。后台失败保留请求和旧进度，输出脱敏错误；下一次事件、重启或手动同步可以重试，不在故障期间无限请求 GitHub。

## 运行日志设计与使用

### 目标和文件职责

CLI 通过标准库 `logging` 同时输出终端和本地文件。默认目录为工作目录下的 `logs/`，可用 `AGC_LOG_DIRECTORY` 修改。应用写 `app_yyyy_mm_dd.log`；通过 `issues forward` 启动的官方扩展写 `gh_webhook_yyyy_mm_dd.log`。日期按宿主机本地时间，在每条日志写入时决定，跨天后的第一条日志自动进入新文件；旧文件保留，不自动清理。日志目录加入 Git 忽略规则。

`runtime_logging.py` 负责日志格式、按天分文件、已配置密钥脱敏及处理器释放；`webhook_forward.py` 负责启动官方扩展、收集标准输出与错误输出、转交退出码和清理子进程。CLI 增加 `issues forward --repo owner/repo --port 8000`，每次转发一个仓库，读取应用同一份 `.env` 中的 secret。扩展仍负责创建开发 webhook 和维持 WebSocket，包装命令不另建代理，也不增加定时轮询。

```mermaid
flowchart LR
    CLI[CLI 命令与后台同步] --> App[应用日志]
    HTTP[接收器状态与保存结果] --> App
    Forward[issues forward] --> GH[gh webhook forward 子进程]
    GH --> Output[收集标准输出和错误输出]
    Output --> GHLog[转发日志]
    App --> AppFile[logs/app_yyyy_mm_dd.log]
    GHLog --> GHFile[logs/gh_webhook_yyyy_mm_dd.log]
    App --> Terminal[终端]
    GHLog --> Terminal
```

### 执行顺序和边界

解析配置后初始化日志；记录命令开始、完成或失败。接收器只记录固定响应说明、已校验仓库、issue 编号、action 和处理状态；快照与去重记录提交后才记录保存成功。后台同步记录开始、完成数量及脱敏失败原因，不打印 issue 正文、请求头、签名、连接串或子进程完整启动参数。记录日志不改变事务、重投与同步进度规则。

转发命令先校验单个仓库、端口和 secret，再以参数数组启动 `gh webhook forward`，合并收集输出，追加转发进程的启动和退出记录。官方扩展带 `--url` 时不输出逐条成功事件，接收结果应查应用日志；只运行原始 `gh webhook forward` 不会自动写入本项目日志文件。Ctrl+C 时终止包装命令创建的子进程，限时等待，超时则强制结束；不停止用户另行启动的转发进程，也不额外删除远端 webhook。扩展未安装、无法启动或异常退出时明确报错，不静默切换工具。

每个进程独立管理处理器，同日多进程追加同名文件；不共享轮转重命名状态。文件用 UTF-8，单条日志写完关闭文件，退出释放处理器。目录不可创建或文件不可写时命令失败，不能声称日志已保存。已配置的 token、webhook secret、数据库密码和模型密钥在写入文件与终端前替换；不收集外部正文。日志是运行记录，不代替数据库中的可靠投递台账。此功能不改变数据库、迁移或已有快照。

### 验证

使用临时目录验证文件命名、午夜切换、同日追加、终端输出与密钥脱敏；用子进程替身验证输出收集、非零退出码和取消清理，不在测试中注册真实 webhook。真实 PostgreSQL 隔离 schema 测试验证成功、重复及失败回调日志与提交结果一致。真实转发验证需要用户主动运行包装命令及目标仓库管理权限，已有进程需要手动重启才能加载日志实现。

## 配置参考

环境变量优先于 `.env`。公共仓库可以不配置 token；私有仓库需要 token 对每个仓库都有读取权限，包括仓库元数据和 Issues。若数组里有仓库不可读，`serve` 会在启动监听前失败。没有 token 时 API 配额较低，多次补拉应留意限流。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `AGC_LOG_DIRECTORY` | `logs` | 运行日志目录，相对路径从命令工作目录起算；按本地日期分文件并保留旧日志，同时输出到 stderr |
| `AGC_GITHUB_REPOSITORIES` | `[]` | `owner/repo` JSON 数组；`serve/sync` 未传 `--repo` 时使用全部配置，传入时覆盖配置；`forward` 仅在数组恰有一个仓库时可省略 `--repo` |
| `GITHUB_TOKEN` / `GH_TOKEN` | 未设置 | API token，优先 `GITHUB_TOKEN`；私有仓库需元数据与 Issues 读取权限 |
| `AGC_GITHUB_TIMEOUT_SECONDS` | `30` | 有限正数，单次 HTTP 请求超时 |
| `AGC_ISSUE_SYNC_OVERLAP_SECONDS` | `120` | 正整数秒，增量同步重叠窗口 |
| `AGC_GITHUB_WEBHOOK_SECRET` | 未设置 | `serve` 与 `forward` 必需，两端保持一致 |
| `AGC_DATABASE_HOST` | `127.0.0.1` | 容器中需配置可达宿主机地址 |
| `AGC_DATABASE_PORT` | `5432` | PostgreSQL 端口 |
| `AGC_DATABASE_NAME` | `agent_git_closure` | 已存在的数据库 |
| `AGC_DATABASE_USER` | 未设置 | 留空使用 libpq 默认认证配置 |
| `AGC_DATABASE_PASSWORD` | 未设置 | SecretStr，不输出真实值 |
| `AGC_DATABASE_SCHEMA` | `public` | 已存在的 schema |
| `AGC_DATABASE_CONNECT_TIMEOUT_SECONDS` | `5` | 连接超时秒数 |
| `AGC_DATABASE_STATEMENT_TIMEOUT_MS` | `5000` | SQL 超时毫秒数 |
| `AGC_DATABASE_LOCK_TIMEOUT_MS` | `3000` | 锁等待超时毫秒数 |

## 失败处理与验证

- 仓库为空、路径无效、`serve/forward` 缺 secret 或端口无效：启动前报用法错误。`forward` 未指定 `--repo` 且配置数组不是单个仓库时，也需明确指定仓库。
- 日志目录不可创建或文件不可写时，命令失败；检查 `AGC_LOG_DIRECTORY` 与目录权限。`gh-webhook` 未安装、子进程无法启动或异常退出时，包装命令明确报错，退出码非零。
- 数据库不可达、迁移缺失或 checksum 不符：明确失败，不回退 SQLite 或隐式建表。
- GitHub 返回 401/404 时，先核对仓库路径和 token；私有仓库常见原因是 token 未配置、没有该仓库的访问权，或缺少元数据/Issues 读取权限。返回 403/429 时检查权限和限流提示。请求失败不推进同步进度，手动命令退出非零。
- 路径不是 `/webhooks/github` 返回 404；`Content-Length` 无效、使用 `Transfer-Encoding`、正文不完整返回 400；缺少 `Content-Length`、正文为空或超过 2 MiB 返回 413；读取超时返回 408。
- 签名无效返回 401，未知仓库 403，事件正文格式无效 400，持久化失败 503。`ping`、未订阅事件、未处理 action 和 PR 返回 200；事务提交后成功或重复 delivery 返回 202。
- GitHub 不自动重投失败 delivery。恢复服务后手动 redeliver，或执行 `issues sync` 补齐当前快照；后者不能恢复完整事件历史。
- 外部 gh-webhook 的断线重连不等于应用重启，接收器无法直接感知其连接状态。没有后续事件时应手动同步；不能将此方案描述为自动定时补偿。
- Ctrl+C 停止接收和后台通知，正在执行的 HTTP 请求受单次超时约束，线程在当前分页返回后退出；未完成同步不推进进度。同步请求持久保存，重启可恢复。

自动测试使用真实 PostgreSQL 的随机隔离 schema，覆盖全量与增量边界、分页中断、空结果、旧事件、并发锁、扫描期间新请求、进程重建、HTTP 事务确认、迁移和回滚。HTTP 与 GitHub API 使用可控替身，不在真实仓库创建问题或 webhook。真实端到端验证需受控仓库和 webhook 管理权限，分别检查存量、创建、编辑、关闭、停止服务后补拉及重复投递。

官方参考：[issue 列表 API](https://docs.github.com/en/rest/issues/issues#list-repository-issues)、[webhook 最佳实践](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks)、[失败 delivery 恢复](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries)、[GitHub CLI 转发](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/using-the-github-cli-to-forward-webhooks-for-testing)。完整修复流程见[项目规划入口](plans/项目规划入口.md)。
