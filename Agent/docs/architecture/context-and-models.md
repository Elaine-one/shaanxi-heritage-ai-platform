# 上下文装配与模型调用

[架构总览](overview.md) · [执行循环](runtime.md) · [持久化与状态](persistence.md) · [Agent 说明](../../README.md)

模型每一步看到的内容不是把全部历史直接拼接，而是由「执行段静态绑定 → 优先级装配 → 每步动态投影 → 供应方最终格式」四层组成。本文按这条链路说明各层职责、可配置项与模型调用的错误边界。

## 装配链路

```mermaid
flowchart TB
    accTitle: 模型请求的四层上下文装配
    accDescr: 每次进入执行循环（首次执行、resume 或 recover）时重新装配最近转录、技能目录、用户记忆、知识检索证据与计划指针，经规划感知包装与优先级装配器裁剪；每个模型步再依次经规划状态、会话压缩、Run 内历史与技能资产、供应方格式四层投影，最终形成一次模型请求。
    subgraph bind["1. 执行段静态绑定 · 首次执行/恢复时重建"]
        direction LR
        transcript["最近的转录消息引用"]
        skills1["技能目录（L1）"]
        memory["用户长期记忆"]
        knowledge["知识检索证据<br/>策略可选开启"]
        planref["计划与版本引用"]
    end
    subgraph assemble["2. 优先级装配 · context"]
        guidance["PlanningAwareContextAssembler<br/>包装内层并注入规划引导"]
        priority["PriorityContextAssembler<br/>按优先级裁剪与预算降级"]
    end
    subgraph step["3. 每步动态投影 · 模型包装链"]
        direction LR
        planning["PlanningStateModel<br/>步骤上下文 · 历史投影"] --> conversation["ConversationContextModel<br/>会话摘要与历史压缩"] --> runctx["RunContextManager<br/>Run 内摘要 · 技能资产"] --> provider["ProviderRuntimeModel<br/>system 分段 · 临时注记 · 工具 schema"]
    end
    bind --> guidance -->|调用内层| priority --> step --> request["单次模型请求"]
```

### 1. 执行段静态绑定

[context_binding.py](../../runtime/session/context_binding.py) 在每次进入执行循环（首次执行、resume、recover）时重新准备绑定信息；同一步内保持不变：

- **最近转录**：取最近 8 条消息的引用（`CONTEXT_WINDOW_MESSAGES=8`），正文在装配时按消息标识从转录读取，由 [OwnerBoundTranscriptResolver](../../context/transcript_resolver.py) 校验归属；跨用户或伪造引用直接失败。
- **技能目录**：只放入各技能 frontmatter 的 `name` 与 `description`（Level 1），完整正文由 `load_skill` 按需读取。
- **用户长期记忆**：从个性化存储读取；读取失败静默降级为无记忆，不阻断执行。
- **知识检索**：是否在 Run 入口预检索由 Profile 策略决定；默认工作台的 `default_workbench_policy()` 不强制检索，受限问答档 `heritage_qa_policy()` 才会启用（开发装配当前使用默认档）。检索命中以 `knowledge_evidence` 进入上下文。
- **优先级装配**：[PriorityContextAssembler](../../context/v1_context.py) 按 `system > user_input > skill_catalogue > recovery > user_memory > knowledge > transcript_window` 固定优先级放入初始上下文块；每个来源有独立截断上限，超出总预算时先丢弃低优先级来源并记录 `trimmed/dropped`。
- **规划引导**：组合根提供引导内容（需求缺口、工作稿状态、报告就绪情况），由 [PlanningAwareContextAssembler](../../context/planning_aware.py) 包装 `PriorityContextAssembler`，在其装配结果头部插入系统指令块。

### 2. 每步动态投影

每一步模型调用前，[ControlledLoop](../../runtime/loop/loop.py) 把已装配的上下文交给模型包装链，依次经过：

| 层 | 实现 | 作用 |
| --- | --- | --- |
| 规划状态层 | [planning_model.py](../../runtime/session/planning_model.py)、[step_context.py](../../context/step_context.py) | 用 `assemble_step` 组织稳定的核心指令、日期与规划提醒、执行历史投影；报告任务不重复注入规划引导 |
| 会话上下文层 | [conversation_context.py](../../runtime/session/conversation_context.py) | 以转录为历史真相源替换上下文中的转录块；超过窗口阈值时调用辅助模型生成会话摘要；校验摘要摘要值，不一致报 `CHECKPOINT_FAILURE` |
| Run 上下文层 | [run_context.py](../../runtime/execution/run_context.py) | 压缩 Run 内历史（决策、事实、失败、待办、用户约束）；维护技能资产区（默认预算 8000 tokens）；注入执行归档指针注记 |
| 供应方层 | [runtime_model.py](../../runtime/model_provider/runtime_model.py) | 把核心 system 放在首个系统消息，临时注记单独成消息，`user_input` 进入用户消息；工具 schema 只取自工具目录与当前允许集合的交集 |

**历史投影与省略**。[step_context.py](../../context/step_context.py) 在 `model_history` 超过预算（默认 24000 字符）时保留最近 2 个工具轮、钉住当前活跃技能正文、研究事实工作集（≤12000 字符）与最近一次完整 `read_working_draft` 视图；较早工具轮折叠为省略注，并给出 `read_thread_research(record_ids=...)` 等回读方式，省略注过多时合并为一条。

**临时注记**（不写入持久历史）：预算与收尾预留提示、循环警告、连续工具失败止损、无进展提醒、跨 Run 研究摘要、执行事实摘记（已保存成果、未消解失败、剩余时间）与保存窗口提示。

**会话压缩**由 [conversation_context.py](../../runtime/session/conversation_context.py) 驱动：估算值与供应方 settled prompt tokens 任一超过阈值时触发；辅助调用经 `BoundedAuxiliaryGateway` 计入当前 Run 预算；`goal` 与 `constraint` 不参与淘汰；结果写入 `conversation_summaries` / `conversation_summary_heads` 并发出 `context_status` 事件。压缩失败或降级均留痕，不静默丢弃用户目标。

### 3. 技能加载与工具晋升

[skill_loader.py](../../prompts/skill_loader.py) 按三级读取 `Agent/skills/`（说明见 [skills/README.md](../../skills/README.md)）：

1. **Level 1**：frontmatter 的 `name`、`description` 常驻目录，供模型选择技能。
2. **Level 2**：`load_skill` 返回 `SKILL.md` 正文，正文点名真实工具名。
3. **Level 3**：`references/`、`assets/` 中已登记资源按相对路径读取，路径不在清单内返回空，防止越界。

`allowed-tools` 只是技能元数据，不是权限闸门；真正的权限来自工具契约与当前允许集合。延迟披露的工具需先经 `search_tools` 或 `load_skill` 成功结果晋升，晋升记录随检查点持久化，工具目录变化（`catalog_hash`）时整体失效（[tool_promotion.py](../../runtime/middlewares/tool_promotion.py)）。

## 模型调用

模型配置由 [model_provider/config.py](../../runtime/model_provider/config.py) 统一读取，进程环境优先于 `Agent/.env`。主要配置键：

| 配置组 | 键 | 说明 |
| --- | --- | --- |
| 连接 | `LLM_PROVIDER`、`LLM_MODEL`、`LLM_API_KEY`；`LLM_BASE_URL` 可选 | 主配置出现时 `LLM_PROVIDER`、`LLM_MODEL`、`LLM_API_KEY` 必填；已登记厂商的 `LLM_BASE_URL` 可省略（默认地址在 [llm_defaults.py](../../core/llm_defaults.py)），自定义/兼容通道需显式提供 |
| 采样与长度 | `LLM_TEMPERATURE`、`LLM_MAX_TOKENS`、`LLM_CONTEXT_WINDOW_TOKENS` | `LLM_MAX_TOKENS=0` 时由内核按上下文窗口派生 |
| 超时与重试 | `LLM_TIMEOUT_SECONDS`、`LLM_MAX_RETRIES`、`LLM_RETRY_BACKOFF_SECONDS`、`LLM_RETRY_MAX_DELAY_SECONDS` | 传输层重试与退避 |
| 流式与思考 | `LLM_STREAMING`、`LLM_ENABLE_THINKING`、`LLM_REASONING_EFFORT`、`LLM_REASONING_RESERVE_TOKENS`、`AGENT_STREAM_THINKING` | `LLM_ENABLE_THINKING` 三态：留空不传、0/1 显式控制；`AGENT_STREAM_THINKING` 仅决定是否向客户端投影思考片段 |
| 降级与保护 | `LLM_FALLBACK_MODEL`、`AGENT_LLM_BREAKER_THRESHOLD`、`AGENT_LLM_BREAKER_RECOVERY_SECONDS`、`AGENT_MODEL_RATE_LIMIT_*` | fallback 仅对不可用/超时类别启用；限流默认关闭（单进程令牌桶） |

**协议适配**。[factory.py](../../runtime/model_provider/factory.py) 根据 `base_url` 是否以 `/responses` 结尾选择 Responses 传输或 OpenAI 兼容 Chat Completions 传输；流式片段在 [provider.py](../../runtime/model_provider/provider.py) 聚合成完整响应与工具调用。模型适配层只处理协议、流式、用量与错误分类，不决定工具是否执行。

**错误与预算**：

- 供应方错误归为 9 类（不可用（含限流）、超时、鉴权失败、额度耗尽、请求拒绝、响应畸形、用量非法、工具调用非法、上下文超窗），最终映射为 `MODEL_PROVIDER_UNAVAILABLE` 或 `MODEL_PROVIDER_REJECTED`（[failures.py](../../runtime/model_provider/failures.py)）。
- 上下文超窗（`CONTEXT_OVERFLOW`）会触发一次强制压缩后重试；其他错误按类别重试或终止。
- 主模型与辅助调用（摘要、标题等）共用 Run 的 `ModelBudget`；每次调用发出 `model_usage` 事件，记录保留/结算/超限状态与逻辑调用标识（[model_accounting.py](../../runtime/models/model_accounting.py)）。
- 报告阶段使用独立 TaskContract 预算（token、模型步数、工具轮数、墙钟与预留），与规划阶段分开结算（[report_task_policy.py](../../orchestration/report/report_task_policy.py)）。

## 相关源码

- 上下文：[context_binding.py](../../runtime/session/context_binding.py)、[conversation_context.py](../../runtime/session/conversation_context.py)、[run_context.py](../../runtime/execution/run_context.py)、[step_context.py](../../context/step_context.py)、[v1_context.py](../../context/v1_context.py)
- 执行内核：[loop.py](../../runtime/loop/loop.py)、[steps.py](../../runtime/loop/agent_kernel/steps.py)、[adapter.py](../../runtime/loop/agent_kernel/adapter.py)
- 模型：[config.py](../../runtime/model_provider/config.py)、[factory.py](../../runtime/model_provider/factory.py)、[runtime_model.py](../../runtime/model_provider/runtime_model.py)、[failures.py](../../runtime/model_provider/failures.py)
- 技能：[skill_loader.py](../../prompts/skill_loader.py)、[skill_tools.py](../../tools/skill_tools.py)
