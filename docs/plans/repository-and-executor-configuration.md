# 多仓库与执行器配置规划

## 范围与配置职责

本页定义目标配置结构，帮助维护者登记多个 GitHub/GitLab 仓库，并按仓库选择容器环境、开发执行器、触发策略和测试要求。以下 YAML 是待实现的设计示意，当前程序尚无对应配置加载器；现有 `.env` 仅用于 README 中的 Agent 示例。

配置由服务管理员维护，放在服务端受控位置。Issue、webhook 正文和 coding agent 修改的仓库文件不能覆盖执行器、凭据或权限设置。仓库内的测试配置可作为输入，但启用前需经过可信配置或维护者确认。

## 继承与覆盖

配置解析时生成每个仓库的完整配置，并在任务创建时保存不含凭据明文的快照。

1. 应用内置默认值提供基础约束，包括容器执行和有限预算。
2. `defaults` 定义管理员选择的默认执行器、触发方式、容器选项和预算。
3. `repositories` 中的同名字段覆盖默认值；未填写字段继承。

映射按字段合并，标量和列表整体替换，不隐式拼接参数或测试命令。字段是否允许为空由 schema 定义，不将 `null` 自动解释为删除。每个仓库必须明确登记平台实例、仓库标识、基线分支及自己的验证命令；这些身份和验收字段不从其他仓库继承。

引用的执行器不存在、配置字段未知、缺少必需命令、凭据引用不可解析或镜像不满足工具要求时，应在配置校验或环境准备阶段明确报错。默认执行器不是故障回退工具：选定执行器不可用时不静默切换，容器启动失败时不改为宿主机执行。

## 配置示意

示例中两个仓库都继承全局规则：GitHub 仓库使用默认 pi，GitLab 仓库覆盖为 Codex CLI。模型、镜像和凭据引用仅作示意，实际值需要由维护者提供并验证。Webhook 的公网地址、服务部署与回调注册在事件接入阶段另行确定。

```yaml
version: 1

instances:
  github-cloud:
    provider: github
    url: https://github.com
    read_credential_ref: github-read
    publish_credential_ref: github-publish
    webhook_secret_ref: github-webhook-secret
  gitlab-internal:
    provider: gitlab
    url: https://gitlab.example.com
    read_credential_ref: gitlab-read
    publish_credential_ref: gitlab-publish
    webhook_secret_ref: gitlab-webhook-secret

executors:
  pi-default:
    adapter: pi
    model: "<pi 可用的模型标识>"
    credential_ref: pi-model
  codex-default:
    adapter: codex
    model: "<Codex 可用的模型标识>"
    credential_ref: codex-model

# credential_ref / secret_ref 引用的服务端凭据不内联在配置中。
defaults:
  executor: pi-default
  triggers:
    mode: webhook
    events: [issue_created]
    required_labels: []
  container:
    runtime: docker
    network_policy: restricted
    memory_mb: 4096
    cpus: 2
  budget:
    max_rounds: 3
    timeout_seconds: 2700
  publish:
    draft: true

repositories:
  api-github:
    instance: github-cloud
    project: example/api
    base_branch: main
    container:
      image: "<含项目运行时和 pi 的已验证镜像摘要>"
    checks:
      install:
        - [uv, sync, --locked]
      reproduce:
        - [uv, run, pytest, tests/regression/test_issue_case.py]
      verify:
        - [uv, run, ruff, check, .]
        - [uv, run, pytest]

  worker-gitlab:
    instance: gitlab-internal
    project: engineering/worker
    base_branch: main
    executor: codex-default
    triggers:
      mode: polling
      poll_interval_seconds: 60
      required_labels: [agent-ready]
    container:
      image: "<含 Go 运行时和 Codex CLI 的已验证镜像摘要>"
    checks:
      install:
        - [go, mod, download]
      verify:
        - [go, test, ./...]
```

`issue_created` 是应用内部事件，不是两个平台共用的 webhook 原生事件名称。适配器负责映射创建事件并排除更新事件。`required_labels: []` 表示不按标签过滤，仍受已登记仓库和其他来源规则限制；需要人工准入的仓库应配置标签。

`checks` 中的命令以参数列表表达，默认不经过 Shell 展开。实际子进程还需处理工作目录、退出码、输出限制和超时。安装、复现和验证命令的具体内容取决于仓库；示例文件名不是系统自动生成的测试。

仓库可以配置固定复现命令，也可以在任务中由 Agent 提出复现步骤，经应用策略确认后在容器内执行。缺少固定 `reproduce` 字段不表示跳过复现阶段；如何判定未能复现见 [工作流与可靠性](workflow-and-reliability.md)。

## 平台实例与仓库身份

`instance` 选择平台类型与服务地址，`project` 用于首次解析仓库。注册后保存平台返回的稳定仓库 ID；配置别名、仓库显示路径和 issue URL 不能作为全局唯一身份。

任务唯一键包含平台实例、稳定仓库 ID 和 issue 本地编号。GitHub 与 GitLab、不同自托管实例，以及同平台不同仓库可以出现相同编号，必须保持隔离。URL 和克隆地址从已验证的实例与仓库元数据解析，不接受事件任意指定主机。

## 执行器配置档与适配器

执行器配置档描述 coding agent 类型、模型、认证引用和允许的选项。pi 可作为全局默认配置档的首批候选，仓库也可以覆盖为 Codex CLI、Claude Code 或其他已注册实现。是否成为默认实现取决于对应适配器验收，不表示当前已接入。

| 约定 | 要求 |
|---|---|
| 输入 | Issue 快照、验收条件、工作区、当前提交、复现与失败证据、预算 |
| 启动 | 在任务容器内非交互运行，明确工具版本、参数和环境变量 |
| 输出 | 统一状态、候选提交或工作树标识、日志路径、用量及错误分类 |
| 取消 | 可终止执行器和子进程，保留已完成修改及必要产物 |
| 会话恢复 | 记录提供方会话 ID；工具不支持续接时可按工作区与摘要重建上下文 |
| 完成判定 | 工具成功退出仅表示执行器完成，不能替代必需测试与独立评审 |
| 用量 | 区分 Agno 模型调用与 coding agent 用量；无法获取时明确标为未知 |

不同工具的模型标识、认证和会话格式不做强行统一。适配器对外提供共同结果，工具特有选项在各自的受控字段中定义；具体非交互参数和结构化输出协议在接入时按选定版本核实。

运行镜像需要与执行器配置档兼容。仓库覆盖执行器后，若继承镜像未包含对应工具，必须提供兼容镜像或在受控镜像构建流程中安装，不允许运行过程中任意修改宿主机环境。

## 容器、配置快照与并发

全局可以提供适用于相同技术栈的默认镜像，仓库可覆盖镜像、资源和网络策略。每个任务单独创建工作区、容器和依赖服务数据卷，同任务跨轮次可继续使用其专属数据；源码、测试数据库和执行器会话不跨任务共用。

任务记录保存最终配置的版本或摘要、执行器配置档、镜像摘要和工作区标识。管理员修改默认配置只影响新任务；恢复任务继续使用原快照，若引用资源不可用则挂起。需要改变执行器或环境时显式创建新执行记录，不能沿用已失效的测试与评审证据。

多仓库支持不要求起步时高并发。调度器同时考虑全局并发、每仓库并发及模型费用，某个仓库的队列或故障不应阻断其他仓库。清理按任务保留策略执行，挂起任务的证据与可恢复工作区不能因容器退出被自动删除。
