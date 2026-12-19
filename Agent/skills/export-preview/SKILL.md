---
name: export-preview
description: 将当前统一行程生成攻略并自动保存版本；主循环读取工作稿与研究，模型写完整解说，服务端渲染事实并保存。
allowed-tools:
  - begin_report_task
  - save_travel_report
  - read_working_draft
  - read_thread_research
  - query_heritage_graph
  - lookup_travel_route
  - lookup_travel_weather
  - lookup_travel_location
  - lookup_travel_transit
  - amap_maps_text_search
  - amap_maps_search_detail
  - amap_maps_around_search
  - internet_search
  - search_heritage_knowledge
  - search_tools
  - fetch_webpage
  - load_skill
metadata:
  version: 6.2.0
---

# 攻略生成与更新

用户明确要求攻略、报告或行程单，或点击报告卡时使用；仅查看已有报告不触发生成。

## 阶段边界

- 报告任务一旦激活（任务注记给出 `operation_id`），只读工作稿与研究记录、必要时只读补查，写解说并保存：不编辑工作稿、不重新排行程、不改冻结目标。
- 混合请求（先修改行程，再生成攻略）：先完成并成功保存工作稿修改，再在后续工具轮调用 `begin_report_task`；不要把编辑工具与 `begin_report_task` 放在同一工具批。`begin_report_task` 回执的 `run_facts` 给出本轮用户请求原文、已保存的修改与报告来源版本——保存前逐项对照，没落实的要求如实说明，不要把一次无关编辑当成全部要求已完成。
- 工作稿本身空缺或不可行时如实说明并结束本次报告，让用户回到对话修改后再重新生成。

## 流程

1. 读取当前工作稿，核对行程、时间、地点与已绑定的证据；需要定位某天/某项时以实际版本为准。
2. 调用 `begin_report_task` 声明 `purpose`（`draft` 意向建议 / `executable` 要落实核心安排）与 `core_requirements`（来自用户目标与需求快照；如第 N 天返回/某安排）。用户未指定版式时不传 `style`（默认专业手册）；明确说“旅行杂志风/杂志感”时传 `style=travel-magazine`。`begin_report_task` 成功后直接使用返回的 `operation_id`，不要重复声明或改写核心目标；工作稿来源变化时传 `supersedes_operation_id` 重新绑定（版本参数可省略，服务端按本 Run 最近读取/保存的版本对齐；显式传入需用当前版本），`purpose` 与核心目标不变。
3. 复用本会话研究记录：`read_thread_research(view="index")` 看目录，再按 `record_ids` 取所需内容；同一查询不重复读取。只补影响核心到访、交通与预约的缺口，不为逐项补齐反复检索。写作规范见 `references/report-writing-spec.md`。
   报告阶段允许为文化背景、实用建议做只读补查（文化项目资料、开放/预约/交通/天气等公开信息），但补查结果在正文引用时必须附来源与查询日期，不能改冻结的路线、预算、住宿、时间或行程安排；若补查与冻结安排冲突，正文明确写出冲突与来源，交用户决定是否回规划调整（核心冲突会使报告标为待确认）。本地图谱/知识库未覆盖某非遗项目或缺少关键信息（如项目编号、保护单位、文化背景/表演特点）时，主动用 `internet_search` + `fetch_webpage` 优先查 ihchina.cn、政府/文旅官方做一次权威核实，注明来源与查询日期，区分项目身份、保护单位与当天实际演出场次；核心体验/演出场次无法核实时，明确建议时间与不确定性，并给出有证据的可行替代或备选（同城/同片区同类项目、常设展陈、其他日期场次），不得虚构演出或把未核实场次写成已确认；铁路车次与时长以 12306/官方为准，不得把综合公交估算写成高铁车程；路线统计只引用已测量路段，不把部分里程/耗时写成全程合计；服务端标出的路线耗时/时间冲突必须如实转述并说明需要调整，不得写成已可直接执行。
4. 撰写完整 Markdown 解说，包含 `## 总览`、`### 第 1 天` 到 `### 第 N 天`、`## 住宿`、`## 预算`、`## 出发前清单`、`## 出发前确认`。逐日的具体时间、地点、交通与开放冲突由服务端按工作稿事实渲染：只解释现有安排，不新增/删除/调换活动或改写时间；只使用工作稿与研究记录中的事实，未知写“待核实”并说明，不编造店名、价格、场次、电话或链接。正文面向出行者：非遗资料尽量覆盖文化背景、艺术/工艺特点、现场欣赏要点、地域关联与体验建议；预算区分“你的预算口径”与“目前可估算的支出”，给出先订什么、预留多少与价格缺口；避免平台机制解释、内部词汇和重复免责声明。
5. 调用 `save_travel_report(operation_id, title, content)` 保存（生成后自动保存，不需要用户另点保存）。`title` 只写行程主题（目的地/天数/核心体验），不要附带“意向预览/最终攻略/已保存”等状态后缀；状态由 `assessment` 统一表达。`saved=true` 只表示版本已保存；`assessment=complete` 表示按本次 purpose 的核心要求完整交付（`draft` 是完整意向预览，`executable` 且 `complete` 才是可直接执行的最终攻略），`partial`/`needs_decision` 是待补齐/待确认预览，不能称为最终完成或可直接执行。失败时旧报告保留，不能宣称已生成。
6. 用户要求在报告中修改价格、时间、地点、交通、活动或顺序时，本阶段不能做：说明需要回到规划对话修改工作稿，等新版本保存后再生成；不要谎称已改好，也不要把调整后的时间写成既定安排。
