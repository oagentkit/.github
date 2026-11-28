# oagentkit

> **O**pen **A**gent **K**it — 开源 · 易用 · Agent / LLM 编排工具链（Go）

**16 个独立发版的 Go 模块矩阵**，覆盖 Agent / LLM 编排全链路：模型客户端、MCP 工具池、
安全围栏、技能库、知识检索、提示词上下文、Agent 编排、进程运行时、DB 队列。
依赖严格自底向上、全矩阵无环；每仓独立 SemVer + 独立 CI，
**不被最慢的那个依赖拖住升级节奏**。

> **归属**：14 个模块仓在本 org；`goagent-kernel`（tier4 编排判据层）与
> `goagent-runtime`（tier5 装配层）在姊妹 org [yi-nology](https://github.com/yi-nology)
> 独立发版，同属本矩阵、同受矩阵门禁约束。

- 🌐 **官方站点**：**https://oagentkit.github.io/** —— 架构总览 · 16 个模块页 · 指南 · 坑速查
- 📦 **模块矩阵**（按 tier 自底向上；**层 = 依赖地板**）：

  <!-- oagentkit:generated:begin -->
  | tier | 模块 |
  |---|---|
  | 0 | [guardx](https://github.com/oagentkit/guardx) · [runtime](https://github.com/oagentkit/runtime) · [textx](https://github.com/oagentkit/textx) · [toolname](https://github.com/oagentkit/toolname) |
  | 1 | [promptx](https://github.com/oagentkit/promptx) |
  | 2 | [llm](https://github.com/oagentkit/llm) · [mcpkit](https://github.com/oagentkit/mcpkit) · [obs](https://github.com/oagentkit/obs) · [queue](https://github.com/oagentkit/queue) · [rag](https://github.com/oagentkit/rag) · [skillkit](https://github.com/oagentkit/skillkit) · [toolgate](https://github.com/oagentkit/toolgate) · [tools](https://github.com/oagentkit/tools) |
  | 3 | [agent](https://github.com/oagentkit/agent) |
  | 4 | [goagent-kernel](https://github.com/yi-nology/goagent-kernel) |
  | 5 | [goagent-runtime](https://github.com/yi-nology/goagent-runtime) |
<!-- oagentkit:generated:end -->

  上表逐仓对齐 [`matrix-tools/modules.json`](https://github.com/oagentkit/matrix-tools)（矩阵单一数据源），
  本仓 `scripts/verify_profile_tiers.py` 在 CI 里逐 tier 逐仓比对——**改分层请先改数据源**。

  - **层位判据**：tier0/1 不得有重量级第三方直接依赖（纯 stdlib / 第一方基座）；
    带 eino / mcp-go / milvus / 驱动的仓一律 tier2 起。
  - **分层不变量**：tier N 不得依赖 tier > N —— 由 matrix-tools 的
    `verify_import_direction.py` 读**真实 import 图**（`go list` 编译器视角，非手写声明）
    判定，已接线在 `Matrix local guards` job（push / PR / schedule 三触发）。
  - **看图**：[架构总览](https://oagentkit.github.io/guide/architecture.html) 有可交互的
    分层依赖图——悬停看直接依赖方/被依赖方，点击进模块页。

- 🧭 **按场景找模块**：

  | 我要做什么 | 用什么 |
  |---|---|
  | 模型调用 / 降级链 / 预算 / 成本 / 阶段路由 | [llm](https://github.com/oagentkit/llm) · [obs](https://github.com/oagentkit/obs) |
  | ReAct agent / 计划先行 / 反思 / 意图路由 / 多专家黑板 | [agent](https://github.com/oagentkit/agent) |
  | MCP 工具池 / 工具优先级与调度 / CLI agent·检索·git 沙箱 | [mcpkit](https://github.com/oagentkit/mcpkit) · [toolgate](https://github.com/oagentkit/toolgate) · [tools](https://github.com/oagentkit/tools) |
  | 安全围栏：注入防护 / 出口 SSRF / 凭据脱敏 / 许可判定 | [guardx](https://github.com/oagentkit/guardx) |
  | RAG 检索 / SKILL 技能装配 / system prompt 组装 | [rag](https://github.com/oagentkit/rag) · [skillkit](https://github.com/oagentkit/skillkit) · [promptx](https://github.com/oagentkit/promptx) |
  | 进程运行时：流式节控 / 事件总线 / 子进程出口 | [runtime](https://github.com/oagentkit/runtime) |
  | DB 即队列 / Postgres Lease 主备单活 | [queue](https://github.com/oagentkit/queue) |
  | 文本 / diff / 代码索引 / 会话压缩 / 工具名净化 | [textx](https://github.com/oagentkit/textx) · [toolname](https://github.com/oagentkit/toolname) |

  完整选型（含 import 拖累面、组合提示与红线）：站点[模块总览](https://oagentkit.github.io/modules/)
  与各模块页。

- 🚀 **快速开始**：

  ```bash
  go get github.com/oagentkit/llm@latest        # 模型客户端：降级链 / 预算 / 成本 / 阶段路由
  go get github.com/oagentkit/agent@latest      # Agent 编排：ReAct / 反思 / 路由 / 黑板
  go get github.com/oagentkit/mcpkit@latest     # MCP 工具池：客户端 / 目录 / 建连单飞
  go get github.com/oagentkit/guardx@latest     # 安全围栏：脱敏 / 出口 SSRF / 许可判定
  go get github.com/yi-nology/goagent-kernel@latest  # 多智能体编排内核（tier4）
  ```

  **不要引门面仓 [`oagentkit/agentkit`](https://github.com/oagentkit/agentkit)** —— 它已于
  v1.9.0 退役（48 个 re-export 转发包全部删除，旧 import 路径直接编译失败）；
  旧路径 → 上游真身的完整对照表见其 [README](https://github.com/oagentkit/agentkit/blob/main/README.md)。

- 🤖 **AI Agent 入口**：
  - 每个业务模块仓根目录都有 `AGENTS.md`（权威规范与硬红线，随 `modules.json` 生成）
  - 全矩阵 [llms.txt](https://oagentkit.github.io/llms.txt) ·
    机器可读 [versions.json](https://oagentkit.github.io/versions.json)
  - 基建仓（`.github` / `matrix-tools` / 门面 `agentkit` / 文档站）的规范见各自 README
- 🏗️ **基建**：
  - [.github](https://github.com/oagentkit/.github) —— org profile + **全 org 共享 CI 门禁**
    （规则本体一处维护，改一处全 org 生效）
  - [matrix-tools](https://github.com/oagentkit/matrix-tools) —— 版本矩阵生成 / 依赖方向审计 /
    import 改写 / 建仓 / 发版流水线；`modules.json` 是矩阵单一数据源
  - [oagentkit.github.io](https://github.com/oagentkit/oagentkit.github.io) —— 文档站源
- 📜 **沿革**：源自 agentkit 单仓（`git.enjoye.top/enjoydream/agentkit` v0.15.4），
  2026-10-17 按框架耦合度分层拆分为本矩阵；[门面仓](https://github.com/oagentkit/agentkit)
  （过渡期兼容层）已于 2026-11-13 v1.9.0 整仓退役，现为墓碑 + 迁移指引。

## 与 oekit 的关系

oagentkit 与 [oekit](https://github.com/oekit)（Open Easy Kit，Go 微服务工具链）是
**两套独立矩阵**，不是子品牌。oagentkit **依赖** oekit 的：

- `github.com/oekit/pkg` —— 微工具集（errors / stringx / encoding / mathx）
- `github.com/oekit/concurrency` —— goroutine 池 / 单飞 / 重试 / 令牌桶 / 滑动窗口 / 时间轮
- `github.com/oekit/logx` —— 日志门面

两者只共享 `o` / `kit` 两个元素。

## 治理与 CI

- **单仓质量**：全 org 共用一套 CI 门禁，规则本体在
  [.github](https://github.com/oagentkit/.github) 仓的 `.github/workflows/go-ci.yml`
  （`@main` 引用）。各模块仓的 `ci.yml` 只是薄调用层，**改门禁规则只改那一个仓，所有仓立即生效**。
  门禁：`go mod tidy -diff` / `gofmt` / `golangci-lint` / `go vet` / `go test -race` /
  覆盖率门禁 / govulncheck（非阻塞报告）。
- **跨仓矩阵不变量**：覆盖度（无幽灵包）/ 分层方向（真实 import 图）/ 布局 /
  文档与版本漂移，由 [matrix-tools](https://github.com/oagentkit/matrix-tools) 守卫脚本判定，
  `.github` 仓的 `matrix-docs` job 与 matrix-tools 的 `Matrix local guards` job 承接，
  均带每日定时重算（欠账修好后徽章自愈）。
- **进度大盘**：全仓 issue / PR 收在
  [Issue 大盘](https://github.com/orgs/oagentkit/projects/1)
  （Status × Kind × Module，公开实时；同步脚本读到空一律报错，不许静默通过）。

## 贡献

见 [CONTRIBUTING](https://github.com/oagentkit/.github/blob/main/CONTRIBUTING.md)；
各业务模块仓更细的工程红线见各自根目录的 `AGENTS.md`，
本仓（`.github`）见 [AGENTS.md](https://github.com/oagentkit/.github/blob/main/AGENTS.md)。

MIT License
