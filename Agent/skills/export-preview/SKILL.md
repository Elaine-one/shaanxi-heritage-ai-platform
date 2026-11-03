---
name: export-preview
description: 将当前统一行程生成攻略并自动保存版本；主循环完成研究和表达，依据真实保存结果交付。
allowed-tools:
  - begin_report_task
  - prepare_travel_report
  - read_working_draft
  - read_thread_research
  - search_tools
  - fetch_webpage
  - load_skill
metadata:
  version: 4.3.0
---

# 攻略生成与更新

用户要求攻略、报告或行程单时使用。查看已有报告只读取入口，不触发生成。

**阶段边界**：报告任务一旦激活（任务注记给出 operation_id），本阶段**只读工作稿与研究记录、写 notes、保存报告**——不编辑工作稿、不查地图/知识库、不改冻结目标。活动与事实由规划阶段形成；本阶段发现缺活动或事实不成立时，如实标注缺口并结束本次报告，告知用户回到对话修改后重新生成。

1. 读取当前需求版本和工作版本，确认工作稿至少有一个行程日与活动。工作稿为空且当前 Run **尚未激活**报告任务时，先按 `travel-planning` 形成工作稿，再回到本流程；已激活时不要调用编辑工具，按阶段边界处理。调用 `begin_report_task` 声明 draft（意向建议）或 executable（要落实核心安排）：核心要求必须来自当前用户目标与需求快照，不能因为查不到而降低用途或删掉用户要求；没有额外核心要求时显式传 `core_requirements=[]`。UI 卡片可能已预建操作但目标尚未形成，第一次声明会一次性形成并冻结目标。
2. 只补查影响本次交付的缺口。`read_working_draft` 里每个活动已带 `observation_ids`，直接按这些 record_id 引用即可；确实需要原文时用 `read_thread_research(record_ids=["<单条记录>"], view="fields", fields="introduction,features")` **对单条记录一次按字段取全文**（非遗查询的 summary 会给出 `projection.available_fields`；其他记录直接看返回字段名）；不要对多份记录循环分页、不要反复换关键词找同一批资料。**本阶段不刷新地图/天气/知识库事实**（工具面不含这些能力）：发现资料过期或与工作稿不符时，如实标注缺口并结束本次报告，由用户在对话中补充后再生成。`search_tools` 只发现能力，返回 schema 不等于已查到事实。联网搜索只提供线索，具体日期/场次须 `fetch_webpage` 读取原文；政府首页和 POI 不证明演出存在。已有资料足以提出意向安排时直接提交 notes，未知保留为具体缺口；用途要求落实的核心条件仍须证据支持或向用户说明取舍，不用扩大查询掩盖缺口。
3. 报告只引用工作稿现有活动，不新建或改写活动。活动的时间、地点、交通、非遗身份与观察记录由规划阶段写入（见 `travel-planning`）；本阶段只按活动 ID 引用，不另造一套文字时间表，也不把手选项目、默认值或建议说成用户决定。
4. 工作稿或需求在报告任务开始**前**有变化时，重新调用 `begin_report_task`，传最新 expected_revision_id / expected_draft_version、原 operation_id 作为 supersedes_operation_id。若 TaskContract 已给出 operation_id/goal.purpose，必须使用同一 purpose；直接复用冻结的 purpose/core_requirements，不重新措辞。重新绑定只更换来源，不能重置 Run 预算或审阅修正次数。版本冲突时读最新状态再绑定；字段拒绝按返回位置修正。
5. 首次提交表达前用 `load_skill(name="export-preview", resource="references/report-writing-spec.md")` 读取[撰写规格](references/report-writing-spec.md)，再提交 `prepare_travel_report(operation_id, notes)`。HTML 由模板渲染，notes 只解释现有事实；具体钟点由活动字段承载，insight/tips 不另写时间表。requirement_bindings 按冻结目标 core_index 对应实际 activity_id，core_evidence 引用本会话真实记录：天气/非遗身份用 proof=record 只给 record_id（系统按记录核验，不写 quote；核验结果仅供内部追溯，不会出现在用户正文）；知识性长文与演出/开放/票价用 proof=quote 逐字原文。没有证据就不伪造。
6. 审阅拒绝时，核对当前任务的 `repair_feedback`，按[撰写规格中的审阅纠错](references/report-writing-spec.md#审阅纠错)修正具体问题。剩余次数和诊断从报告操作恢复，不靠记忆重猜；诊断是校验线索，用户目标仍以冻结目标和原消息为准。
7. 以返回的 saved / assessment / content_url 为准。成功自动保存新版本；partial 明确“已保存，核心安排待核实”，needs_decision 指出具体取舍。失败保留旧报告，不能宣称已生成、要求另点保存或把反复输入“继续”当正常流程。

同一次请求的重试返回原操作；用户明确要求新的更新才创建新的请求。正文只向用户说明成果、重要缺口和可选动作，不展示工具名、技能、版本 UUID 或内部执行过程。
