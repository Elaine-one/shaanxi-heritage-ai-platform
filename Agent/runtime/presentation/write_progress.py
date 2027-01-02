"""从业务回执保留最小公开事实，不把工具正常返回等同于成功写入。"""
from collections.abc import Mapping

from Agent.core.contracts import EventType
from Agent.core.contracts.planning_fields import FIELD_LABELS
from Agent.runtime.tooling.tool_names import (
    EDIT_TOOL_NAMES, START_PLANNING_TOOL, UPDATE_DRAFT_TOOL, WORKING_VIEW_MUTATION_TOOLS,
)


def write_progress(result) -> dict | None:
    """随既有结果事件持久化，仅投影已知类型，不转发工具提供的文案或标识。"""
    if result.name not in WORKING_VIEW_MUTATION_TOOLS:
        return None
    if not result.ok:
        if isinstance(result.details, Mapping) and result.details.get("executed") is False:
            return {"effect": "blocked"}
        return None
    data = result.content
    if not isinstance(data, Mapping):
        return None
    if result.name in EDIT_TOOL_NAMES:
        if data.get("saved") is True and data.get("working_revision_id"):
            return {"effect": "edited"}
    elif result.name == "save_travel_report":
        if data.get("saved") is True and data.get("artifact_id"):
            return {"effect": "reported"}
    elif result.name in (START_PLANNING_TOOL, UPDATE_DRAFT_TOOL):
        if (data.get("ok") is not True or not data.get("draft_id")
                or type(data.get("version")) is not int or data["version"] < 1):
            return None
        impact = data.get("requirements_impact")
        if result.name == START_PLANNING_TOOL:
            if type(data.get("created")) is not bool:
                return None
            if data["created"]:
                effect = "created"
            elif isinstance(impact, Mapping) and impact:
                effect = "updated"
            else:
                effect = "existing"
        else:
            if type(data.get("changed")) is not bool:
                return None
            effect = "updated" if data["changed"] else "unchanged"
        changed = impact.get("changed_fields") if isinstance(impact, Mapping) else None
        # 只公开受控字段名。无归属的拒收不能被后续任意一次写入消解。
        unresolved = set()
        unscoped = False
        for group in ("rejected", "needs_confirmation"):
            items = data.get(group) or ()
            if not isinstance(items, (list, tuple)):
                unscoped = True
                continue
            for item in items:
                key = item.get("field") if isinstance(item, Mapping) else None
                if isinstance(key, str) and key in FIELD_LABELS:
                    unresolved.add(key)
                else:
                    unscoped = True
        return {
            "effect": effect, "version": data["version"],
            "changed": [k for k in FIELD_LABELS if isinstance(changed, (list, tuple)) and k in changed],
            "rejected": [k for k in FIELD_LABELS if k in unresolved],
            "partial": bool(unresolved or unscoped),
            "unscoped": unscoped,
        }
    return None


_FACTS = {
    "created": "已创建行程草案",
    "existing": "已沿用已有的行程草案，没有另建",
    "updated": "已更新行程需求",
    "unchanged": "这次核对未修改行程需求",
    "edited": "行程修改已保存",
    "reported": "攻略已保存",
    "blocked": "有操作未执行",
}


def _fields(names):
    labels = "、".join(label for field, label in FIELD_LABELS.items() if field in names)
    return f"（{labels}）" if labels else ""


def interrupted_progress(rows) -> str:
    """覆盖整个 Run，包括提问前的写入。缺回执时不能从调用意图推断结果。"""
    pending = set()
    facts = {}
    # 一次 Run 绑定一个会话、一份需求草案。按字段比较提交版本而非
    # 文案或工具返回顺序，同版本的拒收不能被复用回执或旧版重放覆盖。
    changed_at = {}
    pending_at = {}
    unscoped = False
    for row in rows:
        data = row.payload
        if row.type is EventType.REPORT_SAVED and data.get("artifact_id"):
            facts[_FACTS["reported"]] = None
        if row.type not in (EventType.TOOL_CALL, EventType.TOOL_RESULT):
            continue
        name = data.get("name")
        if name not in WORKING_VIEW_MUTATION_TOOLS:
            continue
        key = (data.get("tool_round"), data.get("tool_call_id"), name)
        pending.add(key)
        if row.type is EventType.TOOL_CALL:
            continue
        progress = data.get("write_progress")
        if not isinstance(progress, Mapping):
            continue
        effect = progress.get("effect")
        if effect not in _FACTS or data.get("ok") is not (effect != "blocked"):
            continue
        pending.discard(key)
        fact = _FACTS[effect]
        version = progress.get("version")
        versioned = type(version) is int and version > 0
        if effect == "updated":
            for field in progress.get("changed") or ():
                if field in FIELD_LABELS:
                    changed_at[field] = max(changed_at.get(field, 0), version if versioned else 0)
        if progress.get("partial") is True:
            fields = progress.get("rejected") or ()
            unscoped |= bool(progress.get("unscoped") or not fields)
            for field in fields:
                if field in FIELD_LABELS:
                    # 旧事件没有版本，保守保留，不能推断其与新事件的先后。
                    pending_at[field] = max(pending_at.get(field, 0),
                                            version if versioned else float("inf"))
        facts[fact] = None
    if not facts and not pending:
        return ""
    outstanding = {k for k, v in pending_at.items() if v >= changed_at.get(k, 0)}
    if changed_at:
        facts.pop(_FACTS["updated"])
        facts["已更新行程需求" + _fields(changed_at)] = None
    partial = bool(outstanding or unscoped)
    if partial:
        prefix = "后续或同批部分要求" if outstanding.intersection(changed_at) else "部分要求"
        facts[prefix + "未采纳或仍待确认" + _fields(outstanding)] = None
    summary = "；".join(facts)
    if pending:
        summary += ("；" if summary else "") + "有操作未能确认结果，请先核对当前记录，避免重复提交"
    elif partial:
        summary += "。请核对这些信息，需要补充时再告诉我"
    else:
        summary += "。如需继续，请告诉我还要处理什么"
    return f"本次处理已中断。{summary}。"
