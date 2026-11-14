# agent-git-closure

基于 Agno 构建的多仓库 issue 自动处理服务。终极愿景是通过配置管理多个 GitHub、GitLab 目标仓库，接收 issue 创建 webhook 或主动轮询，在隔离容器内完成问题复现、开发修复、测试和独立评审，并在满足验收条件后推送分支，创建 GitHub PR 或 GitLab MR。

当前提供 Python 包、配置读取、命令行入口和无工具的 Agno Agent 示例。多仓库配置、GitHub/GitLab 接入、容器执行、开发执行器、修复循环和自动发布仍处于规划阶段，具体设计见 [实施规划](docs/plans/README.md)。

## 目标能力

目标仓库通过统一配置登记平台实例、仓库标识、目标分支、触发条件和测试要求。服务接收 issue 创建事件后，持久化任务并交由 Agno 工作流调度；轮询可用于不方便接收 webhook 的本地部署，也可用于事件补偿。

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

## 手动运行 Agent 示例

复制配置示例，并在 `.env` 中填写自己的 `OPENAI_API_KEY`。进程环境变量优先于 `.env`；文件路径相对于命令的工作目录。模型需在所用账号中可用。

```bash
cp .env.example .env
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
```

依赖版本由 `uv.lock` 锁定。运行数据、凭据和虚拟环境不纳入版本控制。初始化阶段没有业务工作流测试；后续测试范围和验收条件见 [实施阶段](docs/plans/implementation-roadmap.md)。

## 文档

- [规划入口](docs/plans/README.md)：阅读顺序与当前范围。
- [架构规划](docs/plans/architecture.md)：多平台接入、Agno 编排、容器与执行器职责。
- [多仓库与执行器配置](docs/plans/repository-and-executor-configuration.md)：默认值、仓库覆盖、执行器适配及配置示意。
- [工作流与可靠性](docs/plans/workflow-and-reliability.md)：状态转换、测试与评审门禁、恢复和发布约束。
- [实施阶段](docs/plans/implementation-roadmap.md)：交付顺序、验收条件和待定事项。
