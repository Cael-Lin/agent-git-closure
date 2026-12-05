# pi 执行器验证

本页记录首次接入执行器前的最小验证：确认 pi 能在任务容器内非交互运行、通过 magpie 调用 DeepSeek 修改代码，并留下可审查的证据。验证已经完成，`pi probe` 仍作为独立诊断入口保留；正式开发阶段已通过 `PiExecutor` 复用镜像、预检和事件解析，但尚未接入 CLI，也没有做真实模型和容器的端到端运行。

## 目标与范围

基线任务已经验证了镜像、检出、容器、检查命令和超时清理。下一步要先回答执行器本身的问题：pi 能否在容器内启动、认证、读取工作区、调用模型、修改文件，并在超时或失败时干净退出。这些问题没有答案之前，直接改任务状态机或接发布，会把环境故障、模型行为和数据一致性问题混在一起。

输入：

- PostgreSQL 中已同步的仓库与 issue 快照。本次使用数据库中的第一个仓库 `Cael-Lin/dtcplus-agent-web` 和第一个 issue #1。
- `.env` 中的 pi 配置：网关地址、模型、镜像、超时和可选网关 key。
- 已构建的 `agc-pi:1.7.0` 镜像。

输出：

- `.agc/probes/<probe_id>/prompt.md`：由 issue 快照生成的执行提示。
- `.agc/probes/<probe_id>/pi-agent/models.json`：容器内 pi 的最小模型配置。
- `.agc/probes/<probe_id>/repo`：检出默认分支并切出验证分支的工作区。
- `.agc/probes/<probe_id>/artifacts/`：预检、连通性、pi JSONL 事件、stderr 和变更 patch。
- `.agc/probes/<probe_id>/report.json`：本次验证的结构化结果。

本次做到：

- 新增临时命令 `pi probe`，读取已同步 issue，克隆工作区，启动任务专属容器，运行一次 pi。
- 先执行 `--check-only`，只验证镜像、容器、工具版本和网关连通性，不调用模型。
- 完整验证允许向 magpie 发起一次真实模型运行，运行中可能有多轮模型请求；保存事件、diff 和报告。
- 选型记录在 [ADR-0007](../adr/0007-首个执行器选pi.md)；失败则记录原因，不宣称执行器已接入。

本次不做：

- 不新增数据库迁移，不写 `agc_tasks`，不引入任务状态、轮次或租约。
- 不提交、不推送、不创建 PR/MR，不调用 GitHub 写接口。
- 不接 Agno 工作流，不做多轮修复、独立评审或发布。
- 不修改 magpie 的监听地址，不执行 `magpie lan on`，不读取 magpie 的密钥文件。

完成标准是：`--check-only` 能验证完整准备链路；完整验证能产出 `stopReason=stop`、非空 diff、完整报告，并且产物中没有已配置密钥、容器已删除。

## 设计思路

### 临时入口，不进入任务表

验证命令放在顶层 `pi probe`，不塞进 `tasks create/run`。原因是本次要验证执行器行为，不是定义任务状态机；如果先把 pi 写进 `agc_tasks`，失败时很难区分“执行器不可用”和“任务状态设计有问题”。probe 不创建任务、不领租约、不写数据库，产物只落 `.agc/probes/`，验证结束后可以整体删除。

### 复用已有执行能力

- `execution/workspace.py` 负责宿主机克隆、默认分支识别和任务分支创建。本次提取 `prepare_checkout`，让任务和 probe 共用同一套凭据、路径检查和 askpass 清理。
- `execution/container.py` 负责 Docker 生命周期。本次增加挂载、环境变量名称和直接 argv 执行，避免把 prompt 或密钥拼进 shell 命令。
- `execution/process.py` 负责子进程超时、输出收集和敏感值替换。本次增加 stdout/stderr 分别重定向，避免 pi 的 JSONL 事件与诊断输出混在一起。
- `db/issue_store.py` 增加只读 `get_issue`，按仓库全名和 issue 编号读取快照。

probe 自身只保留两个模块：`execution/pi.py` 放配置生成、prompt、事件解析和 diff 等纯函数；`services/pi_probe.py` 负责一次验证的顺序和收尾。纯函数便于测试，编排保持局部，便于以后删除。

### 配置放在部署配置中

pi 的网关地址和 key 通过 `.env` 提供，不写进代码、测试或文档示例的真实值：

| 变量 | 作用 | 默认值 |
|---|---|---|
| `AGC_PI_BASE_URL` | 容器内可达的 OpenAI 兼容地址 | 无，必须配置 |
| `AGC_PI_PROVIDER` | pi 的 provider 名称 | `magpie` |
| `AGC_PI_MODEL` | 模型 ID | `opencode-go/deepseek-v4.1-flash` |
| `AGC_PI_IMAGE` | 验证镜像 | `agc-pi:1.7.0` |
| `AGC_PI_TIMEOUT_SECONDS` | pi 墙钟超时 | `1800` |
| `AGC_PI_THINKING` | pi thinking 级别 | `high` |
| `AGC_PI_API_KEY` | 网关要求鉴权时使用 | 空 |

`AGC_PI_BASE_URL` 必须是 http/https 地址，禁止 userinfo、查询参数、片段和容器自身的回环地址。`AGC_PI_API_KEY` 使用 `SecretStr`，加入运行日志脱敏列表；为空时生成的模型配置写显式占位值，连通性检查返回 401/403 时停止并提示填写。

真实上游 key 留在 magpie。容器只拿到 `AGC_PI_API_KEY` 对应的网关 key，并且只通过环境变量名称注入，不出现在 `docker run`/`docker exec` 的参数、日志或报告里。

### 镜像

使用已有 `node:22-bookworm`（Node 22.23.5，满足 pi 要求），补 `ripgrep` 和 `fd-find`，安装 `@earendil-works/pi-coding-agent@1.7.0`。本次不安装 pnpm/corepack，prompt 明确要求不安装依赖、不运行完整测试，只验证“读取代码并做一个最小修改”。

### pi 的运行边界

pi 在容器内以 `-p --mode json` 运行，工作目录为 `/workspace`。prompt 通过只读文件 `@/agc/prompt.md` 传入，issue 正文不进入命令行。模型配置只包含 provider、base URL、模型元数据和一个环境变量引用；不挂载宿主机的 `~/.pi/agent`、MCP、扩展、skills 或 magpie 密钥文件。

pi 禁用仓库 `AGENTS.md`/`CLAUDE.md`（`--no-context-files`）、项目 `.pi` 资源（`--no-approve`）、MCP、扩展、skills、prompt templates 和主题。工具保留 `read`、`bash`、`edit`、`write`、`grep`、`find`、`ls`，因为 coding agent 需要读取和局部检查；容器内没有 GitHub token、数据库凭据或宿主机目录。

## 整体数据流

```mermaid
flowchart LR
    DB[(agc_issues<br/>issue 快照)] --> Probe[services/pi_probe.py]
    Probe --> Prompt[prompt.md]
    Probe --> Models[pi-agent/models.json]
    Probe --> Clone[prepare_checkout<br/>.agc/probes/&lt;id&gt;/repo]
    Clone --> Container[TaskContainer<br/>agc-pi:1.7.0]
    Prompt -.只读挂载.-> Container
    Models -.可写挂载.-> Container
    Container --> Pi[pi -p --mode json]
    Pi --> Gateway[magpie<br/>host.docker.internal:3425/v1]
    Pi --> Events[artifacts/pi-events.jsonl]
    Pi --> Stderr[artifacts/pi-stderr.log]
    Container --> Diff[git diff base_sha]
    Events --> Report[report.json]
    Stderr --> Report
    Diff --> Report
```

文字说明：

1. probe 从 `agc_issues` 读取 issue 标题和正文，生成 prompt；同时生成只含一个 provider 和模型条目的 `models.json`。
2. 宿主机用现有 GitHub 凭据克隆默认分支，读取基线 SHA，切出 `agc/probe-<id>` 分支；Git 凭据不进入容器。
3. 容器挂载工作区、prompt 文件和生成的 agent 目录，先检查工具版本，再请求一次 `<base>/models` 验证网关可达。
4. 预检通过后，容器内运行 pi。stdout 写入 `pi-events.jsonl`，stderr 写入 `pi-stderr.log`。
5. pi 结束后立即删除容器，冻结工作区；宿主机收集 `git status`、`git diff <base_sha>` 和 untracked 文件，生成 patch。
6. probe 解析 JSONL，汇总 stopReason、usage、工具调用和错误；扫描产物中的已配置密钥；最后写 `report.json`。

## 文件目录与职责

新增：

| 路径 | 作用 |
|---|---|
| `docs/plans/pi 执行器验证.md` | 本方案 |
| `src/agent_git_closure/execution/pi.py` | 生成模型配置和 prompt、构造 pi 参数、解析 JSONL、收集 diff |
| `src/agent_git_closure/services/pi_probe.py` | 一次验证的编排、预检、容器调用、报告和收尾 |
| `docker/pi.Dockerfile` | `node:22-bookworm` + `ripgrep` + `fd-find` + pi 1.7.0 |
| `tests/test_pi.py` | 配置生成、prompt、事件解析、diff 和脱敏测试 |
| `tests/test_pi_probe.py` | probe 编排、check-only、超时、无改动和容器清理测试 |

修改：

| 路径 | 改动 |
|---|---|
| `src/agent_git_closure/app/settings.py` | 增加 `AGC_PI_*`、URL 校验和统一密钥列表 |
| `src/agent_git_closure/app/logging.py` | 使用统一密钥列表，纳入 pi key |
| `src/agent_git_closure/app/cli.py` | 增加 `pi probe` 参数、分发和退出码 |
| `src/agent_git_closure/execution/process.py` | 支持 stdout/stderr 分别重定向 |
| `src/agent_git_closure/execution/workspace.py` | 提取 `prepare_checkout`，任务与 probe 共用 |
| `src/agent_git_closure/execution/container.py` | 增加挂载、环境变量名称、直接 argv 执行和通用清理 |
| `src/agent_git_closure/db/issue_store.py` | 增加只读 `get_issue` |
| `.env.example` | 增加 `AGC_PI_*` 占位和说明 |
| 测试与文档 | 补充容器、工作区、脱敏、issue 读取断言；同步目录、日志、任务闭环和规划入口 |

依赖方向保持单向：CLI → 服务 → 存储/执行。`execution/pi.py` 不依赖数据库或 CLI，`services/pi_probe.py` 负责把 issue、工作区、容器和报告串起来。

## 执行顺序

1. 校验仓库格式、issue 编号、probe id、镜像名称和超时；配置错误在 CLI 或服务入口直接报错，不创建目录。
2. 读取 issue 快照。仓库或 issue 不存在时停止，不克隆、不启动容器。
3. 创建 `.agc/probes/<probe_id>/`，写 `prompt.md` 和 `pi-agent/models.json`。目录已存在时拒绝覆盖。
4. 检查镜像是否存在，记录 image id；不存在时提示先构建，不隐式拉取。
5. 在宿主机克隆默认分支，读取 `base_branch` 和 `base_sha`，创建 `agc/probe-<id>` 分支。Git 凭据只在本步骤使用，askpass 用完删除。
6. 清理同 probe id 的遗留容器，启动验证容器。挂载工作区、prompt 和 agent 目录，注入工具需要的非敏感环境和可选网关 key。
7. 预检 `node`、`pi`、`rg`、`fdfind`、`timeout` 版本；在容器内请求一次 `<base>/models`，只判断可达和鉴权状态，不调用模型。
8. `--check-only` 到此结束，删除容器，写 `checked` 报告。完整模式继续。
9. 在容器内用 `timeout -s TERM -k 10` 包裹 pi，JSONL 事件写 stdout 文件，诊断写 stderr 文件。宿主子进程超时比容器超时多预留缓冲，只作为 Docker 客户端挂死的兜底。
10. 无论成功、失败、超时还是取消，`finally` 中立即 `docker rm -f`，先冻结工作区，再收集 diff 和解析事件。
11. 扫描产物中的已配置密钥，命中就原地替换并标记失败；写 `report.json`，由 CLI 输出 JSON 并按状态设置退出码。

事务边界：probe 不写数据库，没有事务；克隆、容器和模型调用都在数据库之外。外部写操作只有本地文件和容器，不触碰远端仓库。

## 边界与失败处理

| 情况 | 处理 |
|---|---|
| 参数或配置错误 | 退出 2，不创建 probe 目录 |
| issue 未同步或快照缺失 | 退出 1，不克隆、不启动容器 |
| probe 目录已存在 | 拒绝覆盖，提示换 `--probe-id` |
| Docker 不可用 | 预检失败，退出 1 |
| 镜像不存在 | 提示先构建 `agc-pi:1.7.0`，不隐式 pull |
| pi 版本不是 1.7.0 | 预检失败，记录实际版本 |
| 缺少 rg/fdfind/timeout | 预检失败，列出缺失工具 |
| 克隆失败或超时 | 验证失败，保存脱敏后的输出尾部 |
| 容器启动失败 | 验证失败，仍尝试删除残留容器 |
| 网关拒绝连接或 DNS 失败 | 预检失败，提示检查 `host.docker.internal`；不修改 magpie 监听 |
| 网关返回 401/403 | 预检失败，提示在 `.env` 填写 `AGC_PI_API_KEY` |
| 网关返回 404 | 预检失败，提示检查 base URL 的 `/v1` 路径 |
| pi 容器内超时 | 标记 `timed_out`，删除容器，保留部分事件和 patch |
| 宿主 Docker 客户端超时 | 标记 `timed_out`，立即删除容器 |
| JSONL 解析错误 | 标记失败，只记录行号，不记录原始行内容 |
| `stopReason=error`/`length`/`aborted` | 标记失败，保存脱敏后的错误信息 |
| 缺少 `agent_settled`、缺少 `aborted` 状态或 `aborted=true` | 标记失败，不把退出码 0 当成完成 |
| pi 正常结束但没有 diff | 标记 `no_changes`，退出 1 |
| 产物命中已配置密钥 | 原地替换为 `[已隐藏]`，标记失败并提示轮换 |
| Ctrl+C | 删除容器，写 `cancelled` 报告，退出 130 |
| 容器清理失败 | 记录警告，不覆盖验证结果 |

不自动重试模型请求。镜像构建失败、网关不可达或鉴权失败时保留已有产物，由操作者修复环境后重新运行新的 probe。

## 数据与兼容

- 不新增迁移，不修改 `agc_tasks`、`agc_issues` 或现有状态约束；`pi probe` 只读 issue 快照。
- 新增 `AGC_PI_*` 配置都有默认值或允许为空，现有 `doctor`、`issues`、`tasks` 命令不要求这些配置。
- `.env` 继续被 `.gitignore` 忽略；`.env.example` 只写占位和说明，不写真实地址凭据。
- `.agc/probes/` 与 `.agc/tasks/` 同属本地运行产物，已被 `.gitignore` 忽略。
- 现有 `tasks create/run` 的行为和报告结构不变；probe 不写任务记录，也不改变任务列表。
- 正式开发阶段复用本页验证过的镜像、预检、事件解析和 diff 收集，见 [三角色执行方案](三角色执行方案.md)；本页只描述 `pi probe` 这个独立入口，不把最小验证写成正式任务链路已经端到端可用。选型理由和已知边界见 [ADR-0007](../adr/0007-首个执行器选pi.md)。

## 验证方式

自动化：

- 配置测试覆盖 URL 回环/凭据/查询拒绝、空 key、密钥列表和日志脱敏。
- 进程测试覆盖 stdout/stderr 分别重定向和超时保留部分输出。
- 工作区测试覆盖指定目录/分支、越界路径拒绝和 askpass 清理。
- 容器测试覆盖挂载、env 名称不出现在 argv 值中、容器内 `timeout` 包裹和宿主超时。
- 纯函数测试覆盖模型配置不含明文 key、prompt 分隔符、JSONL 成功/错误/中止/缺 `agent_settled`/缺 `aborted`/usage 汇总，以及工作区改动、untracked 和 pi 自行 commit 的 diff。
- 编排测试用替身覆盖 check-only 不跑 pi、argv 无密钥、超时、无改动、密钥泄漏脱敏、先关容器再收集 diff。
- 数据库测试覆盖 `get_issue` 返回快照和缺失报错。

真实环境验证：

1. 构建 `agc-pi:1.7.0`，确认 pi 1.7.0、Node >=22.19、rg、fdfind、timeout 可用。
2. 执行 `pi probe --check-only`，确认 issue 读取、克隆、容器启动、工具版本和网关连通性；若返回 401，填写 `AGC_PI_API_KEY` 后重试。
3. 执行一次完整 probe，核对 `report.json` 的 `stopReason=stop`、`agent_settled.aborted=false`、退出码 0、`diff.changed=true`。
4. 人工审查 `changes.patch`，确认修改与 issue 相关，没有删除测试、增加 skip 或改动无关文件。
5. 扫描产物和报告，确认没有已配置密钥；确认 `docker ps -a --filter label=agc.managed=true` 没有本次容器残留。

真实环境需要可用的 Docker、GitHub 读权限、已同步的 issue 快照和可访问的 magpie 网关。模型请求会产生费用；本次只运行一次，不自动重试。验证不提交、不推送、不创建 PR/MR，也不修改真实业务数据。
