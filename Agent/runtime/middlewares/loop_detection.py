# -*- coding: utf-8 -*-
"""根据调用指纹和调用次数识别重复工具请求。

批次指纹反映实际查询参数，调用次数覆盖不断变换参数的重复请求。
检索达到阈值时拒绝继续调度；写入、分页和恢复类工具只发提醒。
内核在检查点中保存统计值，评估函数读取已计入当前批次的状态。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping

from Agent.runtime.tooling.tool_names import EDIT_TOOL_NAMES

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

#: 检索指纹及工具总调用次数的默认提醒和停止阈值。
DEFAULT_WARN = 3
DEFAULT_HARD = 5
DEFAULT_FREQ_WARN = 30
DEFAULT_FREQ_HARD = 50

#: 每批工具调用占一个窗口条目。
WINDOW_SIZE = 20

#: 逐项编辑、分页和恢复都可能合法重复调用，这些工具达到阈值后只提醒。
WARN_ONLY_TOOLS = frozenset({
    "update_draft", "start_planning",
    "begin_report_task",
    "save_travel_report",
    "read_working_draft", "get_favorites",
    "read_thread_research", "read_execution_history",
    "read_conversation_history", "load_skill", "read_spill",
}) | EDIT_TOOL_NAMES

#: 指纹显著字段（按真实工具 schema 定制；缺省走通用字段 → 全参）。
_SALIENT_FIELDS: dict[str, tuple[str, ...]] = {
    # 起终点相同时，公交和自驾仍是不同查询。
    "lookup_travel_route": ("origin", "destination", "transport_mode"),
    # 换条件和翻页都可能是新的证据请求。
    "query_heritage_graph": (
        "mode", "subject", "heritage_id", "relation", "name", "category", "region",
        "region_scope", "region_match", "person", "organization", "role", "place",
        "applicant", "protection_unit", "has_protection_unit", "level", "batch", "year", "max_distance_km",
        "offset", "limit",
    ),
    # 工作稿编辑：工具名本身区分操作类型 + 期望版本/修订 + 日序
    **{name: ("expected_draft_version", "expected_revision_id", "day_index")
       for name in EDIT_TOOL_NAMES},
    "lookup_travel_location": ("place",),
    # 天气窗口日期不同是不同查询（明天/后天不能复用今天结果）。
    "lookup_travel_weather": ("place", "date_start", "date_end"),
    # 公交查询起终点不同是不同查询（此前落通用字段导致全部折叠）。
    "lookup_travel_transit": ("origin", "destination"),
    # 技能资源（正文 vs resource）是不同读取。
    "load_skill": ("name", "resource"),
    # 知识检索：查询串
    "search_heritage_knowledge": ("query", "top_k"),
    "search_tools": ("query",),
    "internet_search": ("query", "count"),
    # 城市限定区分不同地区的同名地点。
    "amap_maps_text_search": ("city", "keywords", "types", "citylimit"),
    "amap_maps_around_search": ("location", "keywords", "types", "radius"),
    "amap_maps_search_detail": ("id",),
}

#: 未单独定义指纹的工具使用这些查询字段。
_GENERIC_SALIENT = ("query", "keyword", "keywords", "q", "city", "name",
                    "day_index", "url", "path", "pattern")

#: 地名允许省名和末尾「市」的常见写法差异。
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
        # 保留区县和地点前缀，以区分不同城市的同名地点。省级前缀可以安全
        # 剥离（"陕西省西安市" 与 "西安市" 仍指同一城市级地点）；但**不得**
        # 剥离末尾的 "市"： "西安" 与 "西安市" 在 provider 侧可能对应不同
        # 候选（城市 vs 同名区县），折叠后补充行政区的纠正查询会被缓存/
        # 循环检测误判为重复，导致无法纠错。
        for prefix in ("陕西省", "陕西"):
            if text.startswith(prefix) and len(text) > len(prefix):
                text = text[len(prefix):]
                break
        text = text.strip()
    if key in _QUERY_FIELDS:
        text = re.sub(r"\s+", "", text)
    return text

#: 使用通用指纹且支持单独配置阈值的工具。
_KNOWN_OVERRIDE_TOOLS = frozenset({
    "lookup_travel_weather", "lookup_travel_transit",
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
    """用全局默认值补齐覆盖项，丢弃停止阈值低于提醒阈值的条目。"""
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
    / hard < warn / 缺键 → **忽略该条目并告警计数**（解析 fail-closed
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
            # 指纹表 ∪ 只警告类 ∪ 其余真实工具名。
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

    按真实工具 schema 取显著字段；无显著命中时取通用字段；仍无则全参
    哈希。参数非映射（provider 序列化为字符串等）时降级为字符串指纹，
    不抛错。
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
    if tool_name in {"query_heritage_graph", "search_heritage_knowledge"}:
        # 图谱按原文筛选，语料检索按换行区分前文和当前问题。
        # 去掉空白可能把不同主体的请求判成同一次查询。
        picked = {key: arguments[key] for key in salient if key in arguments}
    else:
        picked = {key: _normalize_argument(key, value)
                  for key, value in picked.items()}
    try:
        rendered = json.dumps(picked, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        rendered = str(picked)
    return f"{tool_name}({rendered})"


def batch_fingerprint(calls: list[Mapping[str, Any]]) -> str:
    """一个工具批的指纹。

    单调用批 = 该调用的指纹；多调用批 = 逐调用指纹排序后的稳定 JSON。
    内核记录侧与本函数必须同源（窗口语义 = 最近 20 轮的批指纹）。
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

    **调用契约**：``window``/``tool_freq`` 是**已含本批**的记录后状态
    （内核：记录 → 评估；崩溃重入幂等）。评估为纯读——不得再对本批 +1
    （会双计，阈值整体提前一位）。

    两层：
      1. **指纹层**：本批指纹在滑窗（最近 20 轮的批指纹）内出现次数
         ≥ hard → 硬停；恰达 warn → 警告一次；
      2. **频率层**：同工具名累计 ≥ freq_hard → 硬停；**跨越** freq_warn
         → 警告一次（跨 越 判 定 对多调用同名批的跳变鲁棒——一次 +N
         直接越过阈值也恰发一次，不会漏发；崩溃重入时 delta 重复扣减
         仍还原同一跨 越 结论）。

    编辑/报告更新类只警告不硬停（WARN_ONLY_TOOLS）——指纹层硬停仅在
    本批**不含**只警告类工具时生效（混批从严拒绝会把合法编辑迭代连带
    停掉，混批放宽则编辑类因检索类阈值而被中止；取"含编辑类即降级为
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

    # 频率层：本批各工具的记录后累计（不再 +1），按"跨越阈值"判定一次性。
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
