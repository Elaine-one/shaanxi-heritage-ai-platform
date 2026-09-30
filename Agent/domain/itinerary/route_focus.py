"""收藏主线的有限选择契约；模型建议不代替真实路线可行性。"""
from dataclasses import dataclass

from Agent.domain.itinerary.travel_planning import TradeOffNote


def validate_focus_ids(draft, selected_ids):
    if not isinstance(selected_ids, (list, tuple)) or not selected_ids:
        raise ValueError("主线选择不能为空")
    if any(not isinstance(value, str) for value in selected_ids) or len(set(selected_ids)) != len(selected_ids):
        raise ValueError("主线选择格式不合法")
    allowed = {p.heritage_id for p in (draft.manual_preferences or draft.favorite_preferences)}
    if not set(selected_ids) <= allowed:
        raise ValueError("主线选择超出当前项目范围")
    if draft.manual_preferences and set(selected_ids) != allowed:
        raise ValueError("不能移除用户指定项目")
    return tuple(selected_ids)


def _short_text(value, max_length):
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise ValueError("主线说明不合法")
    return value.strip()


@dataclass(frozen=True)
class RouteFocusDecision:
    selected_ids: tuple[str, ...]
    summary: str
    omissions: tuple[TradeOffNote, ...]


def focus_from_payload(draft, payload):
    if not isinstance(payload, dict) or set(payload) != {"selected_ids", "omitted", "summary"}:
        raise ValueError("主线结果结构不合法")
    selected = validate_focus_ids(draft, payload["selected_ids"])
    by_id = {p.heritage_id: p for p in draft.favorite_preferences}
    remaining = set(by_id) - set(selected)
    if not isinstance(payload["omitted"], list) or len(payload["omitted"]) != len(remaining):
        raise ValueError("未采用项目说明不完整")
    notes = []
    for item in payload["omitted"]:
        if not isinstance(item, dict) or set(item) != {"heritage_id", "reason"}:
            raise ValueError("未采用项目说明结构不合法")
        value = item["heritage_id"]
        if not isinstance(value, str) or value not in remaining:
            raise ValueError("未采用项目说明超出范围或重复")
        remaining.remove(value)
        notes.append(TradeOffNote(
            kind="other", heritage_id=value, requires_confirmation=False,
            reason="主线偏好建议：「" + by_id[value].name + "」本次未纳入；" + _short_text(item["reason"], 200),
        ))
    return RouteFocusDecision(selected, _short_text(payload["summary"], 400), tuple(notes))
