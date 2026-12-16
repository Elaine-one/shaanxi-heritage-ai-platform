"""报告就绪预测：直接复用报告层事实构建与三态评估，不另造口径。

工作稿来源本身（开放时间冲突、路线可信度、日期覆盖、返程）是否足以
生成完整报告，由 ``build_trip_facts`` + ``build_report_days`` +
``assess_report`` 决定；报告目标中的用户核心要求（include_heritage /
return 等）只在报告请求形成目标后评估，不属于这里。
"""
from __future__ import annotations

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.orchestration.simplified_report import (
    assess_report,
    build_report_days,
    build_trip_facts,
)

_MAX_RESEARCH_RECORDS = 200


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
    except Exception:  # noqa: BLE001 — 读模型降级，不阻断阅读/编辑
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


def predict_thread_report_readiness(store, thread_id, actor_user_id, plan_payload):
    return predict_report_readiness(
        plan_payload,
        load_thread_research_records(store, thread_id, actor_user_id),
    )
