# -*- coding: utf-8 -*-
"""循环检测（T2-1，借鉴 deer-flow ``loop_detection_middleware`` + dsh
``repeat-tool-reminder``，按本项目方案 §5.2 重写）。

与 deer-flow 的差异（方案裁定）：

- **状态入 checkpoint 持久通道**（deer-flow 用进程内 dict + LRU——跨
  resume 连续是本项目既有语义，进程内实现被 §5.0 否决）；
- **指纹按真实工具 schema 定制**（deer-flow 用通用显著字段——我们的
  检索/规划工具字段不同，通用化会把不同查询折叠成同一指纹）；
- **阈值分工具类**：编辑/报告更新类只警告不硬停（合法重试历史 31+ 步），
  检索类 warn≥3/hard≥5；频率层 30/50；可按工具覆盖
  （``AGENT_LOOP_DETECT_OVERRIDES``，fail-closed 解析）；
- **警告延迟注入**与 deer-flow 同型：下一次模型调用前以请求级注进入
  （本项目经 model_history 的请求级 notes——不破坏 tool_call/result
  配对，与 deer-flow 推迟 ``wrap_model_call`` 的理由一致）；
- **硬停形态**：deer-flow 剥响应的 tool_calls；本内核批规划期直接拒绝
  调度（与收尾暂停同型的拒绝结果，模型基于已有结果收尾）。

dsh 分级（3/5/8）体现在检索类三档：warn(3) → 提醒；hard(5) → 拒绝调度；
频率层硬停(50) 兜底跨参数变体。

检测状态由内核批规划期写入（幂等键 ``loop_recorded_round``），评估为纯
函数——本模块不持有任何进程内可变状态。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = [
    "LoopDetectionConfig",
    "DetectionVerdict",
    "extract_fingerprint",
    "batch_fingerprint",
    "evaluate_loop",
    "drop_invalid_overrides",
    "parse_overrides",
    "self_known",
    "LOOP_WARN_NOTE",
    "LOOP_HARD_NOTE",
    "LOOP_FREQ_WARN_NOTE",
    "LOOP_FREQ_HARD_NOTE",
]

_LOG = logging.getLogger(__name__)

#: 默认阈值（检索类 3/5；频率层 30/50；与方案 §5.2 T2-1 一致）。
DEFAULT_WARN = 3
DEFAULT_HARD = 5
DEFAULT_FREQ_WARN = 30
DEFAULT_FREQ_HARD = 50

#: 滑动窗口大小（最近 N **轮**的批指纹；窗口条目 = ``batch_fingerprint``，
#: 组二审核 P1-4/P2-4：多调用批整体是一条指纹，20 = 20 轮）。
WINDOW_SIZE = 20

#: 编辑/报告更新类：只警告不硬停（合法重试历史 31+ 步，真机依据
#: 2026-10-24 run 24fe22df——edit 逐项修正每次带新版本号是合法循环）。
#: 读取/无参/资产类工具同列（组二审核 P1-5）：``read_working_draft``/
#: ``get_favorites`` 无入参、指纹恒同，读-改-读是收尾预留的官方工作流；
#: 其余为读取回/发现类——它们的"重复调用"是分页/救援语义，不是循环。
WARN_ONLY_TOOLS = frozenset({
    "edit_working_draft", "update_draft", "start_planning",
    "begin_report_task",
    "prepare_travel_report",
    "read_working_draft", "get_favorites",
    "read_thread_research", "read_execution_history",
    "read_conversation_history", "load_skill", "read_spill",
})

#: 指纹显著字段（按真实工具 schema 定制；缺省走通用字段 → 全参）。
_SALIENT_FIELDS: dict[str, tuple[str, ...]] = {
    # 查询路线：两端 + 交通方式（真实 schema 含 transport_mode 枚举，
    # 组二审核 P2-3——不同交通方式是合法的不同查询，不得折叠）
    "lookup_travel_route": ("origin", "destination", "transport_mode"),
    # 遗产检索：编号/名称/类别/地区/关系/条数
    "query_heritage": ("heritage_id", "name", "category", "region",
                       "relation", "limit"),
    # 图谱查询：模式/主体/起点/关系/条数
    "query_heritage_graph": ("mode", "subject", "heritage_id",
                             "relation", "limit"),
    # 工作稿编辑：操作类型 + 期望版本/修订 + 日序（版本号天然区分重试）
    "edit_working_draft": ("operation", "expected_draft_version",
                           "expected_revision_id", "day_index"),
    # 地点检索：真实入参是 place（travel_read_tools 的 schema），不是 location
    "lookup_travel_location": ("place",),
    # 知识检索：查询串
    "search_heritage_knowledge": ("query", "limit"),
    "search_tools": ("query",),
    # 地图薄注册工具：真机 2026-11-01 单轮 22 次 text_search，同一个"华阴老腔"
    # 换了 city 写法（渭南/渭南市）被当成新查询。city 必须**保留**（归一化后
    # 去"市"）——不同城市的同名关键词（如 7 天行程查 7 个城市的"文化馆"）
    # 是合法不同查询，丢掉 city 会把它们折叠成一次并触发 hard-stop。
    "amap_maps_text_search": ("city", "keywords", "types"),
    "amap_maps_around_search": ("location", "keywords", "types", "radius"),
    "amap_maps_search_detail": ("id",),
}

#: 通用显著字段（deer-flow 同款集合，适配本项目的通用查询键）。
#: ``keywords`` 是 amap 薄注册工具的真实字段名，漏掉会让指纹退化成只剩 city。
_GENERIC_SALIENT = ("query", "keyword", "keywords", "q", "city", "name",
                    "day_index", "url", "path", "pattern")

#: 需要做地点归一化的字段：同一地点的"陕西省渭南市华州区 / 华州区 / 华州"
#: 应视为同一查询（真机 2026-11-01：同一条路线两种写法各查一次）。
_PLACE_FIELDS = frozenset({"city", "origin", "destination", "location",
                           "place", "address", "district", "region"})
#: 需要去空白的查询词字段（中文关键词里的空格是分词习惯，不是不同查询）。
_QUERY_FIELDS = frozenset({"keywords", "keyword", "query", "q", "subject", "name"})


def _normalize_argument(key: str, value: Any) -> Any:
    """指纹用的参数归一化（只影响"是否同一查询"，不改工具入参）。"""
    if not isinstance(value, str):
        return value
    text = unicodedata.normalize("NFKC", value).strip()
    if key in _PLACE_FIELDS:
        # 只做两种**安全**归一化（审核 2026-11-02 P0：启发式剥离会把
        # "韩城市文庙"/"泾阳县文庙"都剥成"文庙"，不同真实地点折叠成同一
        # 指纹 → 缓存假命中返回错数据 + 假循环 hard-stop）：
        #   1) 去开头"陕西省"/"陕西"（只在后面还有内容时）；
        #   2) 去尾部"市"（渭南市→渭南；区/县保留）。
        for prefix in ("陕西省", "陕西"):
            if text.startswith(prefix) and len(text) > len(prefix):
                text = text[len(prefix):]
                break
        if len(text) > 2 and text.endswith("市"):
            text = text[:-1]
    if key in _QUERY_FIELDS:
        text = re.sub(r"\s+", "", text)
    return text

#: 其余真实工具名（组二审核 P2-g）：overrides 的"已知名"判定集合 = 指纹表
#: ∪ 只警告类 ∪ 本集合；这些工具走通用显著字段提取（无定制指纹必要，
#: 查询类字段已覆盖），但必须可被 AGENT_LOOP_DETECT_OVERRIDES 配置。
_KNOWN_OVERRIDE_TOOLS = frozenset({
    "lookup_travel_weather", "lookup_travel_transit", "query_nearby",
    "internet_search", "fetch_webpage",
})


@dataclass(frozen=True)
class LoopDetectionConfig:
    """循环检测阈值（解析自 ``AGENT_LOOP_DETECT_*``；缺省见模块常量）。"""

    warn: int = DEFAULT_WARN
    hard: int = DEFAULT_HARD
    freq_warn: int = DEFAULT_FREQ_WARN
    freq_hard: int = DEFAULT_FREQ_HARD
    #: 工具名 → {warn, hard, freq_warn, freq_hard}（部分键缺省回落全局）。
    overrides: Mapping[str, Mapping[str, int]] = field(default_factory=dict)

    def thresholds_for(self, tool_names: tuple[str, ...]) -> tuple[int, int, int, int]:
        """本批调用的生效阈值：任一工具命中覆盖则取覆盖值（缺键回落）。"""
        warn, hard, freq_warn, freq_hard = self.warn, self.hard, self.freq_warn, self.freq_hard
        for name in tool_names:
            override = self.overrides.get(name)
            if not override:
                continue
            warn = int(override.get("warn", warn))
            hard = int(override.get("hard", hard))
            freq_warn = int(override.get("freq_warn", freq_warn))
            freq_hard = int(override.get("freq_hard", freq_hard))
            break
        return warn, hard, freq_warn, freq_hard


def drop_invalid_overrides(config: LoopDetectionConfig) -> LoopDetectionConfig:
    """生效阈值对校验（组二审核 P2-a）：部分键覆盖经全局回落后的
    ``hard≥warn``/``freq_hard≥freq_warn`` 校验——解析期只见条目自身、
    看不到回落后的生效对（如 ``{"tool": {"hard": 1}}`` 经全局 warn=3
    回落成 (3,1)，首次调用即硬停），违规条目在配置装配期整体忽略。"""
    dropped = False
    valid: dict[str, dict[str, int]] = {}
    for name, entry in config.overrides.items():
        warn = int(entry.get("warn", config.warn))
        hard = int(entry.get("hard", config.hard))
        freq_warn = int(entry.get("freq_warn", config.freq_warn))
        freq_hard = int(entry.get("freq_hard", config.freq_hard))
        if hard < warn or freq_hard < freq_warn:
            _LOG.warning("AGENT_LOOP_DETECT_OVERRIDES[%s] 生效阈值非法"
                         "（hard=%s < warn=%s 或 freq_hard=%s < freq_warn=%s），"
                         "条目已忽略", name, hard, warn, freq_hard, freq_warn)
            dropped = True
            continue
        valid[name] = entry
    if not dropped:
        return config
    return LoopDetectionConfig(warn=config.warn, hard=config.hard,
                               freq_warn=config.freq_warn,
                               freq_hard=config.freq_hard, overrides=valid)


def self_known(name: str) -> bool:
    """overrides 已知名判定：指纹表 ∪ 只警告类 ∪ 其余真实工具名 ∪ amap 前缀。"""
    return (name in _SALIENT_FIELDS or name in WARN_ONLY_TOOLS
            or name in _KNOWN_OVERRIDE_TOOLS or name.startswith("amap_maps_"))


def parse_overrides(raw: str | None) -> tuple[dict[str, dict[str, int]], int]:
    """解析 ``AGENT_LOOP_DETECT_OVERRIDES``（fail-closed）。

    非法 JSON / 非对象 / 未知工具名（不在指纹表且不在白名单语义内）/ 负数
    / hard < warn / 缺键 → **忽略该条目并告警计数**（E-3：解析 fail-closed
    指拒绝非法值，不是拒绝整个配置）。返回 ``(overrides, ignored_count)``。
    """
    ignored = 0
    if not raw or not raw.strip():
        return {}, 0
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        _LOG.warning("AGENT_LOOP_DETECT_OVERRIDES 非法 JSON，已忽略（%d 字符）", len(raw))
        return {}, 1
    if not isinstance(parsed, dict):
        _LOG.warning("AGENT_LOOP_DETECT_OVERRIDES 不是对象，已忽略")
        return {}, 1
    overrides: dict[str, dict[str, int]] = {}
    for name, value in parsed.items():
        if not isinstance(name, str) or not name.strip():
            ignored += 1
            continue
        if not self_known(name):
            # 未知工具名：拒绝该条目（防拼错键静默失效）。已知集合 =
            # 指纹表 ∪ 只警告类 ∪ 其余真实工具名（组二审核 P1-5/P2-g）。
            _LOG.warning("AGENT_LOOP_DETECT_OVERRIDES 未知工具名 %r，条目已忽略", name)
            ignored += 1
            continue
        if not isinstance(value, dict):
            _LOG.warning("AGENT_LOOP_DETECT_OVERRIDES[%s] 不是对象，条目已忽略", name)
            ignored += 1
            continue
        entry: dict[str, int] = {}
        valid = True
        for key in ("warn", "hard", "freq_warn", "freq_hard"):
            if key not in value:
                continue
            number = value[key]
            if isinstance(number, bool) or not isinstance(number, int) or number < 1:
                _LOG.warning("AGENT_LOOP_DETECT_OVERRIDES[%s].%s 非法（须为正整数），条目已忽略",
                             name, key)
                valid = False
                break
            entry[key] = number
        if not valid:
            ignored += 1
            continue
        # hard<warn 校验只在**双键显式**时执行——部分键条目的缺省回落发生在
        # 生效期（thresholds_for），解析期无法可靠判定。
        if "warn" in entry and "hard" in entry and entry["hard"] < entry["warn"]:
            _LOG.warning("AGENT_LOOP_DETECT_OVERRIDES[%s] hard<warn，条目已忽略", name)
            ignored += 1
            continue
        if ("freq_warn" in entry and "freq_hard" in entry
                and entry["freq_hard"] < entry["freq_warn"]):
            _LOG.warning("AGENT_LOOP_DETECT_OVERRIDES[%s] freq_hard<freq_warn，条目已忽略", name)
            ignored += 1
            continue
        overrides[name] = entry
    return overrides, ignored


def extract_fingerprint(tool_name: str, arguments: Mapping[str, Any]) -> str:
    """工具调用指纹：工具名 + 显著参数字段的稳定序列化。

    按真实工具 schema 取显著字段（方案的定制提取器）；无显著命中时取
    通用字段；仍无则全参哈希（与 deer-flow 的 fallback 同型）。参数非
    映射（provider 序列化为字符串等）时降级为字符串指纹，不抛错。
    """
    if not isinstance(arguments, Mapping):
        rendered = json.dumps(arguments, ensure_ascii=False, sort_keys=True,
                              default=str) if arguments is not None else ""
        return f"{tool_name}({rendered})"
    salient = _SALIENT_FIELDS.get(tool_name)
    picked: dict[str, Any] = {}
    if salient:
        picked = {key: arguments[key] for key in salient if arguments.get(key) is not None}
    if not picked:
        picked = {key: arguments[key] for key in _GENERIC_SALIENT
                  if arguments.get(key) is not None}
    if not picked:
        picked = dict(arguments)
    picked = {key: _normalize_argument(key, value)
              for key, value in picked.items()}
    try:
        rendered = json.dumps(picked, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        rendered = str(picked)
    return f"{tool_name}({rendered})"


def batch_fingerprint(calls: list[Mapping[str, Any]]) -> str:
    """一个工具批的指纹（滑窗按"轮"存储，T2-1 组二审核 P1-4）。

    单调用批 = 该调用的指纹；多调用批 = 逐调用指纹排序后的稳定 JSON。
    内核记录侧与本函数必须同源（窗口语义 = 最近 20 **轮**的批指纹）。
    """
    if not calls:
        return ""
    if len(calls) == 1:
        return extract_fingerprint(str(calls[0].get("name") or ""),
                                   calls[0].get("arguments") or {})
    fingerprints = [extract_fingerprint(str(call.get("name") or ""),
                                        call.get("arguments") or {})
                    for call in calls]
    return json.dumps(sorted(fingerprints), ensure_ascii=False)


@dataclass(frozen=True)
class DetectionVerdict:
    """一次批调用的循环检测结论。"""

    #: 非空 = 需要注入的警告（下一次模型调用前进入请求级注）。
    warning: str | None = None
    #: 非空 = 命中硬停的工具名（调度批整体拒绝，模型基于已有结果收尾）。
    hard_stop_tool: str | None = None
    #: 硬停时给模型的可执行说明（拒绝结果正文）。
    hard_stop_message: str | None = None


LOOP_WARN_NOTE = (
    "[循环提醒] 你已经用相同参数重复调用同一组工具。已有结果用 "
    "read_thread_research 读取，不要把它当成未查；请基于已有资料推进，"
    "或换一种查法/向用户澄清。"
)
LOOP_HARD_NOTE = (
    "[循环已停止] 相同参数的重复调用已达安全上限，本批调用未执行。"
    "请直接基于已收集的结果回答或推进工作稿；确需新信息时换一种查法，"
    "或向用户澄清。"
)
LOOP_FREQ_WARN_NOTE = (
    "[循环提醒] 工具 {tool_name} 已被调用 {count} 次（参数各异）。"
    "请收敛检索面：优先使用已有结果推进，避免继续扩大查询。"
)
LOOP_FREQ_HARD_NOTE = (
    "[循环已停止] 工具 {tool_name} 已被调用 {count} 次，超过该工具的"
    "安全频率上限，本批调用未执行。请基于已有结果收尾。"
)


def evaluate_loop(
    *,
    window: list[str],
    tool_freq: Mapping[str, int],
    calls: list[Mapping[str, Any]],
    config: LoopDetectionConfig,
) -> DetectionVerdict:
    """评估一批工具调用的循环结论（纯函数；状态由调用方持久化）。

    **调用契约（组二审核 P1-4/P2-1 修正）**：``window``/``tool_freq`` 是
    **已含本批**的落账后状态（内核：记录 → 评估；崩溃重入幂等）。评估为
    纯读——不得再对本批 +1（会双计，阈值整体提前一位）。

    两层（deer-flow 同型）：
      1. **指纹层**：本批指纹在滑窗（最近 20 **轮**的批指纹）内出现次数
         ≥ hard → 硬停；恰达 warn → 警告一次；
      2. **频率层**：同工具名累计 ≥ freq_hard → 硬停；**跨越** freq_warn
         → 警告一次（跨 越 判 定 对多调用同名批的跳变鲁棒——一次 +N
         直接越过阈值也恰发一次，不会漏发；崩溃重入时 delta 重复扣减
         仍还原同一跨 越 结论）。

    编辑/报告更新类只警告不硬停（WARN_ONLY_TOOLS）——指纹层硬停仅在
    本批**不含**只警告类工具时生效（混批从严拒绝会把合法编辑迭代连带
    停掉，混批放宽则编辑类被检索类的硬停误伤；取"含编辑类即降级为
    警告"的保守语义）。
    """
    if not calls:
        return DetectionVerdict()
    names = tuple(str(call.get("name") or "") for call in calls)
    recent = list(window[-WINDOW_SIZE:])
    count = recent.count(batch_fingerprint(calls))
    warn, hard, freq_warn, freq_hard = config.thresholds_for(names)
    warn_only_batch = any(name in WARN_ONLY_TOOLS for name in names)

    if count >= hard and not warn_only_batch:
        return DetectionVerdict(
            warning=LOOP_HARD_NOTE, hard_stop_tool=names[0],
            hard_stop_message=LOOP_HARD_NOTE,
        )
    if count == warn:
        # 恰达阈值触发一次（计数随重复单调递增，== 即一次性语义——
        # 免去进程内 warned 集合，状态全部可持久化）
        return DetectionVerdict(warning=LOOP_WARN_NOTE)

    # 频率层：本批各工具的落账后累计（不再 +1），按"跨越阈值"判定一次性。
    batch_delta: dict[str, int] = {}
    for name in names:
        batch_delta[name] = batch_delta.get(name, 0) + 1
    for name in dict.fromkeys(names):
        if name in WARN_ONLY_TOOLS:
            continue
        freq_count = int(tool_freq.get(name, 0))
        previous = freq_count - batch_delta[name]
        _o_warn, _o_hard, o_freq_warn, o_freq_hard = config.thresholds_for((name,))
        if freq_count >= o_freq_hard:
            return DetectionVerdict(
                warning=LOOP_FREQ_HARD_NOTE.format(tool_name=name, count=freq_count),
                hard_stop_tool=name,
                hard_stop_message=LOOP_FREQ_HARD_NOTE.format(tool_name=name, count=freq_count),
            )
        if previous < o_freq_warn <= freq_count:
            # 跨越 freq_warn 发一次（恰达与跳变覆盖同一条件）
            return DetectionVerdict(
                warning=LOOP_FREQ_WARN_NOTE.format(tool_name=name, count=freq_count),
            )
    return DetectionVerdict()
