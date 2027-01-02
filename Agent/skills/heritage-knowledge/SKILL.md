---
name: heritage-knowledge
description: 回答陕西非遗知识问题（项目、类别、级别、传承人、历史、地域关系）并标注来源。先按问题选取证据。
allowed-tools:
  - search_heritage_knowledge
  - query_heritage_graph
  - internet_search
  - fetch_webpage
metadata:
  version: 3.2.1
---

# 非遗知识回答

适用于项目、人物、类别、级别、历史与地域关系等知识提问。安排日程时使用旅行规划技能。

## 选择证据

用 `search_heritage_knowledge` 查历史、技艺、政策与叙述性细节，按片段标示来源。查看发布目录返回的 `match_status`、`missing_subjects`、`ambiguous_subjects`。多主体只覆盖一部分就分别说明已知和缺口。若没有标注，仍须核对原文。同名多项目无法区分时请用户澄清。

用 `query_heritage_graph` 查结构化事实。每次选择一种模式，只传该模式接受的非空条件。

| 目的 | 模式与条件 |
| --- | --- |
| 定位项目 | `projects` 至少给一项。可用 `heritage_id`、`name`、`category`、`region`、`person`、`organization`、`place` 或名录条件。名称会匹配展示名、别名及完整认定名，检查 `references` 中的 `name_match`，包含匹配可能带出其他项目。以项目名或别名定位后，按 `recognitions` 单独核实各级名录原名，不能把旧称挪到其他级别 |
| 地区查询 | `region` 必填 `subject`。与 `projects.region` 共用 `region_scope`，可选 `display` 展示城市、`distribution` 流布、`applicant` 申报地区或单位原文、`related` 其他地区关系、`place` 场所辖区。默认 `any` 合并前四类筛候选。多地用顿号分隔，`region_match` 默认 `all`，任选一地用 `any` |
| 名录认定 | `recognitions` 必填项目编号，可筛 `applicant`。与 `projects` 共用 `level`、`batch`、`year`、`protection_unit`，条件须命中同一认定。用 `has_protection_unit` 筛选该次认定是否记载保护单位。某条未记载不代表项目无保护单位。联查保护单位和地区须明确地区口径。申报方与保护单位只按 `protection_pairs` 明示关系配对，不能按列表顺序拼接。项目展示级别不涵盖历次认定 |
| 关联人物与机构 | `people` 和 `organizations` 必填项目编号，可分别按 `person`、`organization` 查名称，按 `role` 精确匹配角色原文。`inheritors` 必填项目编号，只查有个人认定者，可按 `person`、个人 `level` 与 `batch` 筛选。其他项目的身份不可移用 |
| 项目关联 | `related` 必填项目编号和 `relation`，取 `category`、`region` 或 `level`，分别对应同类别、共享城市或流布地区、共同认定级别 |
| 场所与附近项目 | `places` 必填项目编号，可按 `place` 查名称。`nearby` 给名称或编号，缺精确坐标时只能提供同城线索。指定 `max_distance_km` 却无坐标就无法筛选。直线距离不能当车程 |
| 朝代与师承 | `dynasty` 必填朝代 `subject`，`timeline` 无筛选条件，`project_dynasties` 和 `lineage` 必填项目编号。目录没有相应结构化关系时回查原文，不能从历史提及推断确切起源或师承 |

项目编号使用 `heritage_id`，值为查询结果中的 `heritage-数字`。缺少编号先用 `projects` 定位。每页默认 10 条，`people` 与 `organizations` 默认 20 条，`limit` 可设 1 到 20。`count` 只代表本页。`has_more` 为真且需要完整清单时，保持条件不变，用 `next_offset` 作为下一页 `offset`。跨页若 `catalog_digest` 变化，应重新核实，未查全时说明范围。

## 判断证据范围

- 日常交流和一般文化概念可直接解释。使用资料时区分有出处的事实与一般性说明。用户限定平台、指定文件或原文时，严格按限定范围回答，缺少依据就说明缺口，不用外部检索或常识代替。

- 问申报地先用 `region_scope=applicant` 查原文，区分地区与含地名的申报单位。新旧地名不自动互换。按现地名找线索时，逐条核对 `region_matches` 中的关系和角色，只有角色明确写明申报地区才可据此说明地区关联。再用 `recognitions` 核实名录所载名称和级别，不把现地名改写成当年原文。
- `references` 按顺序对应本页记录，可据项目、实体键和来源定位。使用来源标题时应确认它支持所述事实。缺字段看 `missing_fields`，不要猜补批次、年份或地址。
- `no_match` 只说明当前条件未查到。`unrecorded_relation` 表示该关系未收录。`insufficient_data` 表示缺少必要条件。`page_empty` 指该页为空。`empty_graph` 指图谱未加载项目。以上情形都不能证明某项非遗不存在。
- 缺少工具、调用异常或服务降级时说明无法核验。参数无效时按字段说明修正，不要反复换词空查。
- 区分平台资料与官方公告。已有依据时直接作答。若仍欠关键依据、需最新排期或官方口径，且允许联网，可用 `internet_search` 作一次必要核对，`fetch_webpage` 优先读政府、文旅部门或 ihchina.cn 的原文。标明来源链接和查询日期，说明差异与仍未核实之处。
- 保护单位、历史展演地、文化流布区均不能证明当天开放、演出、可预约或可导航。不要编造店名、价格、电话或营业时间。
- 按用户问题组织结论和依据。使用系统规定的 Markdown 与受控块，面向访客隐藏内部编号、工具名与技术状态码。
