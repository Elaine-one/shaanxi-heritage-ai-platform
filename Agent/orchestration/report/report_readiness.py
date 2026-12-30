"""报告就绪预测：直接复用报告层事实构建与三态评估，不另造口径。

工作稿来源本身（开放时间冲突、路线可信度、日期覆盖、返程）是否足以
生成完整报告，由 ``build_trip_facts`` + ``build_report_days`` +
``assess_report`` 决定；报告目标中的用户核心要求（include_heritage /
return 等）只在报告请求形成目标后评估，不属于这里。
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, timezone

from Agent.core.contracts import EventType
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.place_identity import normalize_coordinate_text
from Agent.domain.research.usability import coordinate_evidence_rows, route_query_endpoints
from Agent.orchestration.report.simplified_report import (
    point_route_durations,
    assess_report,
    build_report_days,
    build_trip_facts,
    route_coverage_summary,
)

_MAX_RESEARCH_RECORDS = 200
#: 补充记录的最大原始扫描量（冻结时点过滤时允许跳过至多同等数量的新记录）。
_MAX_RESEARCH_SCAN = 2 * _MAX_RESEARCH_RECORDS
_LOG = logging.getLogger(__name__)


def _utc_time(value):
    """研究时间/事件时间统一为 UTC；格式不合法返回 None。"""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def verify_provider_records(records, event_store):
    """把研究记录对到具体 ``tool_call_id``（来源核验的唯一实现）。

    报告保存与工作稿就绪预测共用：研究记录表本身不保存来源核验标记，
    优先按同 run、同工具的落库回执匹配。旧事件没有记录编号时才按时间
    配对。缓存、补偿事件及无法唯一配对的记录不计为 provider 核验。
    """
    records = list(records or ())
    if not records:
        return records
    successful: dict[str, list[tuple[datetime, str, str]]] = {}
    receipts: dict[tuple[str, str], dict[str, list[str]]] = {}
    if event_store is not None:
        run_ids = {str(row.get("run_id")) for row in records if row.get("run_id")}
        for run_id in run_ids:
            reader = getattr(event_store, "list_tool_results", None)
            try:
                events = (reader(run_id) if callable(reader)
                          else event_store.list_events(run_id))
            except Exception as exc:  # noqa: BLE001 — 事件缺失只降级来源，但留痕
                _LOG.warning("provider verification event read failed run=%s type=%s",
                             run_id, type(exc).__name__)
                continue
            for event in events:
                if event.type is not EventType.TOOL_RESULT:
                    continue
                payload = event.payload or {}
                call_id = str(payload.get("tool_call_id") or "")
                name = str(payload.get("name") or "")
                event_at = _utc_time(event.timestamp)
                if (payload.get("ok") is not True or not call_id or not name
                        or payload.get("reconciled") is True or payload.get("cached") is True
                        or event_at is None):
                    continue
                if "research_record_id" in payload:
                    records_by_id = receipts.setdefault((run_id, name), {})
                    record_id = payload["research_record_id"]
                    if isinstance(record_id, str) and record_id:
                        records_by_id.setdefault(record_id, []).append(call_id)
                    continue
                successful.setdefault(run_id, []).append((event_at, call_id, name))
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in records:
        row["provider_verified"] = False
        row["provider_tool_call_id"] = None
        run_id = str(row.get("run_id") or "")
        source = str(row.get("source") or row.get("tool_name") or "")
        if run_id and source:
            groups.setdefault((run_id, source), []).append(row)
    for (run_id, source), rows in groups.items():
        # 有明确回执时禁止用相邻事件补缺，否则会把别的地点的查询算作来源。
        if (run_id, source) in receipts:
            by_id = receipts[run_id, source]
            for row in rows:
                matches = by_id.get(str(row.get("record_id") or ""), ())
                if len(matches) == 1:
                    row["provider_verified"] = True
                    row["provider_tool_call_id"] = matches[0]
            continue
        candidates = [item for item in successful.get(run_id, ())
                      if item[2] == source]
        used: set[str] = set()
        for row in sorted(rows, key=lambda item: str(item.get("queried_at") or "")):
            record_at = _utc_time(row.get("queried_at"))
            if record_at is None:
                continue
            choices = []
            for event_at, call_id, _name in candidates:
                if call_id in used:
                    continue
                delta = (event_at - record_at).total_seconds()
                if -1.0 <= delta <= 5.0:
                    choices.append((abs(delta), call_id))
            if not choices:
                continue
            choices.sort()
            if len(choices) > 1 and choices[1][0] - choices[0][0] < 0.0005:
                continue  # 同一批次两个同工具结果无法唯一对应
            used.add(choices[0][1])
            row["provider_verified"] = True
            row["provider_tool_call_id"] = choices[0][1]
    return records


def load_thread_research_records(store, thread_id, actor_user_id, *,
                                 limit=_MAX_RESEARCH_RECORDS):
    """读取本会话已持久化的研究记录；不可用时返回空列表（调用方回退）。"""
    if store is None:
        return []
    records = []
    offset = 0
    try:
        while len(records) < limit:
            batch = store.list_for_thread(
                thread_id=thread_id, actor_user_id=actor_user_id,
                limit=min(20, limit - len(records)), offset=offset)
            if not batch:
                break
            records.extend(batch)
            if len(batch) < 20:
                break
            offset += len(batch)
    except Exception as exc:  # noqa: BLE001 — 读模型降级，不阻断阅读/编辑
        _LOG.warning("thread research read failed thread=%s type=%s",
                     thread_id, type(exc).__name__)
        return []
    return records


def load_supplementary_research_records(store, thread_id, actor_user_id, *,
                                        cutoff, limit=40):
    """报告阶段（冻结时点之后）新增的补查记录，按最新优先有界读取。

    只用于补查来源/查询时间/冲突核对与版本归档；不参与冻结行程事实
    （``load_report_research_records`` 的截止口径不变）。``cutoff`` 缺失
    或不可解析时返回空（无法证明记录属于补查范围）。
    """
    if store is None or not thread_id or not actor_user_id or cutoff is None:
        return []
    cutoff_at = _utc_time(cutoff)
    if cutoff_at is None:
        return []
    records: list[dict] = []
    scanned = 0
    offset = 0
    try:
        while len(records) < limit and scanned < _MAX_RESEARCH_SCAN:
            batch = store.list_for_thread(
                thread_id=thread_id, actor_user_id=actor_user_id,
                limit=20, offset=offset)
            if not batch:
                break
            scanned += len(batch)
            older_seen = False
            for row in batch:
                if not isinstance(row, Mapping):
                    continue
                row_at = _utc_time(row.get("queried_at"))
                if row_at is None:
                    continue
                if row_at > cutoff_at:
                    records.append(dict(row))
                    if len(records) >= limit:
                        break
                else:
                    older_seen = True
            if len(batch) < 20 or older_seen:
                break
            offset += 20
    except Exception as exc:  # noqa: BLE001 — 补充证据读取失败按无补查处理
        _LOG.warning("supplementary research read failed thread=%s type=%s",
                     thread_id, type(exc).__name__)
    return records


def referenced_record_ids(plan_payload) -> list[str]:
    """冻结工作稿中明确引用的研究记录 id（路线与观察证据，去重保序）。"""
    ids: list[str] = []

    def add(value):
        if isinstance(value, str) and value.strip() and value.strip() not in ids:
            ids.append(value.strip())

    def walk(value):
        if isinstance(value, Mapping):
            for key, item in value.items():
                if key == "route_record_id":
                    add(item)
                elif key == "observation_ids" and isinstance(item, (list, tuple)):
                    for entry in item:
                        add(entry)
                else:
                    walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    walk(plan_payload)
    return ids


def _coordinate_evidence_names(plan_payload, records) -> list[str]:
    """冻结工作稿中“一侧是坐标、另一侧是地名”的地名（去重保序）。

    双向：路线记录端点是坐标/工作稿端点是地名，或路线记录端点是地名/
    工作稿端点是坐标（如模型直接写坐标），都按地名定向取回坐标证据。
    """
    by_id = {row.get("record_id"): row for row in records
             if isinstance(row, Mapping) and row.get("record_id")}
    try:
        plan = ActivityPlan.from_payload(plan_payload)
    except Exception:  # noqa: BLE001 — 非法历史载荷不做推断
        return []
    names: list[str] = []
    for day in plan.days:
        for item in day.items:
            if item.kind != "transport" or not item.route_record_id:
                continue
            endpoints = route_query_endpoints(by_id.get(item.route_record_id) or {})
            for side, place in (("origin", item.origin), ("destination", item.destination)):
                plan_name = place.name.strip() if place is not None and place.name else ""
                recorded = endpoints.get(side)
                recorded_name = recorded.strip() if isinstance(recorded, str) else ""
                recorded_is_coord = normalize_coordinate_text(recorded_name) is not None
                plan_is_coord = normalize_coordinate_text(plan_name) is not None
                if (not plan_is_coord and (recorded_is_coord or
                        (recorded_name != plan_name and any(c.isdecimal() for c in recorded_name)))):
                    candidate = plan_name
                elif not recorded_is_coord and plan_is_coord and recorded_name:
                    candidate = recorded_name
                else:
                    continue
                if candidate and candidate not in names:
                    names.append(candidate)
    return names


def load_report_research_records(store, thread_id, actor_user_id, plan_payload,
                                 *, cutoff=None, limit=_MAX_RESEARCH_RECORDS):
    """报告事实依据：冻结工作稿引用的证据优先，其余按冻结时点补充。

    - 明确引用的 ``record_id`` 必须取回：长会话里它们可能已不在最新一页
      窗口内，丢失会让已绑定的路线/项目证据在报告中变成“未核实”；
    - 坐标关联依赖的 POI 详情/地点解析证据按地名定向读取，分页不完整时
      不采信（:func:`coordinate_evidence_rows`）；
    - ``cutoff``（报告冻结时点）之后新增的记录不参与，后续研究不得改变
      已冻结报告的事实依据。
    """
    if store is None:
        return []
    records: list[dict] = []
    seen: set[str] = set()

    def append(rows):
        for row in rows or ():
            if not isinstance(row, Mapping):
                continue
            row = dict(row)
            identity = str(row.get("record_id") or id(row))
            if identity in seen:
                continue
            seen.add(identity)
            records.append(row)

    cutoff_at = _utc_time(cutoff) if cutoff is not None else None
    if cutoff is not None and cutoff_at is None:
        # 冻结时点存在但不可解析：fail-closed，不纳入任何记录。
        cutoff_at = datetime.min.replace(tzinfo=timezone.utc)

    def keep(row):
        if cutoff_at is None:
            return True
        row_at = _utc_time(row.get("queried_at"))
        # 缺失/非法时间戳无法证明早于冻结时点：fail-closed 不纳入。
        return row_at is not None and row_at <= cutoff_at

    referenced = referenced_record_ids(plan_payload)
    for start in range(0, len(referenced), 20):
        chunk = referenced[start:start + 20]
        try:
            append(row for row in (store.list_for_thread(
                thread_id=thread_id, actor_user_id=actor_user_id,
                record_ids=chunk, limit=20) or ()) if keep(row))
        except Exception as exc:  # noqa: BLE001 — 引用证据读取失败按缺失处理
            _LOG.warning("report evidence read failed thread=%s type=%s",
                         thread_id, type(exc).__name__)

    def lister(**filters):
        return store.list_for_thread(thread_id=thread_id, actor_user_id=actor_user_id,
                                     **filters)

    for name in _coordinate_evidence_names(plan_payload, records):
        try:
            rows, complete = coordinate_evidence_rows(lister, name, keep=keep)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("coordinate evidence read failed thread=%s type=%s",
                         thread_id, type(exc).__name__)
            continue
        if complete:
            append(rows)

    # 补充其余记录：newest-first 读取并跳过冻结时点之后的新增记录。扫描量有界
    # （引用证据与坐标证据已单独取回，补充信息可降级，不得退化为全表扫描）。
    offset, added, scanned = 0, 0, 0
    while added < limit and scanned < _MAX_RESEARCH_SCAN:
        try:
            batch = lister(limit=20, offset=offset)
        except Exception:  # noqa: BLE001
            break
        if not batch:
            break
        scanned += len(batch)
        before = len(records)
        append(row for row in batch if keep(row))
        added += len(records) - before
        if len(batch) < 20:
            break
        offset += 20
    return records


def predict_report_readiness(plan_payload, research_records):
    """返回工作稿作为报告来源的三态预测（不含报告目标核心要求）。"""
    if not plan_payload:
        return None
    try:
        plan = ActivityPlan.from_payload(plan_payload)
        records = list(research_records or ())
        facts = build_trip_facts(plan_payload, records)
        days = build_report_days(plan_payload, records, facts)
        assessment, details = assess_report(plan, days, goal=None, facts=facts)
    except Exception:  # noqa: BLE001 — 非合法/历史 payload 回退到工作稿自身判定
        return None
    return {
        "readiness": assessment,
        "reason": details.get("reason"),
        "conflicts": list(details.get("conflicts") or ()),
        "optional_conflicts": list(details.get("optional_conflicts") or ()),
        "route_time_conflicts": list(
            ((facts.get("route") or {}).get("route_time_conflicts") or ())),
        "route_coverage": route_coverage_summary(facts),
        "route_durations": point_route_durations((facts.get("route") or {}).get("rows")),
        # 工作台单一评估消费的报告侧事实：开放时间冲突与班次证据
        # 同时供报告与工作台 findings/pending 判定使用。
        "opening_conflicts": [
            {
                "day": day.get("day"),
                "activity_id": item.get("activity_id"),
                "title": item.get("title"),
                "message": item.get("opening_warning"),
                "optional": bool(item.get("optional")),
            }
            for day in days
            for item in (*day.get("items", ()), *day.get("inactive_items", ()))
            if item.get("opening_warning")
        ],
        "schedule_issues": list(
            ((facts.get("route") or {}).get("schedule_issues") or ())),
        "route_status": (facts.get("route") or {}).get("status"),
        "performance_unverified": [
            {
                "day": day.get("day"),
                "activity_id": item.get("activity_id"),
                "title": item.get("title"),
                "schedule_note": item.get("schedule_note"),
                "schedule_state": item.get("schedule_state"),
            }
            for day in days
            for item in (*day.get("items", ()), *day.get("inactive_items", ()))
            if item.get("schedule_note")
            and item.get("schedule_state") != "exhibition_only"
            and item.get("kind") in {"heritage", "poi", "optional"}
        ],
    }


def predict_thread_report_readiness(store, thread_id, actor_user_id, plan_payload,
                                   *, event_store=None):
    records = load_report_research_records(store, thread_id, actor_user_id, plan_payload)
    if event_store is not None:
        records = verify_provider_records(records, event_store)
    return predict_report_readiness(plan_payload, records)
