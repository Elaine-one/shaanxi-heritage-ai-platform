---
name: plan-revision
description: 基于最新不可变工作版本局部修改行程，保持用户主线、事实来源与既有报告。
allowed-tools:
  - update_draft
  - replace_itinerary_days
  - add_activities
  - update_activity
  - preview_timeline
  - apply_timeline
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
  - amap_maps_regeocode
  - amap_maps_direction_walking
  - amap_maps_direction_bicycling
  - internet_search
  - fetch_webpage
  - ask_user
initial-tools:
  - read_working_draft
  - update_draft
  - update_activity
  - preview_timeline
  - apply_timeline
  - ask_user
  - read_thread_research
metadata:
  version: 4.3.0
---

# 行程修订

需要其他操作时，从 discoverable 中选名称，用 `search_tools` 一次查询所需工具，多个名称用空格分隔。

跨多项联动改时，先读稿，用 `preview_timeline` 比较可行方案。传 day_index，slots 按该天原顺序逐项填，例 `[{"at":"09:15"},{"flex":true,"gap_before":5,"minutes":25},{}]`，第三项保留。可并行试算，单项最晚起点不能拼成任意组合。转场要显式留足，营业和场次需另核实。只有用户授权保存且方案满足条件，才把选中的 proposal_id 单独交给 `apply_timeline`，以实际写入回执为准。方案仅本轮最近八个有效，换版重读重算。

1. **先看当前工作稿**，确认用户要改哪一天、哪一项；只有条件变化时用 `update_draft` 记录，活动变化用编辑工具。只改受影响的部分，不重算或重写未受影响的日期。
2. **版本由服务端对齐**：`expected_revision_id` / `expected_draft_version` 可省略（服务端按本会话最近读取或保存的快照对齐，CAS 仍生效）；显式传入时取最新读取或上一次成功回执的值。改单条优先 `update_activity`（只传变化字段）；整日重排才用 `replace_itinerary_days`；新增合并 `add_activities`；删除/移动/排序用对应工具。
3. **失败按回执局部修正**：编辑失败不会修改当前工作版本；按回执核对位置与原因。分开提交会逐条校验，若相邻时刻相互依赖，用一次 `update_activity`，主活动传变化字段，其余同日活动在 `related_times` 中逐项填完整 activity_id 和新 start_time。位置链或多项内容联动用 `replace_itinerary_days` 原子替换受影响日，保留未改活动和证据。相似失败连续出现时换一种改法或如实告知用户。
4. **联动维护**：
   - 给出选项前就要验算。工作稿 `delivery.departure_windows` 中 `slack_minutes` 是原接驳可推迟的分钟数，负数表示须提前。先用 `previous_end` 加上出场、步行等时间核对能否赶到新活动，`gap_before_transfer_minutes` 为零表示原安排没有转场空档。即使改后续班次也要处理前段重叠。新活动可用时长最多为 `latest_leave` 减新开始时间再扣步行、等车等开销。原稿可行不代表改后可行。起点或方式变化、路线只定位到区域时，用完整地点或已查到的自驾 POI 坐标重新核实到站时间，与 `latest_arrival` 比较。无可靠依据时标明缺口和成立条件，不能把手填耗时或原稿描述当作证据。保留固定条件，必要时给出取消可选活动等可行退路。
   - 改交通端点或方式后旧路线测量失效：重新查询真实路线即可（服务端会按本会话唯一匹配的路线记录自动绑定）；显式传 `route_record_id` 时必须与两端、方式一致。交通必须显式写两端与方式，不能为绕过校验删空已知地点。
   - 非遗项目用真实 `heritage_id`，指定资料用 `observation_ids`。换地点后重新核对体验是否适用，以及相邻活动的起点衔接。
   - 住宿按夜次表达：具体酒店用 `lodging_arrangement=hotel`（需 place）；区域/城市用 `area`（可不填具体地点）；连住同处可写 `nights` 连续晚数；用户自理或夜间交通记 `self_arranged`/`none`，不编造酒店或预订状态。
   - 修改后核对必要的时间、位置与开放时间冲突；核心冲突先说明取舍或询问用户，可选项目提示可跳过。
5. **诚实说明变化**：保存状态以最后一次成功回执为准（`change_summary.since_run_start` 是请求开始到最终的差异）；成功回执之后不必立刻重读工作稿，确需核对时再 `read_working_draft`。回复分层说明：①用户目标哪些完成；②哪些修改已保存（按 `change_summary` 说清受影响的天/项）；③哪些失败或仍未完成。不要把“想改”说成“已改”，也不要把已保存说成未保存。
6. **报告关联**：用户要求更新攻略时读取 `export-preview` 另存新版本，只改工作稿不等于报告已更新；已形成报告目标后工作稿变化时，用 `begin_report_task` + `supersedes_operation_id` 重新绑定来源并保持 `purpose` 与核心目标不变。报告任务激活后不能改稿。
