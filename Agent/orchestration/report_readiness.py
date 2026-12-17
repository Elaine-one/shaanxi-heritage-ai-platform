"""报告就绪预测：直接复用报告层事实构建与三态评估，不另造口径。

工作稿来源本身（开放时间冲突、路线可信度、日期覆盖、返程）是否足以
生成完整报告，由 ``build_trip_facts`` + ``build_report_days`` +
``assess_report`` 决定；报告目标中的用户核心要求（include_heritage /
return 等）只在报告请求形成目标后评估，不属于这里。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from Agent.core.contracts import EventType
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.orchestration.simplified_report import (
    assess_report,
    build_report_days,
    build_trip_facts,
)

_MAX_RESEARCH_RECORDS = 200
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
    必须用同 run 的成功 TOOL_RESULT 事件按工具名/时间一对一配对后才能
    计为 provider 核验；缺事件存储或无法唯一配对时保持未核实。
    """
    records = list(records or ())
    if not records:
        return records
    successful: dict[str, list[tuple[datetime, str, str]]] = {}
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
                        or payload.get("reconciled") is True or event_at is None):
                    continue
                successful.setdefault(run_id, []).append((event_at, call_id, name))
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in records:
        run_id = str(row.get("run_id") or "")
        source = str(row.get("source") or row.get("tool_name") or "")
        if run_id and source:
            groups.setdefault((run_id, source), []).append(row)
    for (run_id, source), rows in groups.items():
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
    for row in records:
        row.setdefault("provider_verified", False)
        row.setdefault("provider_tool_call_id", None)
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
    }


def predict_thread_report_readiness(store, thread_id, actor_user_id, plan_payload,
                                   *, event_store=None):
    records = load_thread_research_records(store, thread_id, actor_user_id)
    if event_store is not None:
        records = verify_provider_records(records, event_store)
    return predict_report_readiness(plan_payload, records)
