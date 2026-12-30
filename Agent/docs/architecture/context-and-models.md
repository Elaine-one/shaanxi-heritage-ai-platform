# 模型上下文与工具调用

一次规划可能产生几十条搜索结果，但用户当前只想把第二天的出发时间推迟一小时。模型需要看到最新约束、对应的行程和仍然有效的路线证据。服务将长期保存的会话与每次发给模型的内容分开管理。

![上下文构建与管理图](../assets/diagrams/context/assembly.svg)

## 进入任务时准备哪些信息

首次执行、回答追问后继续执行和接管中断任务时，服务都会重新准备上下文。同一段执行期间复用这些基础信息。

- **最近对话**　按标识读取最近 8 条消息，并校验所属用户和会话。伪造或跨用户引用会被拒绝。
- **技能与偏好**　先提供技能名称和简介。读取长期记忆失败时，任务可以在没有偏好信息的情况下继续。
- **知识证据**　默认工作台由模型决定是否检索。启用预检索的策略将命中内容写入 `knowledge_evidence`。
- **行程状态**　补入尚缺的需求、当前修订和报告就绪情况。恢复任务时通过计划与修订标识定位此前保存的内容。

各来源分别限制长度。总量超限时，服务从低优先级开始省略内容，并记录截短或丢弃情况。优先级从高到低依次为系统指令、用户输入、技能目录、恢复信息、用户记忆、知识证据和最近对话。

## 每次调用前如何更新

1. 根据最新规划状态组织核心指令和日期提醒。生成报告时不再重复添加规划引导。
2. 读取会话记录和摘要，核对摘要哈希。不一致时返回 `CHECKPOINT_FAILURE`。
3. 汇总本次任务的决策、事实、失败、待办和约束。技能资料默认最多占用 8,000 tokens。
4. 按模型接口格式生成消息，仅附上当前有权调用且已发现的工具定义。

### 长对话与工具结果

`model_history` 默认按 24,000 字符裁剪，小窗口会进一步收紧。优先保留最近两轮工具调用、当前技能、研究事实（最多 12,000 字符）和最近一次完整的 `read_working_draft` 结果。较早的结果以摘要或引用替代，需要时可通过 `read_thread_research` 重读研究记录。

会话长度估计值或模型服务返回的输入用量超过阈值时，辅助模型生成摘要。用户目标和约束始终保留。摘要调用计入当前任务预算，服务通过 `context_status` 记录压缩结果。预算提醒、重复调用警告和收尾提示只对当前步骤生效。

## 工具发现与权限

![工具管理与执行机制图](../assets/diagrams/tools/tool-execution.svg)

模型通过 `search_tools` 查询参数，或通过 `load_skill` 读取[技能说明](../../skills/README.md)。成功发现的工具可以进入后续模型请求。执行器仍会核验任务权限，技能中列出的 `allowed-tools` 无法单独授予权限。

例如，加载 `travel-planning` 可以发现整日替换工具 `replace_itinerary_days`。只想移动一项活动时，可通过 `search_tools` 查找 `move_activity`，也可加载 `plan-revision`。报告阶段禁止编辑行程，即使在规划阶段已发现这些工具也不能调用。

已发现的工具随检查点保存。工具目录摘要 `catalog_hash` 变化时，原有记录失效，需要重新发现。

## 模型调用

进程环境优先于 `Agent/.env`。

- **连接**　主配置出现时 `LLM_PROVIDER`、`LLM_MODEL`、`LLM_API_KEY` 必填。已登记厂商的 `LLM_BASE_URL` 可省略，自定义/兼容通道需显式提供。

- **采样与长度**　`LLM_MAX_TOKENS=0` 表示不额外设定模型接口的固定输出上限。运行时根据剩余额度或报告任务限制确定本步正文预算，再计入推理预留。配置正数时，总输出还受该值限制。

  `LLM_TEMPERATURE`、`LLM_MAX_TOKENS`、`LLM_CONTEXT_WINDOW_TOKENS`

- **超时与重试**　传输层重试与退避。

  `LLM_TIMEOUT_SECONDS`、`LLM_MAX_RETRIES`、`LLM_RETRY_BACKOFF_SECONDS`、`LLM_RETRY_MAX_DELAY_SECONDS`

- **流式与思考**　`LLM_ENABLE_THINKING` 留空时不传给模型服务，填 `0` 或 `1` 时显式控制。`AGENT_STREAM_THINKING` 仅决定是否向客户端投影思考片段。

  `LLM_STREAMING`、`LLM_ENABLE_THINKING`、`LLM_REASONING_EFFORT`、`LLM_REASONING_RESERVE_TOKENS`、`AGENT_STREAM_THINKING`

- **降级与保护**　fallback 仅对不可用/超时类别启用。限流默认关闭（单进程令牌桶）。

  `LLM_FALLBACK_MODEL`、`AGENT_LLM_BREAKER_THRESHOLD`、`AGENT_LLM_BREAKER_RECOVERY_SECONDS`、`AGENT_MODEL_RATE_LIMIT_*`

**协议适配**　服务根据 `base_url` 是否以 `/responses` 结尾选择 Responses 传输或 OpenAI 兼容 Chat Completions 传输。适配器将流式片段合并为完整响应和工具调用。模型适配层只处理协议、流式、用量与错误分类，不决定工具是否执行。

### 错误与预算

- 供应方错误归为 9 类（不可用（含限流）、超时、鉴权失败、额度耗尽、请求拒绝、响应畸形、用量非法、工具调用非法、上下文超窗），最终映射为 `MODEL_PROVIDER_UNAVAILABLE` 或 `MODEL_PROVIDER_REJECTED`。
- 上下文超窗（`CONTEXT_OVERFLOW`）会触发一次强制压缩后重试。其他错误按类别重试或终止。
- 主模型与辅助调用（摘要、标题等）共用 Run 的 `ModelBudget`。每次调用发出 `model_usage` 事件，记录保留/结算/超限状态与逻辑调用标识。
- 同一规划段转入报告后共享 token 额度。阶段上限、工具轮数和收尾规则见[执行预算与终止条件](runtime.md#执行预算与终止条件)。
