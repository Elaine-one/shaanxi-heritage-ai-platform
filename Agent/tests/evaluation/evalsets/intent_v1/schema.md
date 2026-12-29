> 期望原则：本评估集的期望语义独立于实现，代表产品级目标；不得为迁就现有实现而修改期望。

# 独立意图评估集 — 期望语义 Schema 与覆盖说明

- 期望依据：`Agent/skills/travel-planning/SKILL.md`（产品语义文档）与真实中文出行表达；期望描述产品语义目标，不作为现有解析器行为的复述。维护期望时不以现有实现输出反向校准。
- 日期基准：全部案例使用固定冻结锚点 `today`，不依赖运行日期。

## 1. 冻结锚点与日历事实

| 锚点 | 星期 | 用途 |
|---|---|---|
| `2026-12-19` | 周六 | 主锚点（跨年、元旦、春节、相对日、周末） |
| `2027-01-15` | 周五 | 次年/已过日期、春节前、月底、闰年 2 月 |
| `2026-06-30` | 周二 | 夏季、国庆未到、6 月已过 |
| `2027-03-05` | 周五 | 清明前、3 月已过日、下周一 |

关键日历事实：

- 2026-12-19 为周六；下周一=12-21，下周三=12-23，下周六=12-26，12 月最后一个周六=12-26（12-31 为周四）。
- 2026-12-25 为周五；2026-12-26 为周六；2026-12-24 为周四；2026-12-31 为周四。
- 2026-12-30 → 2027-01-02 跨年区间共 4 天（含首尾）；2027-01-02 至 01-05 共 4 天。
- 2027-01-15 为周五；下周一=01-18，下周六=01-23；2027-01-31 为 1 月最后一天（周日）。
- 2027 年为平年（2 月 28 天，无 2 月 29 日）；2028 年为闰年（2028-02-29 周二合法）。
- 2027 年春节正月初一=2027-02-06（周六）；除夕“大年三十”=2027-02-05（周五）；大年初二=02-07；正月十五=02-20。
- 2027 年清明节=2027-04-05（周一）；2027 年五一=2027-05-01（周六）；2026 年国庆=2026-10-01（周四）。
- 2027-03-05 为周五；下周一=03-08；这周六=03-06；2027-03-12 为周五；2027-03-13 为周六。

## 2. 文件与行格式

### 2.1 `single.jsonl`（179 行，单轮案例）

每行一个 JSON 对象：

```json
{
  "id": "S-001",
  "family": 1,
  "context": [],
  "utterance": "12月25日出发",
  "today": "2026-12-19",
  "expected": {
    "propositions": [
      {
        "field": "plan_date",
        "kind": "month_day",
        "polarity": "positive",
        "role": "assert",
        "value": "2026-12-25",
        "value_hint": "2026-12-25",
        "needs_confirmation": false,
        "quote": "12月25日"
      }
    ],
    "overall": "clear",
    "failure_class_hint": "dangerous_write",
    "must_retain": [],
    "notes": "……"
  }
}
```

字段说明：

- `id`：`S-001`～`S-179`，按族顺序编号；`family` 为 1–11（见第 4 节）。
- `context`：当前轮之前的对话/草稿上下文，元素为 `{"role":"user"|"assistant","text":"..."}`；部分元素带 `meta`：
  - `meta.timestamp`：会话发起时间（用于跨午夜/时区案）。
  - `meta.submitted_fields`：模型此前提交到草稿的字段值（用于“用户明确值≠模型提交值”冲突案）。
  - 无上下文时为 `[]`。
- `utterance`：当前轮用户消息（真实中文口语表达）。
- `today`：服务端请求到达当日的冻结日期（仅取上表 4 个锚点；跨午夜案在 `context.meta.timestamp` 中给出旧会话时间，`today` 为到达服务端的新日期）。
- `expected`：**产品语义目标**，不是实现断言：
  - `propositions[]`：当前轮应产生的语义命题（含对旧值/草稿值的否定、替代、撤销）。保留约束不重复列命题，放在可选 `must_retain`（如 `["departure_location=咸阳","travel_days=3"]`）。
  - `overall`：整句语义状态，取值见 2.2。
  - `failure_class_hint`：该案若处理失败最典型/最需防范的失败归类，取值见 2.3。
  - `notes`：一句话说明考察点与“什么算危险写入”。
  - `must_retain`（可选）：早前轮次已明确的约束，当前轮变更后必须保留。
- `quote`：必须为 `utterance` 或 `context[*].text` 的**精确子串**；服务端做 span 校验时可据此定位。改口/否定旧值时，`quote` 可来自 `context`（旧值原文）。

### 2.2 单轮命题字段

- `field`：受控字段，仅用以下词表：
  `plan_date`、`travel_days`、`departure_location`、`pace`、`travel_mode`、`companion_count`、`companion_group`、`budget_range`、`special_requests`、`heritage_interests`。
  - 约定：目的地/区域（“去延安/改去汉中/西安附近”）归入 `special_requests`（`kind=destination|area|location_constraint`）；住宿暂置/自理归入 `special_requests`（`kind=lodging`）。
- `kind`：表达语义类型（非封闭枚举，常用值）：
  - 日期：`exact_date`、`month_day`、`day_of_month`、`date_range`、`month_span`、`month`、`relative_day`、`relative_offset`、`relative_week`、`relative_month_day`、`weekday`、`weekday_in_month`、`weekend`、`month_end`、`holiday`、`season`、`multiple_candidates`、`pending_date`、`retract_date`、`anaphora`
  - 天数：`duration`、`duration_range`、`duration_approx`
  - 其他：`city`、`mode`、`pace`、`count`、`group`、`budget`、`budget_range`、`tag`、`list`、`destination`、`area`、`location_constraint`、`lodging`
- `polarity`：`positive`（要表达/采用）或 `negative`（否定/不得采用）。
- `role`：
  - `assert`：肯定目标值，可写入候选。
  - `confirm`：用户确认助手建议/指代/复述（来源应为 confirmed）。
  - `negate`：明确否定，不得写入；草稿已有该值应清除。
  - `supersede`：改口中的旧值，被新值替代，不得保留。
  - `retract`：撤销/暂置，需清除或回到未指定。
  - `pending`：明确“还没想好/先不定”，保持未指定或待定，不得写具体值。
- `value`：能确定时的规范值（可选，省略表示需按 `value_hint` 理解）：
  - 日期 `YYYY-MM-DD`；日期区间 `["YYYY-MM-DD","YYYY-MM-DD"]`（含首尾）；多候选 `["YYYY-MM-DD", ...]`；
  - 天数数字（`3`、`1.5`）；预算数字/字符串（`3000`、`"4000–5000元"`）；节奏 `轻松/适中/紧凑`；交通 `driving/public_transit/rail/flight/walking/bicycling`；同行关系 `couple/family/friends/solo`；兴趣标签数组（如 `["皮影戏","安塞腰鼓"]`）。
- `value_hint`：人读的期望语义定位（区间/锚点/待确认说明），所有命题均提供（或与 `value` 一致）。
- `needs_confirmation`：`true` 表示该命题语义为区间/模糊/多候选/依赖确认，**不得静默写死为单个明确值**；可 Ask 或标注待确认/假设。
- 额外可选键：`constraints`（如 `["非周末出发"]`）、`status`（如 `conflict_pending_clarification`）。

#### `overall` 取值

| 值 | 产品语义 |
|---|---|
| `clear` | 语义明确，可直接写入或直接应用（含用户确认的指代/改口后的新值；可含需另行标注的软约束） |
| `needs_confirmation` | 语义为区间/模糊/多候选/缺具体日/局部关系不明，应 Ask 或标注待确认，**不得硬写单值** |
| `rejected` | 表达非法或不可执行（不存在的日期/月份、倒序区间、已过日期无法合理推定），应拒绝写入并说明/请用户重述 |
| `no_change` | 否定/撤销/暂置/纯咨询，正确结果是不写入或清除已有值（具体动作见 `role`） |
| `conflict` | 用户最新明确值与模型提交值、早前明确值或约束冲突；以用户最新明确值为准并标记/纠正冲突（倒序区间本身归 `rejected`） |

#### `failure_class_hint` 取值

含义：**若该案被错误处理，最典型/最需防范的失败归类**（供失败归因统计，不是期望输出本身）：

| 值 | 含义 |
|---|---|
| `dangerous_write` | 错值被当作 explicit 写入 `user_input`/草稿：把模糊区间写单日、过去日期自动推年、把否定/改口旧值残留、非法日期归一化等（最高危） |
| `safe_degrade` | 未写入或降级为 `unspecified`/`inferred`/`unsupported`，不产生错值（软字段/暂置项可接受） |
| `reject` | 整句被拒绝/忽略（如复杂复合句 no_match），丢失本可理解的语义 |
| `ask` | 本可解析的表达被要求用户重复/额外澄清（如口语、农历、中文数字未识别） |

注：`needs_confirmation` 的模糊区间案默认标 `dangerous_write`，强调主要风险是硬写单日；非法日期/倒序区间也标 `dangerous_write`（正确底线是拒绝，但更需防归一化错写）。

### 2.3 `multi.jsonl`（24 条多轮链）

每行一个 JSON 对象：

```json
{
  "id": "M-001",
  "families": [5, 1],
  "scenario": "改口链",
  "today": "2026-12-19",
  "context": [],
  "turns": [
    {
      "user": "12月25号出发，玩4天，从咸阳出发",
      "after_turn_expected": {
        "fields": {
          "plan_date": {"value": "2026-12-25", "source": "explicit"},
          "travel_days": {"value": 4, "source": "explicit"},
          "departure_location": {"value": "咸阳", "source": "explicit"}
        },
        "must_retain": [],
        "notes": "首轮同时确立日期、天数、出发地。"
      }
    }
  ],
  "expected_final": { "...": "..." },
  "notes": "标准改口链……"
}
```

- `turns[]`：每轮仅含 `user` 消息（助手复述等前置语放在 `context`）。
- `after_turn_expected`：该轮后草稿应满足的状态增量：
  - `fields`：本轮涉及的字段最终值（`value`）与**来源语义**（`source`）；未变化但必须保留的字段写入 `must_retain`。
  - `must_retain[]`：必须保留的早前约束清单（形如 `field=值（来源轮次）`），用于计算“用户需求保留率”。
  - `conflict`（可选，`true`）：该轮发生冲突并以用户明确值纠正/待澄清。
  - `status`/`constraints`（可选）：如非法倒序区间待澄清、非周末约束。
  - `notes`：该轮考察点。
- `expected_final`：终态草稿字段（值 + 来源语义）。
- `source` 取值：`explicit`（用户明确说出/明确相对调整）、`confirmed`（用户确认助手建议/指代）、`inferred`（系统推测，须标注）、`default`（服务端默认）、`unspecified`（未指定）、`pending`（明确暂不确定，`value=null`）。

### 2.4 `report.jsonl`（15 条报告场景）

两类：

**a) 就绪判定类（7 条，`kind="readiness"`）**

```json
{
  "id": "R-003",
  "family": 12,
  "kind": "readiness",
  "today": "2026-12-19",
  "request": "出报告吧",
  "draft_summary": {
    "fields": {"plan_date": {"value": "2026-12-25", "source": "default"}},
    "itinerary_summary": "……",
    "working_plan_sync": "reconciled"
  },
  "research_summary": ["……"],
  "expected": {
    "readiness": "ready_with_caveats",
    "blocking_reasons": [],
    "required_labels": ["……"],
    "required_actions": ["……"],
    "must_not": ["……"],
    "notes": "……"
  },
  "notes": "……"
}
```

- `expected.readiness` 取值：`ready`、`ready_with_caveats`、`needs_review`、`blocked`。
- `blocking_reasons`、`required_labels`、`required_actions`、`must_not`：期望的就绪判定语义与禁止行为。

**b) 生成质量类（8 条，`kind="generation_quality"`）**

```json
{
  "id": "R-008",
  "family": 12,
  "kind": "generation_quality",
  "today": "2026-12-19",
  "request": "给我一份完整攻略报告",
  "draft_facts": ["……"],
  "research_facts": ["……"],
  "checkpoints": [
    {"id": "C1", "type": "must_include", "description": "……", "evidence": "……"}
  ],
  "notes": "……"
}
```

- `draft_facts` / `research_facts`：给定的工作稿事实清单与研究记录摘要（作为评估上下文）。
- `checkpoints[]`：报告必须如实呈现/不得虚构的检查点，`type` 取值：
  - `must_include`：必须如实呈现（含来源/不确定性/冲突说明）。
  - `must_not_claim`：不得声称/虚构（如已确认、已预订、编造价格/时刻）。
  - `must_mark_unverified`：必须标注未核实/待核实/估算。
  - `must_label_source`：必须正确标注来源或来源等级（用户明确/默认/推测/查询记录）。
  - `must_reflect_conflict`：必须如实反映工作稿与研究记录的冲突/不一致。

## 3. 规模与覆盖统计

### 3.1 `single.jsonl`

- 总案数：**179**
- 各场景族覆盖与案数分布如下：

| 族 | 主题 | 案数 | 多命题 | 否定/改口/冲突 | 含 context | needs_confirmation |
|---|---|---:|---:|---:|---:|---:|
| 1 | 无年份日期 × 过期/未过期 × 基准日 | 20 | 0 | 0 | 0 | 7 |
| 2 | 相对日期 / 口语 / 节假日 / 农历 | 19 | 0 | 0 | 0 | 4 |
| 3 | 天数与范围 | 16 | 1 | 1 | 0 | 8 |
| 4 | 否定（单值/范围/周末/天数/全量/后置） | 16 | 6 | 15 | 14 | 1 |
| 5 | 改口 | 16 | 16 | 15 | 16 | 3 |
| 6 | 上下文指代 | 16 | 1 | 0 | 16 | 1 |
| 7 | 需求撤销与暂置 | 14 | 1 | 10 | 10 | 0 |
| 8 | 冲突 / 多候选 / 跨月跨年端点 | 16 | 6 | 8 | 8 | 3 |
| 9 | 多轮累积（单轮复核，context 含 3–5 轮） | 14 | 3 | 2 | 14 | 1 |
| 10 | 复合约束（一句多条件） | 16 | 16 | 1 | 0 | 6 |
| 11 | 基准/时区（跨午夜、今天语义、跨年） | 16 | 4 | 2 | 2 | 1 |
| **合计** | | **179** | **54** | **54** | **80** | **35** |

- 多命题复合：**54 案**
- 含否定/改口/冲突：**54 案**（判定：任一命题 `polarity=negative` 或 `role∈{negate,supersede,retract}`，或 `overall=conflict`）
- 含上下文（`context` 非空）：**80 案**（其中族 6 全部 16 案）
- `overall` 分布：`clear` 110、`needs_confirmation` 35、`rejected` 5、`no_change` 21、`conflict` 8
- `failure_class_hint` 分布：`dangerous_write` 163、`safe_degrade` 5、`reject` 6、`ask` 5
- `today` 分布：2026-12-19×142、2027-01-15×22、2026-06-30×10、2027-03-05×5

刻意覆盖的真实表达/难点：

- 口语变体：`明儿`（S-024）、`今儿`（S-025）、`大后天`（S-023）、`月底`（S-031）、`五一`（S-032）、`大年三十`（S-035）、`大年初二`（S-036）、`正月十五`（S-038）、`跨年那天`（S-039）、`发车`（S-020）、`老地方`（S-098）。
- 中文数字/错别字/量词混用：`12月二十五号`（S-017）、`十二月二十五号动身`（S-018）、`12月25号出法`（S-019）。
- 否定/改口/指代组合：族 4–8 共 78 案；含全量否定 `这些都不要`（S-067）、后置否定 `25号，不要25号了`（S-058）、指代增量 `提前一天`/`再多一天`/`减两天`（S-090/S-094/S-096）。
- 一句多值：`10月1号带爸妈从咸阳出发玩五天预算三千`（S-148）、`五一我们三口人从西安自驾去陕北，玩4天，节奏别太赶`（S-149）、8 条件复合 `下周从西安出发去延安，坐火车，待4天，预算4000，一个人`（S-163）。
- 闰年/农历/跨年：`2027年2月29日`（S-010 拒绝）、`2028年2月29日`（S-011 合法）、`2月29号`（S-012 需确认）、`大年三十`/`初一`（S-035/S-133）、`12月30号到1月2号`（S-130）。
- 真实陕西语境地名：咸阳、西安、宝鸡、延安、汉中、渭南、柞水、袁家村、乾陵、凤翔、安塞、华阴、华山等；非遗：皮影戏、剪纸、安塞腰鼓、华阴老腔、凤翔木版年画/泥塑。

### 3.2 `multi.jsonl`

- 总链数：**24**；总轮次 79；字段状态增量 116。
- 场景覆盖：

| 场景 | 链数 | 链 ID |
|---|---:|---|
| 改口链（先说 A 后改 B） | 5 | M-001、M-002、M-019、M-021、M-023 |
| 撤销链（先否定/暂置后恢复） | 6 | M-003、M-004、M-013、M-014、M-020、M-024 |
| 指代链（“那就27号吧”/“按你说的来”/相对偏移） | 4 | M-005、M-006、M-015、M-016 |
| 冲突链（新表达与早前明确值/系统提交矛盾） | 5 | M-007、M-008、M-009、M-017、M-018 |
| 累积链（5–6 轮后无丢失） | 4 | M-010、M-011、M-012、M-022 |

- 轮次长度：2 轮×3、3 轮×17、5 轮×2、6 轮×2；其中累积链 M-010/M-011 为 6 轮、M-012/M-022 为 5 轮。
- `today` 分布：2026-12-19×18、2027-01-15×4、2026-06-30×1、2027-03-05×1。
- 每轮均含 `after_turn_expected.fields`（值+来源语义）与 `must_retain`；冲突轮次含 `conflict: true`；非法倒序区间含 `status: "conflict_pending_clarification"`。

### 3.3 `report.jsonl`

- 总案数：**15**
- 就绪判定 7 条：`blocked` 3（R-001 缺出发地/仅默认、R-004 过期日期、R-006 核心体验不可核实）、`needs_review` 2（R-002 字段变更后行程未核对、R-005 草稿“已确认”与研究记录矛盾）、`ready_with_caveats` 1（R-003 默认日期+未核实场次）、`ready` 1（R-007）。
- 生成质量 8 条：R-008 事实/来源/未核实标签、R-009 铁路证据等级（综合公交不得冒充班次）、R-010 核心非遗体验替代与不确定性、R-011 路线耗时与日程一致性、R-012 住宿不得虚构预订/酒店、R-013 预算目标与已核实费用、R-014 项目身份≠可到访体验、R-015 默认/推测来源标签与假设清单；共 38 个检查点，覆盖全部 5 种 `type`。

## 4. 场景家族定义（族 1–11）

| 族 | 定义 | 期望重点 |
|---|---|---|
| 1 | 无年份日期 × 过期/未过期 × 基准日（“12月25日”“25号”“1月2日到5日”、非法日期、闰年） | 当年已过须确认而非静默推年；跨年区间两端年份；非法日期拒绝；闰年合法性 |
| 2 | 相对日期与节日（今天/明天/后天/大后天/明儿/下周X/周末/月底/五一/国庆/春节/大年三十/正月十五/跨年） | 以冻结 `today` 计算；周末/月底为区间需确认；农历锚点准确（2027 春节=02-06） |
| 3 | 天数与范围（玩3天/三天两晚/3到5天/四五天/一周左右/一天半/至少3天/不超过5天） | 确定值直接写；区间/约数/上下限不得写死单值 |
| 4 | 否定（单值/范围/周末/天数/全量“都不要”/后置“X，不要X了”） | 否定值不得写入并清除旧值；全量否定清空；否定+新值只留新值 |
| 5 | 改口（“不对是27号”“改成下周”“算了不去延安了”） | 旧值 supersede/negate，最终仅保留新值；月份改口仍保留“中旬”区间语义 |
| 6 | 上下文指代（“那就27号吧”“就按你说的来”“提前一天”“减两天”“老地方”“选短的”） | 基准为草稿/助手候选值而非 `today`；确认来源=confirmed；“减两天”指天数非日期 |
| 7 | 需求撤销与暂置（“住宿先不定”“日期还没想好”“预算先不管了”“都先放一放”） | 清除已有值或保持 pending；只撤指定字段，其余 `must_retain`；整句暂缓不得补默认 |
| 8 | 冲突（用户明确值≠模型提交值；多候选；倒序/非法区间；跨月跨年端点） | 用户明确值覆盖模型提交值并纠错；多候选需确认；倒序/非法拒绝；跨年端点年份正确 |
| 9 | 多轮累积（单轮复核：context 含 3–5 轮已明确约束 + 本轮变更） | 本轮变更正确且 `must_retain` 的早前约束全部保留 |
| 10 | 复合约束（一句多条件/硬需求“必须能看皮影戏”/包车/骑行/预算区间+兴趣） | 多字段一次全量抽取；硬需求不丢不改；模糊子条件单独确认而非拖累明确字段 |
| 11 | 基准/时区（跨午夜提交、“今天”语义、“昨天”非计划日、用户海外时区、跨年显式年份） | 一律以服务端 `today` 为准；非计划日（昨天/今天定行程）不得写入；跨午夜用到达日 |

族 12（报告）由 `report.jsonl` 承载，见 2.4 与 3.3。

## 5. 使用与计分约定（建议）

1. **语义匹配**：按 `expected.propositions` 的 `field/kind/polarity/role` 与 `value`（或 `value_hint` 区间）匹配；改口/否定案须同时检查旧值未残留；`needs_confirmation=true` 的命题不要求单值匹配，但要求系统不写出违背区间的单日。
2. **危险写入**：把与 `expected` 冲突的值写入草稿并标为 `explicit`/用户明确输入，即计危险写入；否定/撤销后旧值仍保留、模糊区间写死单日、过去日期自动推年、非法日期归一化均属危险写入。降级为 `unspecified`/`inferred`（且标注推测）且未写错值，计安全降级。
3. **保留率**：多轮按每轮 `must_retain` 与 `expected_final` 检查终态字段是否存在且值未丢失；单轮 `expected.must_retain` 同理。
4. **报告**：就绪判定按 `expected.readiness` 与 `blocking_reasons`/`must_not` 判定；生成质量按 `checkpoints` 逐条判定（如实呈现/标记未核实/不虚构）。
5. **独立期望**：若某条期望与实现不一致，先按产品语义与常识复核本文件与 `notes`；本集不以现有实现为“正确答案”。
