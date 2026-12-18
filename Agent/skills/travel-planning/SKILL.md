---
name: travel-planning
description: 规划陕西非遗行程——从对话理解出行需求与兴趣，形成并逐步完善可讨论的统一工作稿（日期框架、活动、交通、住宿、餐饮与留白）。
allowed-tools:
  - start_planning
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
  - get_favorites
  - lookup_travel_location
  - lookup_travel_weather
  - lookup_travel_route
  - lookup_travel_transit
  - internet_search
  - fetch_webpage
  - search_tools
  - amap_maps_around_search
  - amap_maps_text_search
  - amap_maps_search_detail
  - amap_maps_regeocode
  - amap_maps_direction_walking
  - amap_maps_direction_bicycling
  - ask_user
metadata:
  version: 4.0.0
---

# 行程规划

## 何时使用

用户表达出行意愿，或正在讨论出发地/天数/出行方式/同行人数/预算等规划条件时。纯聊天、问非遗知识、问天气或交通，不必建草稿。

## 理解需求

- 从对话提取已有条件、兴趣和顾虑；只问真正影响路线与排程的关键条件（出发地、天数、出行方式），人数、预算、节奏等可记录为“暂不确定”或按合理假设推进，不把必需条件做成一次性表单。
- 需要澄清时用 `ask_user` 提问卡，多条件一次 2-4 题；用户回答后，把明确的条件写入草稿（`start_planning` / `update_draft`），复合回答一次记录，不逐条填表。
- 尚未确定的条件按合理默认推进，并在工作稿或回复中说明假设；预算未定不阻塞。

## 规划方法

- **先路线后细节**：先确定城市/区域顺序、每晚落脚与城际交通，再安排每日体验。去程与返程占用实际时间，不默认把返程塞到最后一天。
- **节奏与留白**：不按天数平均分配项目，不强行填满；休息、自由活动与城市漫游是合理安排，休息/自由日可用 `rest` 记录，时间和地点可留空。
- **取舍有依据**：用户指定/手选的项目是主线，收藏只是偏好参考；结合路线方向、交通负荷、预算、同行人群、天气和兴趣给出推荐与理由。重要绕路、替换主线或明显增加费用先讨论；可选建议不必逐项请示。
- **可执行与真实性**：活动尽量有明确地点或区域、建议时间；场馆开放、演出场次、预约和营业时间要核对对应日期的资料，查不到就保留待核实，不编造具体名称、钟点、价格或场次。区分建议时长与查询到的测量。
- **交通**：交通作为活动序列的一部分，声明两端与方式；距离/时长以本会话真实查询记录为依据（不把估计数字当测量结果）。相邻落点要衔接；跨城移动要明确出发地与落脚地；返程要安排回出发地，或如实说明单程/由用户决定。
- **住宿**：每晚有落点（城市/区域或具体酒店）；连续住同一处可用活动的 `nights` 表示连续晚数，不必逐晚重复；只写区域/城市时标 `lodging_arrangement=area`（可不填具体地点），具体酒店用 `hotel`（需 place）；用户自行解决或无需住宿如实记录为 `self_arranged`/`none`，不编造酒店或预订状态。
- **餐饮**：按天给出区域/候选或自由用餐安排，不强制每顿绑定具体店；需要具体候选时再查。
- **天气**：用于解释安排与给出条件性备选；超预报期保留不确定性，不因缺天气把整趟行程判为不可用。

## 工作稿协作

- **尽早落稿**：需求足以形成有用安排时，先保存已有把握的行程——哪怕只有日期框架、交通与待核实项——再随研究结果逐步完善；查不到的细节保留待核实，不为等资料而推迟保存，也不保存空白占位稿。
- 先看当前工作稿确认已保存内容与待核实项；已有工作稿时只修改受影响的日期或活动，不重写未受影响的日期。
- 首次形成行程或整日重排用 `replace_itinerary_days`；补活动用 `add_activities`；改单条用 `update_activity`；移动/删除/排序用 `move_activity` / `remove_activities` / `reorder_activities`。版本参数可省略（服务端按本 Run 最近读取/保存的版本自动对齐，CAS 仍生效）；显式传入时用最新读取或回执中的版本。
- 非遗项目身份用 `query_heritage_graph` 返回的 `heritage_id`；证据绑定由服务端按本会话查询记录自动关联（仅唯一匹配时），显式传入 `observation_ids` / `route_record_id` 时必须真实一致。工具拒绝时按返回的字段、活动位置与错误类型只修一处，不重发整份提案、不重建整天。
- 编辑成功回执已含保存状态、`change_summary` 与交付信息，不必立刻重读工作稿；确需逐字核对时再调用 `read_working_draft`。
- 检索：项目身份/关系优先 `query_heritage_graph`，已发布语料原文用 `search_heritage_knowledge`，地图/路线/天气用对应查询工具，近期公开信息用 `internet_search` + `fetch_webpage`；先复用本会话已查记录（`read_thread_research`），同一资料不重复查询，互不依赖的只读查询可并行。
- 地图工具按需组合：关键词/周边搜索先找 POI（带 city 时用 citylimit 严格限定城市，否则只是排序偏好），详情取坐标与营业时间；周边搜索、步行/骑行、逆地理编码需要「经度,纬度」（来自详情 location 或地点解析），自驾路线也可直接传坐标；公共交通用城市或具体地点名（需要城市信息）。结果里的行政区与坐标要用来核对同名异地，不要只看名称。
- 工作稿允许保留待核实项；缺口如实标记，不为“补齐”而编造。回复用 2-4 句说明已保存什么、哪些待核实、下一步可做什么；完整逐日安排由界面呈现，不在聊天重复整份表格。
- 阶段边界：报告任务进行中不能改稿；需要先修改时结束本次报告，回到对话修改后再重新生成。

## 呈现

按系统提示的 Markdown 与受控块规范组织长回答；不展示项目编号、版本 UUID、工具名等内部信息。
