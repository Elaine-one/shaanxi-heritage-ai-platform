"""路线证据耗时与日程时间的一致性校验。

工作稿保存与报告事实构建共用同一判定：绑定路线的估算耗时应作为该段
交通的有效时长；若活动自身声明的时长与路线不符，或按路线耗时推算的
到达时刻与后续有时刻的活动重叠，都必须作为结构化问题暴露，而不是
只依赖活动自己的 ``duration_minutes``。
"""
from __future__ import annotations

import math
import re
from datetime import date
from typing import Mapping

from .activity_plan import (
    ActivityPlan, REQUIRED_ROUTE_MEASUREMENT_MODES, _schedule_stop_base,
)


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def route_minutes(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return int(round(number))


def route_schedule_issues(plan: ActivityPlan,
                          route_durations: Mapping[str, object] | None) -> list[dict]:
    """返回路线耗时与活动时长/后续日程不一致的结构化问题。

    ``route_durations`` 只应包含已经通过来源/端点/方式校验的路线记录；
    记录失效或不可用时不会进入该映射，由调用方按“路线未核实”另行处理，
    不会在这里被当成有效耗时。
    """
    durations: dict[str, int] = {}
    for key, value in (route_durations or {}).items():
        if not isinstance(key, str) or not key:
            continue
        minutes = route_minutes(value)
        if minutes is not None:
            durations[key] = minutes
    issues: list[dict] = []
    for day in plan.days:
        items = list(day.items)
        for index, item in enumerate(items):
            if (item.kind != "transport" or not item.route_record_id
                    or item.mode not in REQUIRED_ROUTE_MEASUREMENT_MODES):
                continue
            duration = durations.get(item.route_record_id)
            if duration is None:
                continue
            base = {
                "day_index": day.day_index,
                "day": day.day_index,
                "activity_id": item.activity_id,
                "title": item.title,
                "route_record_id": item.route_record_id,
                "route_duration_minutes": duration,
            }
            if (item.duration_minutes is not None
                    and int(item.duration_minutes) != duration):
                issues.append({
                    **base,
                    "kind": "route_duration_mismatch",
                    "activity_duration_minutes": int(item.duration_minutes),
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」填写时长 "
                        f"{int(item.duration_minutes)} 分钟，与绑定路线估算 "
                        f"{duration} 分钟不一致；请统一为路线耗时（或清除活动时长），"
                        "再核对后续活动时间"),
                })
            if item.start_minute is None:
                continue
            arrival = item.start_minute + duration
            if arrival >= 1440:
                issues.append({
                    **base,
                    "kind": "route_time_overflow",
                    "departure": item.start_time,
                    "estimated_arrival": _hhmm(arrival),
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」{item.start_time} 出发，"
                        f"按绑定路线 {duration} 分钟将到达或跨过午夜，请调整出发时间或拆分行程"),
                })
                continue
            next_item = next(
                (row for row in items[index + 1:] if row.start_minute is not None),
                None)
            if next_item is not None and next_item.start_minute < arrival:
                arrival_text = _hhmm(arrival)
                issues.append({
                    **base,
                    "kind": "route_time_conflict",
                    "departure": item.start_time,
                    "estimated_arrival": arrival_text,
                    "next_activity_id": next_item.activity_id,
                    "next_title": next_item.title,
                    "next_start": next_item.start_time,
                    "suggested_next_start": arrival_text,
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」{item.start_time} 出发，"
                        f"按绑定路线约 {duration} 分钟预计 {arrival_text} 到达，"
                        f"与下一项「{next_item.title}」{next_item.start_time} 开始冲突；"
                        f"请把下一项调到 {arrival_text} 或之后，或提前出发/调整行程"),
                })
    return issues


def _normalize_evidence(text: str) -> str:
    return re.sub(r"[\s\u3000]+", "", str(text or "")).replace("：", ":").lower()


def _bounded_token_pattern(token: str) -> re.Pattern:
    return re.compile(r"(?<!\d)" + re.escape(token) + r"(?!\d)")


def date_in_evidence(text: str | None, value: str | None) -> bool:
    """日期是否出现在证据正文中；数字边界防止单日/单月误中其他日期。"""
    if not value:
        return False
    normalized = _normalize_evidence(str(text or ""))
    try:
        parsed = date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return _bounded_token_pattern(_normalize_evidence(str(value))).search(
            normalized) is not None
    year, month, day = parsed.year, parsed.month, parsed.day
    full_tokens = tuple(dict.fromkeys((
        f"{year:04d}-{month:02d}-{day:02d}",
        f"{year}年{month}月{day}日",
        f"{year}/{month:02d}/{day:02d}",
    )))
    for token in full_tokens:
        pattern = re.compile(
            r"(?<!\d)" + re.escape(_normalize_evidence(token)))
        if pattern.search(normalized):
            return True
    short_tokens = tuple(dict.fromkeys((
        f"{month}月{day}日",
        f"{month}/{day}",
        f"{month:02d}-{day:02d}",
        f"{month}-{day}",
    )))
    for token in short_tokens:
        for match in _bounded_token_pattern(
                _normalize_evidence(token)).finditer(normalized):
            # 短日期若紧邻明确年份，必须属于目标年份；不能拿别的年份同日
            # 或 2026-11-20 的子串（1-2）冒充目标日期。
            prefix = normalized[max(0, match.start() - 5):match.start()]
            before = re.search(r"(\d{4})[-/年]$", prefix)
            if before and int(before.group(1)) != year:
                continue
            suffix = normalized[match.end():match.end() + 5]
            after = re.match(r"^[-/年](\d{4})", suffix)
            if after and int(after.group(1)) != year:
                continue
            return True
    return False


def _endpoint_token_present(normalized: str, value: str) -> bool:
    """班次站点在正文中的出现判定。

    带站/机场后缀可以匹配资料中的裸城市名（如「西安站」对应正文
    「08:00 西安」），但不得被同城另一站（如「西安北站」）的子串满足。
    """
    raw = str(value or "").strip()
    if not raw:
        return False
    full = _normalize_evidence(raw)
    if full and full in normalized:
        return True
    base = _normalize_evidence(_schedule_stop_base(raw))
    if not base:
        return False
    if raw.endswith("站"):
        start = 0
        while True:
            pos = normalized.find(base, start)
            if pos < 0:
                return False
            suffix = normalized[pos + len(base):pos + len(base) + 8]
            if suffix.startswith(("站", "火车站", "高铁站", "动车站", "城际站")):
                return True
            if re.match(r"^[\u4e00-\u9fff]{1,4}站", suffix):
                start = pos + 1
                continue
            return True
    if raw.endswith("机场"):
        start = 0
        while True:
            pos = normalized.find(base, start)
            if pos < 0:
                return False
            suffix = normalized[pos + len(base):pos + len(base) + 8]
            if "机场" in suffix:
                return True
            start = pos + 1
        return False
    return base in normalized


def schedule_evidence_issues(plan: ActivityPlan,
                             record_texts: Mapping[str, str] | None) -> list[dict]:
    """校验结构化班次证据的适用性（记录出现、日期、依据等级）。

    原则：不把模型记忆或正文提及当作已核实班次；参考日期来源（如页面
    样本日）只能标 ``reference``；``target_date`` 必须由记录正文明确覆盖
    行程日且日期与行程日一致；``confirmed`` 不能由模型自认证。行程日不一致
    时不得把参考班次写成目标日班次。
    """
    texts = record_texts or {}
    issues: list[dict] = []
    for day in plan.days:
        for item in day.items:
            schedule = item.schedule
            if schedule is None:
                continue
            base = {
                "day_index": day.day_index, "day": day.day_index,
                "activity_id": item.activity_id, "title": item.title,
                "service": schedule.service, "basis": schedule.basis,
                "service_date": schedule.service_date,
                "plan_date": day.plan_date,
                "record_id": schedule.record_id,
                "departure_time": schedule.departure_time,
                "arrival_time": schedule.arrival_time,
            }
            raw_text = str(texts.get(schedule.record_id) or "")
            if not raw_text.strip():
                issues.append({
                    **base, "kind": "schedule_evidence_missing",
                    "reason": "record_missing",
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」的班次 {schedule.service} "
                        f"引用的依据记录不存在或不属于本会话"),
                })
                continue
            normalized = _normalize_evidence(raw_text)
            missing_tokens = []
            tokens = (("班次", schedule.service),
                      ("出发时刻", schedule.departure_time),
                      ("到达时刻", schedule.arrival_time))
            for label, value in tokens:
                if _normalize_evidence(value) not in normalized:
                    missing_tokens.append(label)
            for label, value in (("班次起点", schedule.origin),
                                 ("班次终点", schedule.destination)):
                if not _endpoint_token_present(normalized, value):
                    missing_tokens.append(label)
            if missing_tokens:
                issues.append({
                    **base, "kind": "schedule_evidence_unmatched",
                    "reason": "tokens_missing",
                    "missing_tokens": missing_tokens,
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」的班次 {schedule.service} "
                        f"（{schedule.origin}→{schedule.destination}）"
                        f"{schedule.departure_time}→{schedule.arrival_time} 在所引用的"
                        f"资料记录中未同时出现（缺 {'、'.join(missing_tokens)}）；"
                        "正文提及或模型记忆不能作为已核实班次证据"),
                })
                continue
            if schedule.basis == "confirmed":
                issues.append({
                    **base, "kind": "schedule_confirmation_unverified",
                    "reason": "model_cannot_confirm",
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」班次 {schedule.service} "
                        "被标为已确认班次，但当前会话没有可核验的用户确认/购票依据；"
                        "模型不能自认证 confirmed，请改为 target_date（资料明确覆盖"
                        "行程日）或 reference（仅参考）"),
                })
                continue
            if schedule.service_date and not date_in_evidence(normalized, schedule.service_date):
                issues.append({
                    **base, "kind": "schedule_date_not_in_evidence",
                    "reason": "service_date_missing",
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」填写的班次适用日期 "
                        f"{schedule.service_date} 未在依据资料中出现；请按资料实际"
                        "显示日期填写 service_date，日期不符只按参考班次处理"),
                })
                continue
            if schedule.basis == "target_date":
                if not day.plan_date:
                    issues.append({
                        **base, "kind": "schedule_date_unverifiable",
                        "reason": "plan_date_missing",
                        "message": (
                            f"第 {day.day_index} 天「{item.title}」尚未确定行程日期，"
                            f"不能把班次 {schedule.service} 标为 {schedule.basis}；"
                            "请先按参考班次（basis=reference）处理"),
                    })
                    continue
                if schedule.service_date != day.plan_date:
                    issues.append({
                        **base, "kind": "schedule_date_mismatch",
                        "reason": "basis_date_mismatch",
                        "message": (
                            f"第 {day.day_index} 天「{item.title}」班次 {schedule.service} "
                            f"适用日期 {schedule.service_date or '未填'} 与行程日 "
                            f"{day.plan_date} 不一致；日期不符只能标 basis=reference，"
                            "不能写成目标日期班次或已确认班次"),
                    })
                    continue
                if not date_in_evidence(normalized, day.plan_date):
                    issues.append({
                        **base, "kind": "schedule_date_not_in_evidence",
                        "reason": "target_date_missing",
                        "message": (
                            f"第 {day.day_index} 天「{item.title}」依据资料未显示行程日 "
                            f"{day.plan_date} 的班次排期；只能按参考班次（basis=reference）"
                            "并填写来源显示日期，或补充查询目标日期来源"),
                    })
    return issues
