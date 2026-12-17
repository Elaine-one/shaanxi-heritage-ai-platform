---
name: plan-revision
description: 基于最新不可变工作版本局部修改行程，保持用户主线、事实来源与既有报告。
allowed-tools:
  - update_draft
  - replace_itinerary_days
  - add_activities
  - update_activity
  - remove_activities
  - reorder_activities
  - move_activity
  - read_working_draft
  - read_thread_research
  - query_heritage_graph
  - search_heritage_knowledge
  - lookup_travel_location
  - lookup_travel_route
  - lookup_travel_weather
  - lookup_travel_transit
  - amap_maps_text_search
  - amap_maps_search_detail
  - amap_maps_around_search
  - internet_search
  - fetch_webpage
  - ask_user
metadata:
  version: 3.0.0
---

# 行程修订

**阶段边界**：若当前任务注记已有 `operation_id`（报告任务进行中），本技能只读——不要调用 `update_draft`/编辑工具；需要改稿时按 export-preview 的阶段边界结束本次报告，回到对话处理。

1. 先用 `read_working_draft` 读取实际版本，确认改哪天、哪个活动。条件变更用 `update_draft` 记录，活动变更用编辑工具（add_activities/update_activity 等）；不调用私有重算助手。
2. 以最新 expected_revision_id 和 expected_draft_version 提交。replace_itinerary_days 仅用于首次或整日重排；修正单条活动优先用 update 并只传变化字段，不要为改一处重建整天。编辑失败不会修改当前工作版本；成功返回新的 revision_id 和 `change_summary`（回执含交付状态与变化摘要，不含完整逐日正文；不要为确认保存立刻重读工作稿，需要完整最新正文时再调用 read_working_draft，同 Run 重复读取只返回紧凑不变说明，必要时用 force=true）。**同一轮多次提交时，保存状态以最后一次成功回执为准：成功一次即已保存，更早的失败不能否定其后的成功**（成功回执的 saved_statement 是权威表述）。**变化描述以 `change_summary.since_run_start` 为基准——它是用户请求开始时的工作稿与最终稿的差异；不要只引用最后一次提交的差异，也不要因为中间某次只差一点就概括成"只差一点、其余不变"**。最终回复必须分层说明，不能混为一谈：①用户目标是否全部完成；②哪些修改已保存（按最后成功回执的 change_summary 与 working_revision_id 逐条说明）；③哪些尝试失败、哪些内容仍未完成。对已保存内容与未完成内容使用不同措辞——不要把"想改"说成"已改"，也不要把已落稿说成"未保存"；不确定当前稿内容时先 read_working_draft 回读再下结论。同一响应对同一工作稿只提交一次，多个新增合并 add_many。查询得到的非遗项目必须把对应 `query_heritage_graph` 的 `research_record_status.record_id` 填入 `observation_ids`；工具拒绝时按返回的活动位置/记录 ID 补齐，不要只改名称或换用其他项目记录。
3. 调整交通两端或方式后旧测量失效；重新查询真实路线并绑定新的 route_record_id，且把同一条记录同时写入该交通活动的 observation_ids。`lookup_travel_route` 只接受 `self_driving`/`public_transport`；对应活动 mode 写 `driving`/`public_transit`。步行/骑行/铁路/航班不绑定路线测量，但必须显式写两端与方式。相邻地点变化必须有显式交通；行政区/城市名不是具体活动地点，不能替代 POI 的 place_id/name。返程按用户实际选择的日期安排，允许返程后留一天休息。已形成报告目标后，编辑产生新工作版本时用 `begin_report_task` + supersedes_operation_id 重绑定，purpose/core_requirements 不变。住宿按夜次可选用 `lodging_arrangement` 标明具体酒店/住宿区域/自行安排（self_arranged）/无需住宿（none）；用户明确自理住宿或夜间交通时如实写入，不编造酒店或预订状态。修订阶段沿用 `read_thread_research` 复用本会话已有资料，缺口再按需补查地图/RAG/互联网；历史研究记录只作背景，不把未引用记录当作当前安排。
4. 需求更新后要按最新条件校验并提交新工作版本，不能沿用旧需求绑定。手选项目不得偷偷删替；重大绕路、主线替换或费用变化先讨论。
5. 只说明变化及其影响。已保存报告正文和历史工作版本保持可找回。用户要更新攻略时按 export-preview 生成新的保存版本；只编辑行程不能宣称报告也已更新。

查询资料只提供事实或建议，不代表已修改安排。未明确地点或场次时保留缺口，不编造坐标、时长、营业和预约。
