"""读取当前行程并按需求版本和工作修订提交逐项编辑。"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import date, timedelta
import json
import logging
import re
from uuid import uuid4

from pydantic import ValidationError

from Agent.core.contracts import ErrorCode, RevisionStatus, ToolDescriptor
from Agent.core.contracts.immutable import unfreeze_json
from Agent.core.contracts.tool_receipts import EDIT_RECEIPT_KEY, EditReceipt
from Agent.domain.itinerary.visit_scope import VisitScope
from Agent.domain.itinerary.activity_plan import (
    Activity, ActivityPlan, Day, Place, PlaceIdentityConflict, PositionChainConflict,
    REQUIRED_ROUTE_MEASUREMENT_MODES, _schedule_stop_compatible,
)
from Agent.domain.itinerary.route_timing import route_schedule_issues, schedule_evidence_issues
from Agent.domain.itinerary.place_identity import normalize_coordinate_text
from Agent.domain.research.freshness import record_freshness, record_is_stale
from Agent.domain.research.usability import (coordinate_evidence_rows, coordinates_for_name, record_evidence_text,
    normalize_route_transport_mode, route_endpoint_coordinates,
    route_endpoint_compatible, route_endpoint_raw_text, route_evidence_purpose,
    route_observation_usable, route_precision_issue, route_query_endpoints)
from Agent.domain.itinerary.working_plan import working_snapshot, working_view
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.core.contracts import HarnessRuntimeError
from Agent.runtime.tooling.tool_names import EDIT_TOOL_BY_OPERATION, READ_WORKING_DRAFT
from Agent.runtime.tooling.tools import AsyncTool
from Agent.domain.planning_draft.edit_outcome import (
    call_targets,
    classify_failure,
    failure_targets,
)

_LOG = logging.getLogger(__name__)

#: 参数缺省哨兵：区分"模型没传"与"显式传 null"（后者表示首次无工作版本）。
_UNSET = object()


def _error(code, message, *, details=None):
    return HarnessRuntimeError.from_error(code=code, message=message, details=details)


#: 交通方式别名 → 活动枚举（研究查询词汇与活动枚举的精确同义映射；
#: 非法值不由别名表处理，仍由校验器报出合法取值）。
_TRANSPORT_MODE_ALIASES = {
    "self_driving": "driving",
    "public_transport": "public_transit",
    "transit": "public_transit",
}


def _cancel(check):
    if check():
        raise _error(ErrorCode.RUN_CANCELLED, "工作稿修改已取消")


async def _enrich_opening_hours(by_day, current_plan, poi):
    """按 place_id 补营业时间原文：只拉取新增或变化的 POI，已有值直接复用。

    写路径不应为一次局部编辑重查全量地点：历史实现每次 update_activity
    都顺序请求全部 place_id 的详情，单个编辑耗时 6–10 秒，并行编辑时
    触发 15 秒工具超时。这里复用当前工作稿已保存的 provider 原文，只对
    新出现/被改写的 place_id 并发补全，并设总预算；补全失败不阻断落稿。
    """
    known_hours: dict[str, str] = {}
    for day in getattr(current_plan, "days", ()) or ():
        for item in getattr(day, "items", ()) or ():
            place = getattr(item, "place", None)
            if place is None:
                continue
            pid = getattr(place, "place_id", None)
            hours = getattr(place, "opening_hours", None)
            if isinstance(pid, str) and pid.strip() and isinstance(hours, str) and hours:
                known_hours.setdefault(pid.strip(), hours)

    pending: dict[str, list[dict]] = {}
    for day in by_day.values():
        for item in day.get("items") or []:
            place = item.get("place")
            if not isinstance(place, dict):
                continue
            pid = place.get("place_id")
            if not isinstance(pid, str) or not pid.strip():
                continue
            pid = pid.strip()
            incoming = place.get("opening_hours")
            known = known_hours.get(pid)
            if known and (not incoming or incoming == known):
                place["opening_hours"] = known
                continue
            pending.setdefault(pid, []).append(place)
    if not pending:
        return

    semaphore = asyncio.Semaphore(6)

    async def fetch(pid):
        async with semaphore:
            try:
                detail = await asyncio.wait_for(poi.get_poi_detail(pid), timeout=3.0)
            except Exception:  # noqa: BLE001 — 补时段失败不阻断落稿
                return pid, ""
            hit = getattr(detail, "hit", None)
            hours = getattr(hit, "opening_hours", "") if hit is not None else ""
            return pid, hours if isinstance(hours, str) else ""

    tasks = [asyncio.create_task(fetch(pid)) for pid in pending]
    try:
        done, unfinished = await asyncio.wait(tasks, timeout=5.0)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    for task in unfinished:
        task.cancel()
    if unfinished:
        await asyncio.gather(*unfinished, return_exceptions=True)
    for task in done:
        try:
            pid, hours = task.result()
        except Exception:  # noqa: BLE001 — 单个详情失败不影响其它地点
            continue
        if hours:
            for place in pending.get(pid, ()):
                place["opening_hours"] = hours


def read_working_draft_descriptor():
    return ToolDescriptor(name=READ_WORKING_DRAFT,
        description="读取当前会话不可变工作版本、需求版本、统一活动和待核实项；不启动排程或生成报告。同一 Run 内工作稿未变化时重复调用只返回版本标识与不变说明（不重复注入完整正文）；先前结果被上下文折叠且确需查看完整正文时传 force=true 重新读取一次。",
        input_schema={"type": "object", "properties": {
            "force": {"type": "boolean", "description": "为 true 时忽略本次运行内的不变缓存，重新返回完整工作稿正文。"},
        }, "additionalProperties": False},
        timeout_seconds=10, idempotent=True, finalization=True, recovery_safe=True)


def build_read_working_draft_tool(resolver, place_scope_provider=None,
                                  report_readiness_provider=None):
    async def read(*, actor_user_id=None, thread_id=None, force=False):
        if not actor_user_id or not thread_id:
            raise _error(ErrorCode.VALIDATION_ERROR, "缺少可信的会话执行上下文")
        persistence = resolver().persistence
        draft, plan, revision, itinerary = working_snapshot(
            persistence.planning_store, persistence.plan_store, thread_id, actor_user_id)
        scope = (place_scope_provider(
            thread_id=thread_id, actor_user_id=actor_user_id, plan=itinerary)
            if place_scope_provider is not None else None)
        prediction = (report_readiness_provider(
            thread_id=thread_id, actor_user_id=actor_user_id,
            plan_payload=revision.payload if revision is not None else None)
            if report_readiness_provider is not None and revision is not None else None)
        return working_view(draft, plan, revision, itinerary, place_scope=scope,
                            report_prediction=prediction)
    return AsyncTool(read_working_draft_descriptor(), read)


#: 六个编辑工具共享的规则（各工具说明后缀，单一来源防漂移）。
_EDIT_COMMON_RULES = (
    "活动字段见 schema；新活动不要传 activity_id（服务端生成）。"
    "核心交通/非遗/地点活动尽量写 start_time（HH:MM 建议开始时刻）或 time_note"
    "（无具体时刻时的建议时段/待核实原因）；不要因为用户未定日期就把时间留空，"
    "也不得虚构已确认班次、演出场次或开放时间。"
    "版本参数可省略：服务端按本 Run 最近读取/保存的版本自动对齐，显式传入时做 CAS 校验。"
    "heritage/route 证据可省略：服务端按本会话查询记录自动关联（仅唯一匹配时）；显式传入时严格校验。"
    "成功回执含 working_revision_id、requirements_version、change_summary 与 saved_statement。"
)


def _edit_item_schema(properties, *, require_day: bool = False):
    # 新活动的 activity_id 由服务端生成：replace/add 的 item 不暴露该字段，
    # 避免模型自造编号后被后端按“引用已有活动”拒绝。
    item = {"type": "object", "properties": {**properties,
            "day_index": {"type": "integer", "minimum": 1},
            "position": {"type": "integer", "minimum": 0}},
            "required": ["day_index", "kind", "title"] if require_day else ["kind", "title"],
            "additionalProperties": False}
    return item


def _activity_input_schema():
    """只精简生成器注解，保留字段名、描述、引用和所有校验条件。"""
    schema = Activity.model_json_schema()
    schema["$defs"].pop("Provenance", None)
    for model in (schema, *schema["$defs"].values()):
        model.pop("title", None)
        for prop in model.get("properties", {}).values():
            prop.pop("title", None)
            if prop.get("default") is None:
                prop.pop("default", None)
    return schema


def edit_working_draft_descriptors():
    """六个编辑工具的描述符（内部分别绑定 replace_days/add/update/remove/reorder/move）。"""
    schema = _activity_input_schema()
    properties = {key: value for key, value in schema["properties"].items()
                  if key not in {"provenance", "activity_id"}}
    # mode 枚举在 wire 层同时接受研究查询词汇别名（self_driving/public_
    # transport/transit）：执行器校验放行后，proposal 在入域校验前把别名
    # 精确归一为 canonical（_TRANSPORT_MODE_ALIASES）。
    properties["mode"] = {
        "description": properties["mode"].get("description"),
        "anyOf": [
            {"type": "string", "enum": ["driving", "walking", "bicycling",
                                        "public_transit", "rail", "flight",
                                        "self_driving", "public_transport",
                                        "transit"]},
            {"type": "null"},
        ],
    }
    properties["heritage_id"] = {**properties.get("heritage_id", {}), "description": (
        "非遗项目稳定编号（仅 kind=heritage）。手选/收藏项目可直接写入；"
        "查询得到的项目由服务端自动关联本会话查询记录，无法唯一匹配时必须提供 observation_ids。")}
    properties["observation_ids"] = {**properties.get("observation_ids", {}), "description": (
        "可选研究记录 ID。省略时服务端按本会话查询记录自动关联（仅唯一匹配）；"
        "显式传入时必须包含同一 heritage 项目的知识查询记录。")}
    properties["lodging_arrangement"] = {**properties.get("lodging_arrangement", {}), "description": (
        "仅 lodging 可用：hotel=具体酒店（需 place）；area=住宿区域/城市（可不填具体地点）；"
        "self_arranged=自行安排；none=当晚无需住宿（如夜车/返程），不是通用的行程结束说明。"
        "返抵出发地后行程自然结束，不要另建 lodging 活动写“行程结束”。"
        "省略时按地点证据保守派生。")}
    properties["nights"] = {**properties.get("nights", {}), "description": (
        "仅 lodging：连续覆盖晚数（默认 1）；连住同处可写 nights=2，不必逐晚重复条目。")}
    item = _edit_item_schema(properties)
    version_props = {
        "expected_draft_version": {"type": "integer", "minimum": 1,
            "description": "可选；省略时按本 Run 最近读取/保存的版本对齐。"},
        "expected_revision_id": {"type": ["string", "null"], "minLength": 1,
            "description": "可选；省略时按本 Run 最近读取/保存的 working_revision_id 对齐；显式传入时按 CAS 校验（首次保存可传 null）。"},
    }
    base = {"timeout_seconds": 15, "idempotent": False,
            "mutation_scope": "working_plan", "finalization": True}
    defs = schema.get("$defs", {})
    revision_id_prop = {"type": "string"}
    descriptors = [
        ToolDescriptor(name="replace_itinerary_days", description=(
            "整日替换：提交若干天的完整安排（days 数组），只替换显式列出的日期。"
            "首次排程可先保存可用框架，但核心交通/非遗/地点活动应尽量带建议时间"
            "（start_time 或 time_note）；保存后按回执缺口继续补齐，不要停在粗糙框架。"
            "被拒绝时按反馈修正错误项，可先提交能衔接的已排部分。"
            + _EDIT_COMMON_RULES),
            input_schema={"type": "object", "$defs": defs, "properties": {
                **version_props,
                "round_trip_required": {"type": "boolean", "description": (
                    "仅受托返回出发地时设 true，"
                    "用户明确单程、往返自理或只规划指定区间时设 false；未传沿用当前值。")},
                "days": {"type": "array", "description": 'JSON 日列表数组，例如：[{"day_index":1,"items":[{"kind":"rest","title":"午间休息"}]}]', "minItems": 1, "maxItems": 366, "items": {
                    "type": "object", "properties": {"day_index": {"type": "integer", "minimum": 1},
                        "plan_date": {"type": ["string", "null"]}, "theme": {"type": "string", "maxLength": 300},
                        "items": {"type": "array", "items": item, "maxItems": 100}},
                    "required": ["day_index", "items"], "additionalProperties": False}},
            }, "required": ["days"], "additionalProperties": False},
            **base),
        ToolDescriptor(name="add_activities", description=(
            "批量新增活动：activities 数组，每项带完整活动字段与 day_index（单个活动也用本工具，数组放一项）；"
            "在已有框架上逐日补充时用；保存后按回执 delivery.arrangement_gaps 继续补齐核心时间/地点，"
            "不要保存框架后直接收尾。" + _EDIT_COMMON_RULES),
            input_schema={"type": "object", "$defs": defs, "properties": {
                **version_props,
                "day_index": {"type": "integer", "minimum": 1},
                "activities": {"type": "array", "description": "JSON 活动数组（不是序列化字符串）。", "items": item, "minItems": 1, "maxItems": 100},
            }, "required": ["activities"], "additionalProperties": False},
            **base),
        ToolDescriptor(name="update_activity", description=(
            "修改单个活动：用 activity_id 定位，只为该活动提供变化字段；不要为改一处重建整天。"
            "activity_id 必须是 read_working_draft 返回的完整 UUID，不要截断。"
            "同日多项联动改时用 related_times 一次提交，按最终安排整体验证。"
            "分开的调用逐条校验和保存，不能靠后续调用修复中间冲突。"
            + _EDIT_COMMON_RULES),
            input_schema={"type": "object", "$defs": defs, "properties": {
                **version_props, **properties,
                "activity_id": revision_id_prop,
                "related_times": {
                    "type": "array", "minItems": 1, "maxItems": 99,
                    "description": "同一天其他活动的完整 ID 和新开始时刻。保留各自时长、顺序及证据。",
                    "items": {"type": "object", "additionalProperties": False,
                              "properties": {"activity_id": {"type": "string", "minLength": 1},
                                             "start_time": {"type": "string"}},
                              "required": ["activity_id", "start_time"]}},
                "day_index": {"type": "integer", "minimum": 1},
            }, "required": ["activity_id"], "additionalProperties": False},
            **base),
        ToolDescriptor(name="remove_activities", description=(
            "删除活动：activity_ids 批量删除，或 activity_id 单个。" + _EDIT_COMMON_RULES),
            input_schema={"type": "object", "properties": {
                **version_props,
                "activity_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "activity_id": revision_id_prop,
                "day_index": {"type": "integer", "minimum": 1},
            }, "additionalProperties": False,
                "anyOf": [{"required": ["activity_ids"]}, {"required": ["activity_id"]}]},
            **base),
        ToolDescriptor(name="reorder_activities", description=(
            "调整某天内全部活动顺序：day_index + activity_ids 按新顺序全量列出该日全部活动。"
            + _EDIT_COMMON_RULES),
            input_schema={"type": "object", "properties": {
                **version_props,
                "day_index": {"type": "integer", "minimum": 1},
                "activity_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            }, "required": ["day_index", "activity_ids"], "additionalProperties": False},
            **base),
        ToolDescriptor(name="move_activity", description=(
            "跨天移动单个活动：activity_id 定位，target_day_index 目标日，position 可选。"
            + _EDIT_COMMON_RULES),
            input_schema={"type": "object", "properties": {
                **version_props,
                "activity_id": revision_id_prop,
                "day_index": {"type": "integer", "minimum": 1},
                "target_day_index": {"type": "integer", "minimum": 1},
                "position": {"type": "integer", "minimum": 0},
            }, "required": ["activity_id", "target_day_index"], "additionalProperties": False},
            **base),
    ]
    return tuple(descriptors)


def _contains_identity(value, identity):
    if isinstance(value, Mapping):
        return value.get("heritage_id") == identity or any(_contains_identity(x, identity) for x in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_identity(x, identity) for x in value)
    return False


def _is_project_record(row):
    # Historical observations remain valid evidence; the retired tool is never registered.
    return bool(row and row.get("source", row.get("tool_name")) in {
        "query_heritage_graph", "search_heritage_knowledge", "query_heritage"})


def _heritage_query_record_ids(persistence, draft, actor, heritage_id):
    """本会话/owner 内实际查询过该项目的记录（供错误修复路径直接引用）。

    只做来源定位，不把"名称相似"或"同地区"当成该项目；精确结构匹配仍由
    ``_contains_identity`` 完成，并且读侧 store 已限定 thread/owner。
    """
    lister = getattr(persistence.research_store, "list_for_thread", None)
    if lister is None:
        return []
    rows = lister(thread_id=draft.thread_id, actor_user_id=actor, limit=20,
                  query_text=heritage_id)
    return [row["record_id"] for row in rows
            if _is_project_record(row)
            and _contains_identity(row.get("result"), heritage_id)]



#: 路线记录的最大扫描量（自动绑定按工具过滤分页，读到不足一页即停）。
_MAX_EVIDENCE_SCAN = 200


class _RouteEvidence:
    """一次编辑内共享的路线和坐标证据缓存，避免逐活动重复查询。

    每个地名按工具分页读取研究记录（:func:`coordinate_evidence_rows`）：
    读尽才采信；出现多个坐标或达到读取上限时保守返回 ``None``，不凭已读
    首页认定唯一。
    """

    def __init__(self, persistence, draft, actor):
        self._store = getattr(persistence, "research_store", None)
        self._thread_id = draft.thread_id
        self._actor = actor
        self._rows: dict[str, list] = {}
        self._coords: dict[str, str | None] = {}
        self._routes = None

    def routes(self):
        if self._routes is None:
            self._routes = self._read_routes()
        return self._routes

    def _read_routes(self):
        rows = []
        try:
            for offset in range(0, _MAX_EVIDENCE_SCAN, 20):
                batch = self._store.list_for_thread(
                    thread_id=self._thread_id, actor_user_id=self._actor,
                    tool_name="lookup_travel_route", limit=20, offset=offset) or ()
                rows.extend(batch)
                if len(batch) < 20:
                    return rows
        except Exception:  # noqa: BLE001 — 无法读尽时不推断唯一性，仍可显式引用。
            return []
        return []

    def coordinate(self, name):
        if not isinstance(name, str) or not name.strip():
            return None
        name = name.strip()
        if name not in self._coords:
            coords = coordinates_for_name(self.details(name), name)
            self._coords[name] = next(iter(coords)) if len(coords) == 1 else None
        return self._coords[name]

    def matches(self, recorded, expected):
        return route_endpoint_compatible(recorded, expected, lookup=self.coordinate, details=self.details)

    def details(self, name):
        if name not in self._rows:
            self._rows[name] = self._resolve(name)
        return self._rows[name]

    def _resolve(self, name):
        lister = getattr(self._store, "list_for_thread", None)
        if lister is None:
            return []

        def bound(**filters):
            return lister(thread_id=self._thread_id, actor_user_id=self._actor, **filters)

        try:
            rows, complete = coordinate_evidence_rows(bound, name)
            return rows if complete else []
        except Exception:  # noqa: BLE001 — 证据读取失败按缺失处理（保守不绑定）
            return []


#: 能绑定 lookup_travel_route 测量的活动方式 → provider 查询方式。
#: 步行/骑行/航班没有对应测量工具（provider 只产出自驾/公共交通），不得借用
#: 自驾或公交测量冒充自身耗时；铁路同样不得借用综合公交估算（车次与时长
#: 以 12306 为准），因此不在此映射内。
_ROUTE_QUERY_MODE = {"driving": "self_driving",
                     "public_transit": "public_transport"}


def _auto_route_record_id(data, evidence):
    """Find one unambiguous in-thread route measurement matching this transport.

    Returns None when no record matches or when multiple distinct queries
    disagree (ambiguity must never bind an unproven record).
    """
    if isinstance(data.get("schedule"), Mapping):
        return None
    expected_mode = _ROUTE_QUERY_MODE.get(data.get("mode"))
    if expected_mode is None:
        return None
    origin = data.get("origin") if isinstance(data.get("origin"), Mapping) else {}
    dest = data.get("destination") if isinstance(data.get("destination"), Mapping) else {}
    expected_origin, expected_dest = origin.get("name"), dest.get("name")
    if not expected_origin or not expected_dest:
        return None
    matches, signatures = [], set()
    for row in evidence.routes():
        if (not isinstance(row, Mapping) or not route_observation_usable(row)
                or (record_freshness(row) or {}).get("state") != "fresh"):
            continue
        query = row.get("query")
        if not isinstance(query, Mapping):
            continue
        if normalize_route_transport_mode(query.get("transport_mode"),
                                          default="self_driving") != expected_mode:
            continue
        if route_precision_issue(row, expected_origin, expected_dest):
            continue
        endpoints = route_query_endpoints(row)
        # 端点以 provider 实际解析结果为准：查询原文微调不算新查询，但
        # 同名地点被解析到别的城市时不能被当成同一段路线。
        if not (evidence.matches(endpoints.get("origin"), expected_origin)
                and evidence.matches(endpoints.get("destination"), expected_dest)):
            continue
        matches.append(row)
        signatures.add((endpoints["origin"], endpoints["destination"],
                        route_endpoint_coordinates(row)))
    if not matches or len(signatures) != 1:
        return None
    return matches[0].get("record_id")


def _auto_bind_observations(persistence, draft, actor, data, evidence,
                            *, include_route=True):
    """Bind unambiguous evidence from this thread when the model omitted IDs.

    Explicit IDs are never overridden. Missing or ambiguous evidence is left
    unbound so validation answers with the available record IDs / guidance.
    """
    if (not data.get("observation_ids") and data.get("kind") == "heritage"
            and data.get("heritage_id")):
        ids = _heritage_query_record_ids(
            persistence, draft, actor, str(data["heritage_id"]))
        if ids:
            data["observation_ids"] = [ids[0]]
    if (include_route and data.get("kind") == "transport"
            and not data.get("route_record_id") and not data.get("schedule")):
        route_id = _auto_route_record_id(data, evidence)
        if route_id:
            data["route_record_id"] = route_id
            observations = list(data.get("observation_ids") or ())
            if route_id not in observations:
                observations.append(route_id)
            data["observation_ids"] = observations


def _heritage_source_error(item, *, day_index, position, available, provided):
    """复用 VALIDATION_ERROR，附带可直接执行的活动位置、字段与真实记录 ID。"""
    location = []
    if day_index is not None:
        location.append(f"第 {day_index} 天")
    if position is not None:
        location.append(f"第 {position} 个活动")
    where = "、".join(location) or "当前活动"
    quoted = "、".join(available[:3])
    if not provided:
        problem = "缺少 observation_ids"
        step = (f"把 {quoted} 中至少一个 record_id 填入该活动的 observation_ids 后重试"
                if quoted else
                f"先调用 query_heritage_graph(mode=\"projects\", heritage_id=\"{item.heritage_id}\") 取得真实记录，"
                "再把返回的 research_record_status.record_id 填入 observation_ids 后重试")
    else:
        provided_list = "、".join(provided[:3])
        problem = (f"observation_ids（{provided_list}）中没有任何项目知识查询 "
                   "记录包含该项目")
        step = (f"改用本会话包含该项目的记录 {quoted}（填入 observation_ids）"
                if quoted else
                f"先调用 query_heritage_graph(mode=\"projects\", heritage_id=\"{item.heritage_id}\") 取得真实记录，"
                "再把返回的 research_record_status.record_id 填入 observation_ids")
    message = (f"非遗活动「{item.title}」（{item.heritage_id}，{where}）来源不合法："
               f"{problem}，且它不是手选/收藏项目。{step}；只写 heritage_id 或引用其他项目的记录都不行。")
    details = {
        "kind": "heritage_source_missing" if not provided else "heritage_source_mismatch",
        "activity": {"day_index": day_index, "position": position,
                     "title": item.title, "heritage_id": item.heritage_id},
        "missing_field": "observation_ids",
        "provided_observation_ids": list(provided),
        "available_query_record_ids": available[:3],
        "allowed_sources": ["manual_preference", "favorite_preference",
                            "knowledge_observation"],
        "next_step": step,
    }
    raise _error(ErrorCode.VALIDATION_ERROR, message, details=details)


def _route_endpoint_mismatch_detail(record, side, expected, evidence):
    """定位具体失败的路线端点并给出原因；不改变端点身份判定的严格性。"""
    resolved = route_query_endpoints(record).get(side)
    if evidence.matches(resolved, expected):
        return None
    raw_text = route_endpoint_raw_text(record, side)
    reason = "endpoint_mismatch"
    next_step = "确认该端点的实际地点与活动一致；必要时重新查询与当前起终点一致的路线。"
    resolved_coord = normalize_coordinate_text(resolved)
    expected_coord = normalize_coordinate_text(expected)
    if resolved_coord is not None and expected_coord is None:
        expected_evidence = evidence.coordinate(expected)
        if expected_evidence is None:
            reason = "coordinate_evidence_missing"
            next_step = (
                f"「{expected}」缺少唯一坐标证据：先调用 amap_maps_search_detail 或 "
                "lookup_travel_location 核实该地点坐标并与路线记录端点一致；"
                "无法唯一核实就不要绑定该路线，保留未测量状态。")
        else:
            reason = "coordinate_mismatch"
            next_step = (
                f"活动地点「{expected}」核实坐标为 {expected_evidence}，与路线端点 "
                f"{resolved} 不一致；请改用端点一致的路线记录，或不要绑定该路线。")
    elif (isinstance(raw_text, str) and raw_text != resolved
          and normalize_coordinate_text(raw_text) is None
          and normalize_coordinate_text(resolved) is None):
        reason = "provider_name_mismatch"
        next_step = (
            f"provider 将「{raw_text}」解析为「{resolved}」；若确为同一地点，"
            "先通过 amap_maps_search_detail 或 lookup_travel_location 核实坐标一致，"
            "或把活动端点改用 provider 解析后的地点名后再绑定。")
    return {"endpoint": side, "expected": expected, "recorded": resolved,
            "raw_text": raw_text, "reason": reason, "next_step": next_step}


def _validate_observations(persistence, draft, actor, item, *, evidence,
                           day_index=None, position=None, previous_route_id=None):
    store = persistence.research_store
    try:
        store.validate_ids(thread_id=draft.thread_id, actor_user_id=actor,
                           record_ids=item.observation_ids)
    except HarnessRuntimeError as exc:
        if exc.code is not ErrorCode.VALIDATION_ERROR:
            raise
        # 引用校验发生在具体活动上下文之外；补上日/序号/标题，模型才能定位
        # 是哪条活动的 observation_ids 编错了。
        details = dict(exc.error.details or {})
        details.setdefault("kind", "research_record_reference")
        details["activity"] = {"day_index": day_index, "position": position,
                               "title": item.title, "kind": item.kind}
        raise _error(ErrorCode.VALIDATION_ERROR, exc.error.message,
                     details=details) from None
    preferences = (*draft.manual_preferences, *draft.favorite_preferences)
    if item.kind == "heritage" and not any(p.heritage_id == item.heritage_id for p in preferences):
        records = [store.get_owned_record(thread_id=draft.thread_id, actor_user_id=actor, record_id=key)
                   for key in item.observation_ids]
        if not any(_is_project_record(row) and _contains_identity(row["result"], item.heritage_id)
                   for row in records):
            _heritage_source_error(item, day_index=day_index, position=position,
                available=_heritage_query_record_ids(persistence, draft, actor, item.heritage_id),
                provided=item.observation_ids)
    if item.route_record_id:
        record = store.get_owned_record(thread_id=draft.thread_id, actor_user_id=actor, record_id=item.route_record_id)
        freshness = (record_freshness(record) or {}).get("state")
        if (item.route_record_id != previous_route_id and record
                and record.get("tool_name") == "lookup_travel_route" and freshness != "fresh"):
            stale = freshness == "stale"
            reason = "路线测量已过期" if stale else "路线测量时间无法核实"
            raise _error(ErrorCode.VALIDATION_ERROR, reason + "，请重新查询。",
                         details={"kind": "route_record_stale" if stale else "route_time_unknown",
                                  "route_record_id": item.route_record_id,
                                  "next_step": "重新调用 lookup_travel_route，或暂不绑定测量。"})
        query = record["query"] if record else {}
        # 只有 driving/public_transit 有对应 provider 测量方式；步行/骑行/
        # 铁路/航班没有可绑定的路线测量，不得借用自驾/公交记录（铁路车次
        # 与时长以 12306 为准，综合公交估算不是铁路车程）。
        expected_mode = _ROUTE_QUERY_MODE.get(item.mode)
        expected = {"origin": item.origin.name, "destination": item.destination.name,
                    "transport_mode": expected_mode or item.mode}
        resolved = route_query_endpoints(record) if record else {}
        recorded = {"tool_name": record["tool_name"] if record else None,
                    "origin": resolved.get("origin") or query.get("origin"),
                    "destination": resolved.get("destination") or query.get("destination"),
                    "transport_mode": normalize_route_transport_mode(
                        query.get("transport_mode"), default="self_driving")}
        side = route_precision_issue(record, item.origin.name, item.destination.name) if record else None
        if side:
            raise _error(ErrorCode.VALIDATION_ERROR,
                "路线只定位到行政区域，无法证明具体地点间的接驳耗时。",
                details={"kind": "route_endpoint_too_coarse", "endpoint": side,
                         "expected": expected, "recorded": recorded,
                         "next_step": "用完整地点名或已核实的自驾 POI 坐标重查；也可不绑定路线，保留原地点和待核实状态。"})
        not_applicable = expected_mode is None
        is_route = record is not None and record["tool_name"] == "lookup_travel_route"
        origin_ok = (is_route and evidence.matches(
            recorded["origin"], expected["origin"]))
        destination_ok = (is_route and evidence.matches(
            recorded["destination"], expected["destination"]))
        if (not is_route or not origin_ok or not destination_ok
                or not_applicable or recorded["transport_mode"] != expected_mode):
            mismatched = []
            if is_route:
                for endpoint, ok in (("origin", origin_ok), ("destination", destination_ok)):
                    if not ok:
                        detail = _route_endpoint_mismatch_detail(
                            record, endpoint, expected[endpoint], evidence)
                        if detail:
                            mismatched.append(detail)
            reasons = []
            if mismatched:
                reasons.append("端点不一致：" + "；".join(
                    f"{'起点' if row['endpoint'] == 'origin' else '终点'} "
                    f"期望「{row['expected']}」记录「{row['recorded']}」"
                    + (f"（provider 原文「{row['raw_text']}」）"
                       if row.get("raw_text") and row.get("raw_text") != row.get("recorded")
                       else "")
                    for row in mismatched))
            if not_applicable:
                reasons.append(f"当前方式 {item.mode} 不适用 lookup_travel_route 测量")
            elif is_route and recorded["transport_mode"] != expected_mode:
                reasons.append(
                    f"交通方式不一致：记录 {recorded['transport_mode']}，"
                    f"当前 {expected_mode or item.mode}")
            if not is_route:
                recorded["transport_mode"] = None
                reasons.append("路线记录不存在或类型不是 lookup_travel_route")
            raise _error(
                ErrorCode.VALIDATION_ERROR,
                "路线观察与当前交通起终点、方式不一致："
                + ("；".join(reasons) if reasons else str(recorded)),
                details={
                    "kind": "route_observation_mismatch",
                    "route_record_id": item.route_record_id,
                    "expected": expected,
                    "recorded": recorded,
                    "mismatched_endpoints": mismatched,
                    "next_step": (
                        "保留两端与方式，清除 route_record_id。步行测量由报告按地点详情和方向核对，铁路用 12306 "
                        "或权威班次资料核实 schedule。" if not_applicable else
                        "按实际前一落点和目的地查同向同方式的 lookup_travel_route；打车可直接用"
                        "两端 POI 详情坐标，活动名照抄详情。省略 duration_minutes，等车余量留在"
                        "日程间隔。保留交通段，未绑定不要引用测量数字。"),
                })
        if not route_observation_usable(record):
            record_result = record.get("result") if isinstance(record, Mapping) else {}
            payload = record_result.get("result", record_result) if isinstance(record_result, Mapping) else {}
            raise _error(ErrorCode.VALIDATION_ERROR, "路线观察没有有效结果",
                details={"kind": "route_observation_unavailable",
                         "route_record_id": item.route_record_id,
                         "capability": payload.get("capability") if isinstance(payload, Mapping) else None,
                         "next_step": "重新查询路线；能力不可用时如实说明，不要编造距离或耗时。"})


def _route_schedule_validation_issues(persistence, draft, actor, plan, evidence):
    """按当前工作稿全部绑定路线重新校验时长与日程衔接。

    每次编辑（绑定、局部修改、换方式、移动/删除/重排）后都运行，不依赖
    具体地点或时刻：绑定路线失效、活动时长与路线不一致、按路线耗时推算
    的到达时刻与后续活动冲突，都返回结构化问题并拒绝本次保存。
    """
    store = persistence.research_store
    durations: dict[str, object] = {}
    route_purposes: dict[str, str] = {}
    issues: list[dict] = []
    for day in plan.days:
        for item in day.items:
            if (item.kind != "transport" or not item.route_record_id
                    or item.mode not in REQUIRED_ROUTE_MEASUREMENT_MODES):
                continue
            record = None
            try:
                record = store.get_owned_record(
                    thread_id=draft.thread_id, actor_user_id=actor,
                    record_id=item.route_record_id)
            except Exception:  # noqa: BLE001 — 缺失/不可访问按绑定失效处理
                record = None
            query = record["query"] if record and isinstance(record.get("query"), Mapping) else {}
            resolved = route_query_endpoints(record) if record else {}
            recorded = {
                "tool_name": record.get("tool_name") if record else None,
                "origin": resolved.get("origin") or query.get("origin"),
                "destination": resolved.get("destination") or query.get("destination"),
                "transport_mode": normalize_route_transport_mode(
                    query.get("transport_mode"), default="self_driving"),
            }
            expected_mode = _ROUTE_QUERY_MODE[item.mode]
            mismatch = (
                not record
                or record.get("tool_name") != "lookup_travel_route"
                or recorded["transport_mode"] != expected_mode
                or not evidence.matches(
                    recorded["origin"], item.origin.name)
                or not evidence.matches(
                    recorded["destination"], item.destination.name)
            )
            if mismatch:
                issues.append({
                    "kind": "route_binding_invalid",
                    "reason": "route_record_missing" if not record else "route_observation_mismatch",
                    "day_index": day.day_index, "day": day.day_index,
                    "activity_id": item.activity_id, "title": item.title,
                    "route_record_id": item.route_record_id,
                    "expected": {
                        "origin": item.origin.name,
                        "destination": item.destination.name,
                        "transport_mode": expected_mode,
                    },
                    "recorded": recorded,
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」绑定的路线记录已失效，"
                        "与当前起终点或交通方式不再一致"),
                })
                continue
            if not route_observation_usable(record):
                payload = record.get("result") if isinstance(record, Mapping) else {}
                payload = (payload.get("result", payload)
                           if isinstance(payload, Mapping) else {})
                issues.append({
                    "kind": "route_binding_invalid",
                    "reason": "route_observation_unavailable",
                    "day_index": day.day_index, "day": day.day_index,
                    "activity_id": item.activity_id, "title": item.title,
                    "route_record_id": item.route_record_id,
                    "capability": payload.get("capability") if isinstance(payload, Mapping) else None,
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」绑定的路线记录没有可用测量结果"),
                })
                continue
            result = record.get("result") if isinstance(record, Mapping) else {}
            payload = (result.get("result", result)
                       if isinstance(result, Mapping) else {})
            if record_is_stale(record) or route_precision_issue(record, item.origin.name, item.destination.name):
                # 旧稿可继续编辑，但过期测量和区域估算不能参与接驳时间校验。
                continue
            if isinstance(payload, Mapping) and payload.get("duration_minutes") is not None:
                durations[item.route_record_id] = payload.get("duration_minutes")
                route_purposes[item.route_record_id] = route_evidence_purpose(record)
    route_issues = route_schedule_issues(plan, durations)
    for issue in route_issues:
        purpose = route_purposes.get(str(issue.get("route_record_id") or ""))
        if purpose:
            issue["route_evidence_purpose"] = purpose
            if purpose == "regional_transit_estimate":
                issue["message"] = (
                    f"{issue.get('message') or ''}；该路线为城市/区域级综合公交估算，"
                    "不是铁路运行时长或具体班次时刻")
    issues.extend(route_issues)
    outside = [row for row in plan.scope_findings(durations)
               if row.code in {"outside_visit_window", "self_arranged_conflict"}]
    if outside:
        raise _error(
            ErrorCode.VALIDATION_ERROR, "；".join(row.message for row in outside[:4]),
            details={"kind": outside[0].code,
                     "issues": [row.model_dump() for row in outside[:8]],
                     "next_step": "未保存。请核对天数和限定时段，排除自理事项。休息也须在时段内。"
                                  "如需联动修改，一次重提交受影响的整天。"})
    # 结构化班次证据：逐条核对来源记录、日期与依据等级；不把“正文提到车次”
    # 或综合公交估算当成已核实班次。
    schedule_texts: dict[str, str] = {}
    for day in plan.days:
        for item in day.items:
            schedule = item.schedule
            if schedule is None or schedule.record_id in schedule_texts:
                continue
            record = None
            try:
                record = store.get_owned_record(
                    thread_id=draft.thread_id, actor_user_id=actor,
                    record_id=schedule.record_id)
            except Exception:  # noqa: BLE001 — 缺失/不可访问按无依据处理
                record = None
            schedule_texts[schedule.record_id] = (
                record_evidence_text(record) if record else "")
    issues.extend(schedule_evidence_issues(plan, schedule_texts))
    return issues


#: 活动对比字段：整轮变化与单次变化共用同一口径。
_ACTIVITY_COMPARE_FIELDS = (
    "kind", "title", "description", "start_time", "time_note", "duration_minutes",
    "origin", "destination", "mode", "place", "heritage_id",
    "observation_ids", "route_record_id", "lodging_arrangement", "nights",
)


def _baseline_revision(reader, *, run_id, thread_id, actor_user_id):
    """本 Run 最早的 read_working_draft 返回的 working_revision_id。

    用户请求开始时的基线：同一 Run 内模型可能提交多次，只引用最后一次
    的 change_summary 会让"整体变化"以不可见的中间版本为基准。基线
    来自既有执行归档里第一次读稿回执，不新增持久化。
    """
    if reader is None:
        return None
    from Agent.runtime.execution.run_context import iter_history_entries
    try:
        for _index, body in iter_history_entries(
                reader, run_id=run_id, thread_id=thread_id,
                actor_user_id=actor_user_id):
            if not isinstance(body, dict):
                continue
            for call, result in zip(body.get("calls") or [],
                                    body.get("results") or []):
                if call.get("name") != "read_working_draft":
                    continue
                if not result.get("ok"):
                    continue
                content = result.get("content") or {}
                revision = content.get("working_revision_id") if isinstance(content, dict) else None
                if isinstance(revision, str) and revision:
                    return revision
    except Exception:  # noqa: BLE001 — 归档读取失败不阻断编辑
        return None
    return None


def _title_affinity(old_title, new_title):
    """标题是否有足够共同证据（同 kind 同顺序单独不足以证明同一活动）。

    整日重建后活动 id 全部变化，若仅按"同 kind 第 N 个"配对，两个不同
    活动可能被当成同一活动并给出错误的时长变化结论。这里要求标题
    相同/包含，或存在 ≥3 字公共子串。
    """
    a = str(old_title or "")
    b = str(new_title or "")
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    for size in range(min(8, len(a), len(b)), 2, -1):
        for index in range(len(a) - size + 1):
            if a[index:index + size] in b:
                return True
    return False


def _plan_diff(baseline_payload, final_plan):
    """用户请求开始时的稿 vs 最终稿的差异（day 级 + 活动级）。

    版本链里活动 id 会随整日重建而变化（同一活动在 replace_days 后换了
    activity_id），只按 id 对比会把"时间/时长调整"误判成"删除+新增"。
    匹配顺序：先按 activity_id，再按同一天内同 kind 的先后配对；仍未
    配对的是新增/删除。整天完全一致的天直接列入 unchanged_days，供
    "其余天不变"的表述使用。
    """
    baseline_payload = unfreeze_json(baseline_payload) or {}
    fields = _ACTIVITY_COMPARE_FIELDS
    old_payload_days = {day.get("day_index"): day
                        for day in baseline_payload.get("days") or []}
    old_days = {index: list(day.get("items") or [])
                for index, day in old_payload_days.items()}
    new_days = {day.day_index: [item.model_dump(mode="json") for item in day.items]
                for day in final_plan.days}
    day_fields = ("plan_date", "theme")

    def _content(items):
        # 活动 id 会随整日重建而变化；ID 不同但内容相同不算用户可见变化。
        return [{key: value for key, value in item.items() if key != "activity_id"}
                for item in items]

    def same_day(left, right):
        return (json.dumps(_content(left), sort_keys=True, ensure_ascii=False)
                == json.dumps(_content(right), sort_keys=True, ensure_ascii=False))

    unchanged_days, changed_days, activities, day_changes = [], [], [], {}
    unreliable = 0
    for day_index in sorted(new_days):
        old_items, new_items = old_days.get(day_index, []), new_days[day_index]
        old_day = old_payload_days.get(day_index) or {}
        new_day = next((day.model_dump(mode="json") for day in final_plan.days
                        if day.day_index == day_index), {})
        day_diff = {key: {"old": old_day.get(key), "new": new_day.get(key)}
                    for key in day_fields
                    if old_day.get(key) != new_day.get(key)}
        if same_day(old_items, new_items):
            if day_diff:
                changed_days.append(day_index)
                day_changes[day_index] = day_diff
            else:
                unchanged_days.append(day_index)
            continue
        changed_days.append(day_index)
        if day_diff:
            day_changes[day_index] = day_diff
        old_by_id = {item.get("activity_id"): item for item in old_items
                     if item.get("activity_id")}
        used_old = set()
        pairs = []
        for item in new_items:
            aid = item.get("activity_id")
            if aid in old_by_id:
                pairs.append((old_by_id[aid], item))
                used_old.add(aid)
            else:
                pairs.append((None, item))
        # 未按 id 配对的新活动，按同 kind 的先后顺序找老活动配对
        remaining_new = [item for old, item in pairs if old is None]
        remaining_old = [item for item in old_items
                         if item.get("activity_id") not in used_old]
        buckets = {}
        for item in remaining_old:
            buckets.setdefault(item.get("kind"), []).append(item)
        replacements = {}
        for item in remaining_new:
            bucket = buckets.get(item.get("kind"))
            if not bucket:
                replacements[id(item)] = None
                continue
            if _title_affinity(bucket[0].get("title"), item.get("title")):
                replacements[id(item)] = bucket.pop(0)
            else:
                # 同 kind 但标题无共同证据：不配对，按新增/删除如实列出
                replacements[id(item)] = None
                unreliable += 1
        leftover = [item for bucket in buckets.values() for item in bucket]
        for old_item, new_item in pairs:
            if old_item is None:
                old_item = replacements.get(id(new_item))
            if old_item is None:
                activities.append({"day_index": day_index,
                                   "title": new_item.get("title"),
                                   "change": "added"})
                continue
            diff = {key: {"old": old_item.get(key), "new": new_item.get(key)}
                    for key in fields if old_item.get(key) != new_item.get(key)}
            if diff:
                activities.append({"day_index": day_index,
                                   "title": new_item.get("title"),
                                   "change": "modified",
                                   "changed_fields": diff})
        for old_item in leftover:
            activities.append({"day_index": day_index,
                               "title": old_item.get("title"),
                               "change": "removed"})
    result = {"changed_days": changed_days, "unchanged_days": unchanged_days,
              "changed_activities": activities}
    if day_changes:
        result["changed_day_fields"] = day_changes
    if unreliable:
        result["pairing_note"] = (
            f"{unreliable} 个同类别活动无法可靠配对（标题无共同证据），"
            "已按新增/删除列出；不要据此断言这些活动的时长或时间变化。")
    return result


#: ``edit`` 的模块级私有帮助区块：公共前置校验、提案构建与操作分派体按
#: 单一职责拆出，由 build_edit_working_draft_tools 内的 edit 统一分派与回执/错误包装。

def _edit_locate_activity(current, requested_id, requested_day, requested_title):
    """按 ID 精确定位；ID 失效时按"日 + 标题"唯一匹配，绝不猜。

    编辑失败的真实形态：模型用编辑前的 activity_id，或把标题当 ID。
    唯一匹配才自动采用；多义返回候选，让模型确认，避免误编辑。
    """
    if requested_id:
        for day in current.days:
            for item in day.items:
                if item.activity_id == requested_id:
                    return day.day_index, item.activity_id, []
        # 模型可能把标题塞进 activity_id：按标题尝试。
        if requested_title is None:
            requested_title = requested_id
    matches = []
    if requested_title:
        for day in current.days:
            if requested_day is not None and day.day_index != requested_day:
                continue
            for item in day.items:
                if item.title == requested_title:
                    matches.append((day.day_index, item.activity_id))
    if len(matches) == 1:
        return matches[0][0], matches[0][1], []
    return None, None, matches


def _edit_activity_id_suggestion(current, requested_id):
    """唯一前缀匹配：识别模型截断 UUID 的常见错误，不用于自动定位。"""
    if not isinstance(requested_id, str):
        return None
    text = requested_id.strip()
    if not text:
        return None
    matches = [
        {"day_index": day.day_index, "activity_id": item.activity_id,
         "title": item.title}
        for day in current.days for item in day.items
        if item.activity_id != text and item.activity_id.startswith(text)
    ]
    return matches[0] if len(matches) == 1 else None


def _edit_raise_activity_id_incomplete(requested_id, suggestion, *, batch=None):
    raise _error(
        ErrorCode.VALIDATION_ERROR,
        f"activity_id 不完整：{requested_id} 匹配到完整编号 "
        f"{suggestion['activity_id']}；请使用 read_working_draft 返回的完整 UUID",
        details={
            **(batch or {}),
            "kind": "activity_id_incomplete",
            "requested_activity_id": requested_id,
            "candidate": suggestion,
            "next_step": (
                "activity_id 必须使用 read_working_draft 返回的完整 UUID"
                f"（{suggestion['activity_id']}，第 {suggestion['day_index']} 天"
                f"「{suggestion['title']}」），不要截断。"
                + ("本批未删除任何活动，核对后重新提交所有目标。" if batch else "")),
        })


def _edit_day(by_day, requested_days, departure_date, operation, number):
    """取或创建指定日的容器；需求天数外的已有日仅删除操作可触达。"""
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise _error(ErrorCode.VALIDATION_ERROR, "目标日期不合法")
    if (requested_days is not None and number > requested_days
            and not (operation == "remove" and number in by_day)):
        raise _error(ErrorCode.VALIDATION_ERROR, "目标日期超出需求天数")
    if number not in by_day:
        target_date = (date.fromisoformat(departure_date) + timedelta(days=number - 1)).isoformat() if departure_date else None
        by_day[number] = dict(day_index=number, plan_date=target_date, theme="", items=[])
    return by_day[number]


def _edit_place_key(place):
    """地点身份键（place_id, name），供活动身份变化判定使用。"""
    if not isinstance(place, dict):
        return None
    return (place.get("place_id"), place.get("name"))


def _edit_apply_schedule(data, value, *, old_schedule_record, old_route,
                         day_index, position):
    """结构化班次校验与自动对齐：站点缺失、端点不符或与路线估算互斥即拒绝；
    班次时刻为权威依据，自动对齐 start_time/时长并把班次记录并入观察集合。"""
    if isinstance(data.get("schedule"), Mapping):
        schedule = data["schedule"]
        activity_origin = data.get("origin") if isinstance(data.get("origin"), Mapping) else {}
        activity_destination = (data.get("destination")
                                if isinstance(data.get("destination"), Mapping) else {})
        schedule_origin = schedule.get("origin")
        schedule_destination = schedule.get("destination")
        activity_origin_name = str(activity_origin.get("name") or "")
        activity_destination_name = str(activity_destination.get("name") or "")
        missing_endpoint = [
            name for name, endpoint in (
                ("origin", schedule_origin), ("destination", schedule_destination))
            if not isinstance(endpoint, str) or not endpoint.strip()]
        if missing_endpoint:
            raise _error(
                ErrorCode.VALIDATION_ERROR,
                f"schedule 缺少班次站点字段：{'、'.join(missing_endpoint)}",
                details={
                    "kind": "schedule_endpoint_required",
                    "activity": {"day_index": day_index, "position": position,
                                 "title": data.get("title")},
                    "missing_fields": missing_endpoint,
                    "next_step": (
                        "填写 schedule.origin 与 schedule.destination（班次实际"
                        "出发/到达站，如「西安站」「榆林站」或记录正文中的城市名），"
                        "并确保与活动实际发到站点一致；从市区/酒店到车站需单独"
                        "安排接驳段。本次未保存工作稿。"),
                })
        if (activity_origin_name and activity_destination_name
                and (not _schedule_stop_compatible(
                        schedule_origin, activity_origin_name)
                     or not _schedule_stop_compatible(
                         schedule_destination, activity_destination_name))):
            raise _error(
                ErrorCode.VALIDATION_ERROR,
                "班次起终点与该交通活动两端不一致："
                f"班次 {schedule_origin}→{schedule_destination}；"
                f"活动 {activity_origin_name}→{activity_destination_name}",
                details={
                    "kind": "schedule_endpoint_mismatch",
                    "activity": {"day_index": day_index, "position": position,
                                 "title": data.get("title")},
                    "schedule": {
                        "origin": schedule_origin,
                        "destination": schedule_destination,
                    },
                    "activity_endpoints": {
                        "origin": activity_origin_name,
                        "destination": activity_destination_name,
                    },
                    "next_step": (
                        "让 schedule.origin/destination 等于该交通段的实际出发/"
                        "到达站点（可与活动端点同名或同城同站，如活动「西安」对应"
                        "班次「西安站」）；若实际从市区/酒店先去车站，请保留或新增"
                        "一段接驳交通，再把本段起点改为实际发车站并让 start_time"
                        "等于班次出发时刻。本次未保存工作稿。"),
                })
        explicit_route = (value.get("route_record_id")
                          if "route_record_id" in value else None)
        if explicit_route and explicit_route != old_route:
            raise _error(
                ErrorCode.VALIDATION_ERROR,
                "同一交通段不能同时填写结构化班次 schedule 与路线估算 route_record_id；"
                "班次时刻以 schedule 的资料来源为准，请清除 route_record_id 后重试",
                details={
                    "kind": "schedule_route_conflict",
                    "activity": {"day_index": day_index, "position": position,
                                 "title": data.get("title")},
                    "route_record_id": explicit_route,
                    "next_step": (
                        "去掉 route_record_id（保留 observation_ids 中班次依据记录），"
                        "用 schedule 记录车次/班次、出发到达时刻、basis 与 service_date。"
                        "本次未保存工作稿。"),
                })

        def _clock(text):
            if isinstance(text, str) and re.fullmatch(
                    r"(?:[01]\d|2[0-3]):[0-5]\d", text):
                return int(text[:2]) * 60 + int(text[3:])
            return None

        departure = _clock(schedule.get("departure_time"))
        arrival = _clock(schedule.get("arrival_time"))
        if departure is not None and arrival is not None and arrival > departure:
            # 结构化班次时刻是权威：start_time 与运行时长自动对齐；模型显式
            # 提交冲突值时直接说明字段问题，避免两套时间并存。
            if ("start_time" in value and value.get("start_time") is not None
                    and value.get("start_time") != schedule.get("departure_time")):
                raise _error(
                    ErrorCode.VALIDATION_ERROR,
                    f"start_time（{value.get('start_time')}）与班次出发时刻 "
                    f"{schedule.get('departure_time')} 不一致",
                    details={
                        "kind": "schedule_time_mismatch",
                        "field": "start_time",
                        "expected": schedule.get("departure_time"),
                        "next_step": ("让 start_time 等于 schedule.departure_time，"
                                      "或省略由班次出发时刻自动对齐。本次未保存工作稿。"),
                    })
            if ("duration_minutes" in value
                    and value.get("duration_minutes") is not None
                    and value.get("duration_minutes") != arrival - departure):
                raise _error(
                    ErrorCode.VALIDATION_ERROR,
                    f"duration_minutes（{value.get('duration_minutes')}）与班次运行时长 "
                    f"{arrival - departure} 分钟不一致",
                    details={
                        "kind": "schedule_duration_mismatch",
                        "field": "duration_minutes",
                        "expected": arrival - departure,
                        "next_step": ("让 duration_minutes 等于班次到达减出发分钟数，"
                                      "或省略由班次时刻自动对齐。本次未保存工作稿。"),
                    })
            data["start_time"] = schedule.get("departure_time")
            data["duration_minutes"] = arrival - departure
        record_id = schedule.get("record_id")
        observations = list(data.get("observation_ids") or ())
        if (old_schedule_record and old_schedule_record != record_id):
            observations = [key for key in observations if key != old_schedule_record]
        if isinstance(record_id, str) and record_id and record_id not in observations:
            observations.append(record_id)
        if old_route or data.get("route_record_id"):
            stale = old_route or data.get("route_record_id")
            observations = [key for key in observations if key != stale]
            data["route_record_id"] = None
        data["observation_ids"] = observations


def _edit_proposal_payload(data, *, old, day_index, position, persistence,
                           draft, actor_user_id, evidence, added_ids):
    """域校验解析提案、校验观察证据并产出 JSON payload；新增活动记入 added_ids。"""
    try:
        parsed = Activity.model_validate_json(json.dumps(data, ensure_ascii=False))
    except ValidationError as exc:
        # 单条活动错误必须带日/序号/标题/字段，否则模型只能看到
        # “活动提案不合法”而无法定位具体活动或字段。
        messages = "; ".join(error["msg"] for error in exc.errors()[:4])
        location = {"day_index": day_index, "position": position,
                    "title": data.get("title"), "kind": data.get("kind")}
        if data.get("kind") == "heritage" and not data.get("heritage_id"):
            next_step = ("heritage 活动必须提供真实 heritage_id；先用图谱 projects 模式取得"
                         "项目编号并把同一记录写入 observation_ids，或改 kind 为 poi/rest/optional。"
                         "这次编辑没有产生工作稿；修正后必须再次调用编辑工具落稿，"
                         "不能只在回复中声称已排好。")
            reason = "heritage_id_missing"
        else:
            next_step = ("按活动字段修正后重试；时间重叠调整 start_time/duration；"
                         "交通活动起点要等于前一落点，不能只改名称。这次编辑没有产生工作稿；"
                         "修正后必须再次调用编辑工具落稿。")
            reason = "activity_validation"
        raise _error(ErrorCode.VALIDATION_ERROR,
            f"活动提案不合法（第 {day_index} 天第 {position} 个活动"
            f"「{data.get('title') or '未命名'}」）：{messages}",
            details={"kind": reason, "activity": location,
                     "violations": [{"path": list(error["loc"]),
                                     "reason": error["msg"][:300]}
                                    for error in exc.errors()[:8]],
                     "next_step": next_step}) from None
    _validate_observations(persistence, draft, actor_user_id, parsed,
                           previous_route_id=old.route_record_id if old else None,
                           evidence=evidence, day_index=day_index, position=position)
    if old is None:
        added_ids.append(parsed.activity_id)
    return parsed.model_dump(mode="json")


def _edit_proposal(value, *, old=None, day_index=None, position=None,
                   persistence, draft, actor_user_id, evidence, added_ids):
    """单条活动提案归一与校验：别名归一、身份/证据失效清理、自动绑定与域校验。"""
    value = unfreeze_json(value)
    value.pop("day_index", None)
    value.pop("position", None)
    if "provenance" in value:
        raise _error(ErrorCode.VALIDATION_ERROR, "模型不得写入来源身份")
    requested_id = value.pop("activity_id", None)
    obs_explicit = "observation_ids" in value
    lodging_explicit = "lodging_arrangement" in value
    if "mode" in value:
        # 交通方式枚举统一：研究查询词汇（self_driving/public_transport）
        # 是活动枚举的同义词；精确别名表归一（在端点变化判定之前，
        # 避免别名误清旧路线绑定），未知值仍由校验器报出合法取值。
        value["mode"] = _TRANSPORT_MODE_ALIASES.get(
            value.get("mode"), value.get("mode"))
    if old is None and requested_id not in (None, ""):
        # 新活动不能自造编号：未知 activity_id 不得被当作已有活动引用。
        raise _error(
            ErrorCode.VALIDATION_ERROR,
            "新活动不能指定 activity_id：新活动编号由服务端生成；"
            "修改已有活动请改用 update_activity(activity_id=…)。",
            details={"kind": "activity_id_not_allowed",
                     "activity": {"day_index": day_index, "position": position,
                                  "title": value.get("title"), "kind": value.get("kind")},
                     "next_step": "去掉 activity_id 后重新提交该活动；"
                                  "如需更新已有活动，用 update_activity 并只传变化字段。"})
    data = old.model_dump(mode="json") if old else dict(activity_id=str(uuid4()), provenance={"source": "model"})
    old_route = data.get("route_record_id")
    old_schedule = data.get("schedule") if isinstance(data.get("schedule"), Mapping) else None
    old_schedule_record = (old_schedule.get("record_id")
                           if isinstance(old_schedule, Mapping) else None)
    old_identity = (data.get("kind"), _edit_place_key(data.get("place")),
                    data.get("heritage_id"))
    endpoints_changed = bool(old) and any(
        key in value and value[key] != data.get(key)
        for key in ("origin", "destination", "mode"))
    title_changed = bool(old) and "title" in value and value.get("title") != data.get("title")
    if old_schedule_record and (endpoints_changed or title_changed) \
            and "schedule" not in value:
        # 端点/方式/标题变化会改变班次适用语义；未显式提交新班次时
        # 旧班次证据失效并清出观察集合，不能继续按旧车次时刻出行。
        data["schedule"] = None
        data["observation_ids"] = [
            key for key in data.get("observation_ids", [])
            if key != old_schedule_record]
    if endpoints_changed:
        # 端点/方式变了，旧路线测量不再适用：先清掉旧绑定。
        data["route_record_id"] = None
        data["observation_ids"] = [
            key for key in data.get("observation_ids", []) if key != old_route]
    data.update(value)
    if old_schedule_record and data.get("schedule") is None:
        data["observation_ids"] = [
            key for key in data.get("observation_ids") or ()
            if key != old_schedule_record]
        # 班次失效后，先前由班次时刻自动对齐的出发时间/时长也不再有
        # 证据依据；仅当本次未显式给出且仍等于旧班次推导值时清除。
        old_departure = old_schedule.get("departure_time")
        old_arrival = old_schedule.get("arrival_time")
        old_duration = None
        try:
            old_duration = (
                int(str(old_arrival)[:2]) * 60 + int(str(old_arrival)[3:])
                - int(str(old_departure)[:2]) * 60 - int(str(old_departure)[3:]))
        except (TypeError, ValueError):
            pass
        if "start_time" not in value and data.get("start_time") == old_departure:
            data["start_time"] = None
        if ("duration_minutes" not in value and old_duration is not None
                and data.get("duration_minutes") == old_duration):
            data["duration_minutes"] = None
    if data.get("kind") != "lodging" and not lodging_explicit:
        # 从住宿改成其他类型时，旧住宿方式不再适用；不能因此让
        # 合法的 kind 变更撞校验器“只有住宿活动可声明住宿方式”。
        data.pop("lodging_arrangement", None)
    new_identity = (data.get("kind"), _edit_place_key(data.get("place")),
                    data.get("heritage_id"))
    identity_changed = bool(old) and (
        endpoints_changed or old_identity != new_identity)
    # 地点、活动类型、非遗项目或交通端点变化后，旧的 observation 证据
    # 不再属于当前活动事实；模型未显式提供新引用时确定性清空，
    # 而不是等模型记得传 []。
    # heritage 仅换地点时项目证据仍属于同一项目，保留。
    if identity_changed and not obs_explicit:
        same_heritage_project = (
            old_identity[0] == new_identity[0] == "heritage"
            and old_identity[2] == new_identity[2])
        if not same_heritage_project:
            data["observation_ids"] = []
    if endpoints_changed and old_route and data.get("route_record_id") == old_route:
        # 改端点后不能继续携带旧 route_record_id：
        # 上面的清理会被 data.update(value) 重新写回，随后在路线校验处
        # 报"起终点不一致"，模型再改端点就撞位置链，形成死循环。
        # 旧路线必须真正丢弃；新路线（与旧 ID 不同）保留，交给后续校验。
        data["route_record_id"] = None
        data["observation_ids"] = [
            key for key in data.get("observation_ids", []) if key != old_route]
    _edit_apply_schedule(data, value, old_schedule_record=old_schedule_record,
                         old_route=old_route, day_index=day_index,
                         position=position)
    if data.get("kind") != "heritage" and data.get("heritage_id"):
        if old is None:
            raise _error(ErrorCode.VALIDATION_ERROR,
                "新活动不是 heritage，不能填写 heritage_id；只有 kind=heritage 才需要真实项目编号",
                details={"kind": "activity_validation", "field": "heritage_id",
                         "activity": {"day_index": day_index, "position": position},
                         "next_step": "rest/dining/poi 等活动去掉 heritage_id；非遗活动才写项目编号与 observation_ids。"})
        # 把非遗活动改成休息/餐饮等：旧项目身份不再适用，随之清理引用，
        # 避免模型改 kind 后反复撞上“非遗身份只能用于非遗活动”。
        data["heritage_id"] = None
        data["observation_ids"] = []
    route_id = data.get("route_record_id")
    if old_route and old_route != route_id:
        data["observation_ids"] = [
            key for key in data.get("observation_ids") or () if key != old_route]
    if route_id:
        # route_record_id 就是该交通引用的真实路线记录；
        # 要求模型再手工抄进 observation_ids 是重复劳动。自动并入，
        # 后续 _validate_observations 仍会校验归属/记录类型/端点匹配。
        observation_ids = list(data.get("observation_ids") or ())
        if route_id not in observation_ids:
            observation_ids.append(route_id)
        data["observation_ids"] = observation_ids
    # 未指定路线可尝试匹配，主动解绑或移除班次时不能把旧测量又绑回来。
    include_route = not (("route_record_id" in value and value["route_record_id"] is None)
                         or (old_schedule_record and data.get("schedule") is None and not route_id))
    _auto_bind_observations(persistence, draft, actor_user_id, data, evidence,
                            include_route=include_route)
    return _edit_proposal_payload(data, old=old, day_index=day_index,
                                  position=position, persistence=persistence,
                                  draft=draft, actor_user_id=actor_user_id,
                                  evidence=evidence, added_ids=added_ids)


def _edit_replace(days, *, by_day, requested_days, departure_date,
                  persistence, draft, actor_user_id, evidence, added_ids):
    """replace_days：整日替换，逐日装配活动提案。"""
    if not days:
        raise ValueError("replace_days 至少指定一日")
    seen = set()
    for target in days:
        number = target["day_index"]
        if number in seen:
            raise ValueError("同一次替换不可重复指定日期")
        seen.add(number)
        target_day = _edit_day(by_day, requested_days, departure_date,
                               "replace_days", number)
        target_day.update({key: unfreeze_json(value) for key, value in target.items() if key != "items"})
        target_day["items"] = [
            _edit_proposal(item, day_index=number, position=index,
                           persistence=persistence, draft=draft,
                           actor_user_id=actor_user_id, evidence=evidence,
                           added_ids=added_ids)
            for index, item in enumerate(target["items"], start=1)]


def _edit_add(activities, fields, day_index, position, *, by_day,
              requested_days, departure_date, operation, persistence,
              draft, actor_user_id, evidence, added_ids):
    """add/add_many：批量插入活动，位置缺省追加到日末。"""
    entries = list(activities or ()) or [fields]
    if not entries:
        raise ValueError("至少指定一条活动")
    for value in entries:
        target = _edit_day(by_day, requested_days, departure_date, operation,
                           value.get("day_index", day_index))
        at = value.get("position", position)
        at = len(target["items"]) if at is None else at
        if isinstance(at, bool) or not isinstance(at, int) or not 0 <= at <= len(target["items"]):
            raise ValueError("活动顺序位置不合法")
        target["items"].insert(at, _edit_proposal(
            value, day_index=target["day_index"], position=at + 1,
            persistence=persistence, draft=draft, actor_user_id=actor_user_id,
            evidence=evidence, added_ids=added_ids))


def _edit_remove(activity_ids, raw, *, by_day, current):
    """remove 批量路径：先全量定位校验再按日从后向前摘除，返回删除的 activity_id。"""
    locations = {item["activity_id"]: day["day_index"]
                 for day in raw["days"] for item in day["items"]}
    resolved = [(locations[aid], aid) for aid in activity_ids if aid in locations]
    missing = [aid for aid in activity_ids if aid not in locations]
    if missing:
        batch = {"resolved_activity_ids": [aid for _, aid in resolved],
                 "missing_activity_ids": missing, "removed_activity_ids": []}
        # 每个截断编号独立核对。唯一候选仅供报错和跟踪，不能替用户执行删除。
        candidates = {aid: candidate for aid in missing
                      if (candidate := _edit_activity_id_suggestion(current, aid))}
        if candidates:
            first = next(iter(candidates))
            if len(candidates) > 1:
                batch["candidate_activity_ids"] = {
                    aid: candidate["activity_id"] for aid, candidate in candidates.items()}
            _edit_raise_activity_id_incomplete(first, candidates[first], batch=batch)
        raise _error(
            ErrorCode.VALIDATION_ERROR, "目标活动不存在，本批未删除任何活动",
            details={**batch, "kind": "activity_target_not_found",
                     "next_step": "用 read_working_draft 核对 missing_activity_ids，"
                                  "按完整编号重试，已定位的活动也需要重新提交。"})
    if len({aid for _dn, aid in resolved}) != len(resolved):
        raise ValueError("删除列表不得重复")
    removed_ids = [aid for _dn, aid in resolved]
    for number, aid in sorted(resolved, reverse=True):
        day_items = by_day[number]["items"]
        day_items.pop(next(
            i for i, item in enumerate(day_items)
            if item["activity_id"] == aid))
    return removed_ids


def _edit_reorder(target, items, activity_ids):
    """reorder：按 activity_ids 全量重排目标日活动。"""
    requested = list(activity_ids or ())
    original = {item["activity_id"]: item for item in items}
    if len(requested) != len(set(requested)) or set(requested) != set(original):
        raise ValueError("排序必须覆盖目标日全部活动且不得重复")
    target["items"] = [original[key] for key in requested]


def _edit_move(items, index, target_day_index, position, *, by_day,
               requested_days, departure_date):
    """move：把活动摘出原日并插入目标日指定位置。"""
    destination = _edit_day(by_day, requested_days, departure_date, "move",
                            target_day_index)["items"]
    at = len(destination) if position is None else position
    if isinstance(at, bool) or not isinstance(at, int) or not 0 <= at <= len(destination):
        raise ValueError("活动顺序位置不合法")
    destination.insert(at, items.pop(index))


def _edit_truncate(by_day, requested_days):
    """按最新需求天数截断超界日期；返回被丢弃日序，供回执 dropped_days 记录。"""
    # 用户缩短天数后，旧版本仍可能带有超出新 requested_days 的日期；
    # 不能要求模型先逐个删除再允许其他编辑（旧逻辑连删除也会被
    # “目标日期超出需求天数”拦住）。下一版按最新需求截断超界日期，
    # 并在回执中显式记录 dropped_days。
    if requested_days is None:
        return []
    dropped_days = [key for key in sorted(by_day) if key > requested_days]
    for key in dropped_days:
        by_day.pop(key, None)
    return dropped_days


def _same_day_updates(items, activity_id, fields, receipt_arguments):
    """只展开模型明确指定的新时刻，后续共用单项证据校验和整日提交。"""
    primary = dict(fields)
    related = primary.pop("related_times", ())
    changes = {activity_id: primary}
    valid = {item["activity_id"] for item in items}
    invalid = False
    for row in related:
        key = row["activity_id"]
        if key not in valid or key in changes:
            invalid = True
            continue
        changes[key] = {"start_time": row["start_time"]}
    # 整批失败仍要记录每个实际受影响的目标，不能在首个无效 ID 处提前返回。
    receipt_arguments["activity_ids"] = list(changes)
    if invalid or (related and not primary):
        raise _error(
            ErrorCode.VALIDATION_ERROR,
            "联动改时须同时填写主活动的修改，其他目标限同日完整 ID，每项一次。本次未保存任何内容。",
            details={"kind": "related_time_target_invalid",
                     "next_step": "核对 read_working_draft 返回的日序和活动 ID 后重新提交。"})
    return changes


def _edit_validate_days(by_day, operation):
    """逐日预校验并聚合错误；原子性仍由 ActivityPlan 整体校验保持。"""
    # 多天提案先逐日校验并聚合错误：一处时间重叠不应让模型只知道
    # 第一个错误、反复重发整份提案。原子性不变——这里只提前报告，
    # 最终仍由 ActivityPlan 做整体校验，不提交任何部分内容。
    day_errors = []
    for key in sorted(by_day):
        try:
            # JSON 模式与 ActivityPlan.from_payload 同口径（数组→不可变元组）。
            Day.model_validate_json(json.dumps(by_day[key], ensure_ascii=False))
        except ValidationError as exc:
            first = exc.errors(include_input=False)[0]
            day_errors.append({"day_index": key,
                               "reason": str(first.get("msg") or "")[:300]})
    if day_errors:
        raise _error(
            ErrorCode.VALIDATION_ERROR,
            "活动提案不合法：" + "；".join(
                f"第 {row['day_index']} 天：{row['reason']}"
                for row in day_errors[:4]),
            details={
                "kind": "activity_validation", "operation": operation,
                "violations": [{"path": ["days", row["day_index"]],
                                "reason": row["reason"]}
                               for row in day_errors[:8]],
                "more_violations": len(day_errors) > 8,
                "next_step": (
                    "本次提案未保存任何内容，冲突时刻不代表当前工作稿。新增活动插入中间时用从 0 起的 position。"
                    "逐项修改每次都要通过校验。联动改时用 update_activity 的 related_times；整日重排可用 replace_itinerary_days "
                    "一次提交受影响日的完整安排，保留其余活动和证据。其他日期可分开提交。")})


def _edit_validation_error(exc, days):
    """ValidationError 统一转 VALIDATION_ERROR：位置链/地点身份冲突原样透出，其余附字段路径。"""
    errors = exc.errors(include_input=False)
    position_error = next((error.get("ctx", {}).get("error") for error in errors
                           if isinstance(error.get("ctx", {}).get("error"), PositionChainConflict)), None)
    if position_error:
        raise _error(ErrorCode.VALIDATION_ERROR, str(position_error), details=position_error.details) from None
    identity_error = next((error.get("ctx", {}).get("error") for error in errors
                           if isinstance(error.get("ctx", {}).get("error"), PlaceIdentityConflict)), None)
    if identity_error:
        raise _error(ErrorCode.VALIDATION_ERROR, str(identity_error),
                     details=identity_error.details) from None
    messages = "; ".join(error["msg"] for error in errors[:4])
    failed_operation = "replace_days" if days else "activity_update"
    raise _error(
        ErrorCode.VALIDATION_ERROR, "活动提案不合法：" + messages,
        details={"kind": "activity_validation",
                 "operation": failed_operation,
                 "violations": [{"path": [part if isinstance(part, int) else str(part)[:80]
                                          for part in error["loc"][:8]],
                                 "reason": error["msg"][:300]}
                                for error in errors[:8]],
                 "more_violations": len(errors) > 8,
                 "next_step": (
                     "按字段路径修正；时间重叠把 start_time 调到前一活动结束时刻或之后；"
                     "交通活动起点须等于前一落点。本次未保存草稿：不要重发同一份全稿；"
                     "只修错误字段/活动，优先 update_activity/add_activities；若 replace_itinerary_days 涉及多天且"
                      "只有一天失败，可先提交从第 1 天起已排好且能衔接的部分，再补其余日期。"
                      "断开的日期保留待核对的衔接，不改成全程出发地或虚构活动。")}) from None


def _edit_request_invalid(exc, operation, days):
    """ValueError 统一转 VALIDATION_ERROR（edit_request_invalid）。"""
    reason = str(exc).strip() or "活动结构、时间或地点链冲突，请检查提案"
    raise _error(
        ErrorCode.VALIDATION_ERROR, reason,
        details={
            "kind": "edit_request_invalid",
            "operation": "replace_days" if days else operation,
            "reason": reason[:300],
            "next_step": (
                "按错误原因修正对应字段/活动后重试；不要重发整份草稿。"
                "这次编辑没有产生工作稿；修正后必须再次调用编辑工具落稿。"),
        }) from None


def _edit_route_conflict_error(route_issues, *, operation, days):
    """路线/班次冲突统一转 VALIDATION_ERROR，按问题类别给出可执行 next_step。"""
    first = route_issues[0]
    kind = str(first.get("kind") or "route_time_conflict")
    if kind.startswith("schedule_"):
        if kind in {"schedule_evidence_missing", "schedule_evidence_unmatched"}:
            next_step = (
                "把该交通活动的 schedule.record_id 改为本会话已读取、正文确实包含"
                "该班次、班次起终点（origin/destination）与出发/到达时刻的研究记录，"
                "并把记录 ID 同时写入 observation_ids；schedule 起终点必须等于活动"
                "实际发到站点，从市区/酒店去车站请单独安排接驳交通。不得凭模型记忆"
                "或正文提及填写班次。若只有综合公交估算，改回绑定 route_record_id "
                "或如实标注未测量。本次未保存工作稿。")
        elif kind in {"schedule_date_mismatch", "schedule_date_not_in_evidence",
                      "schedule_date_unverifiable"}:
            next_step = (
                "按依据资料实际显示的日期填写 schedule.service_date，并把日期不符、"
                "未覆盖行程日的班次标为 basis=reference（参考班次）；仅当资料明确覆盖"
                "行程日时才能用 target_date（必须等于行程日）。模型不能自认证 "
                "confirmed，请改为 target_date 或 reference。本次未保存工作稿。")
        elif kind == "schedule_confirmation_unverified":
            next_step = (
                "当前没有可核验的用户确认/购票依据，不要填 basis=confirmed；"
                "资料明确覆盖出行日时改 target_date，否则用 reference。"
                "本次未保存工作稿。")
        elif kind in {"schedule_time_mismatch", "schedule_duration_mismatch"}:
            next_step = (
                "start_time 与 duration_minutes 必须和班次出发/到达时刻一致（可省略让"
                "服务端按 schedule 自动对齐），不要另写一套时间。本次未保存工作稿。")
        elif kind == "schedule_route_conflict":
            next_step = (
                "同一交通段只保留结构化班次 schedule，去掉 route_record_id；"
                "不要同时绑定城市级综合公交估算。本次未保存工作稿。")
        else:
            next_step = "按回执修正 schedule 班次证据后重试。本次未保存工作稿。"
        raise _error(
            ErrorCode.VALIDATION_ERROR,
            f"班次证据与行程不一致：{first.get('message') or '班次证据不适用'}",
            details={
                "kind": kind,
                "operation": "replace_days" if days else operation,
                "issues": route_issues[:8],
                "conflict_count": len(route_issues),
                "next_step": next_step,
            })
    if kind == "route_binding_invalid":
        next_step = (
            "重新查询与当前起终点、方式一致的路线并绑定新的 route_record_id；"
            "若路线能力不可用，清除失效绑定并如实按未测量标注，"
            "不要继续使用已失效的路线耗时。本次未保存工作稿。")
    elif kind == "route_duration_mismatch":
        next_step = (
            "把该交通活动的 duration_minutes 改为绑定路线估算耗时；"
            "update_activity 修改已有活动时省略 duration_minutes 会保留旧值，"
            "必须显式传 duration_minutes: null 清除旧值或传路线估算耗时；"
            "replace_days 新活动可省略时长由路线证据提供有效时长；"
            "同时检查后续活动开始时间。本次未保存工作稿。")
    else:
        next_step = (
            "按路线耗时调整该交通出发时间，或把下一项活动开始时间改到预计到达时刻"
            "及之后；不要用缩短活动时长来掩盖路线耗时冲突。若本段实际是准点铁路/班车，"
            "请改用对应 mode + 结构化 schedule（引用含班次时刻的研究记录）并清除"
            "route_record_id，不要沿用城市级综合公交估算。本次未保存工作稿。")
    raise _error(
        ErrorCode.VALIDATION_ERROR,
        f"路线耗时与日程冲突：{first.get('message') or '路线时长与活动时间不一致'}",
        details={
            "kind": kind,
            "operation": "replace_days" if days else operation,
            "issues": route_issues[:8],
            "conflict_count": len(route_issues),
            "next_step": next_step,
        })


def _edit_change_summary(change_summary, *, operation, existing, updated,
                         activity_id, day_index, target_day_index, position,
                         removed_ids, added_ids):
    """按操作类型补充单次变化摘要（update/remove/move/新增）。"""
    if operation == "update":
        old_item = existing[activity_id].model_dump(mode="json")
        new_item = next(
            (item.model_dump(mode="json") for day in updated.days for item in day.items
             if item.activity_id == activity_id), {})
        compared_fields = _ACTIVITY_COMPARE_FIELDS
        changed_fields = {
            key: {"old": old_item.get(key), "new": new_item.get(key)}
            for key in compared_fields if old_item.get(key) != new_item.get(key)
        }
        change_summary.update({
            "day_index": day_index,
            "activity_id": activity_id,
            "title": new_item.get("title"),
            "start_time": new_item.get("start_time"),
            "time_note": new_item.get("time_note"),
            "duration_minutes": new_item.get("duration_minutes"),
            "changed_fields": changed_fields,
        })
    elif operation == "remove":
        if removed_ids:
            change_summary.update({"removed_activity_ids": removed_ids})
        else:
            removed_item = existing[activity_id].model_dump(mode="json")
            change_summary.update({
                "day_index": day_index,
                "activity_id": activity_id,
                "title": removed_item.get("title"),
                "start_time": removed_item.get("start_time"),
            })
    elif operation == "move":
        change_summary.update({
            "day_index": day_index,
            "activity_id": activity_id,
            "target_day_index": target_day_index,
            "position": position,
        })
    elif added_ids:
        change_summary["added_activity_ids"] = added_ids


def _edit_append_run_baseline(change_summary, *, updated, new_revision,
                              execution_context, run_id, thread_id,
                              actor_user_id, persistence):
    """补充整轮变化摘要（相对本 Run 开始时的基线稿）；基线加载失败仅告警留痕。"""
    # 整轮变化（相对用户请求开始时的稿）：模型多次提交时，最终回复必须
    # 按本段总结，不能只引用最后一次提交，否则整体变化会以不可见的中间
    # 版本为基准。
    reader = (execution_context or {}).get("_execution_history_reader")
    baseline_revision_id = _baseline_revision(
        reader, run_id=run_id, thread_id=thread_id,
        actor_user_id=actor_user_id)
    if (baseline_revision_id
            and baseline_revision_id != new_revision.revision_id):
        try:
            baseline_revision = persistence.plan_store.get_revision(
                baseline_revision_id, actor_user_id)
            if baseline_revision is not None:
                diff = _plan_diff(baseline_revision.payload or {}, updated)
                change_summary["since_run_start"] = {
                    "baseline_revision_id": baseline_revision_id,
                    **diff,
                    "note": ("本次回复描述的变化以本段为准：基线是用户请求开始时"
                             "的工作稿，不是上一次提交；unchanged_days 可直接"
                             "表述为“其余天保持不变”。"),
                }
        except Exception as exc:  # noqa: BLE001 — 基线加载失败不阻断保存,但须留痕
            _LOG.warning(
                "整轮变化基线加载失败(回执缺 since_run_start): run=%s thread=%s err=%s",
                run_id, thread_id, type(exc).__name__)


def _with_edit_receipt(exc, tool_name, arguments):
    """编辑失败异常补充结构化 ``edit_receipt``（失败目标 + 领域错误码）。

    只增不改：原 message/details 原样保留（中文文案仅供模型展示），
    ``details["edit_receipt"]`` 供内核按结构化目标跟踪未消解失败，
    替代旧内核对错误文案的字符串匹配。
    """
    targets = call_targets(tool_name, arguments)
    code = classify_failure(exc.error.details)
    receipt = EditReceipt(
        targets=targets,
        failure_targets=failure_targets(code, tool_name, targets, exc.error.details),
        error_code=code.value,
    ).to_payload()
    details = dict(exc.error.details or {})
    details[EDIT_RECEIPT_KEY] = receipt
    return HarnessRuntimeError.from_error(
        code=exc.code, message=exc.error.message, retryable=exc.retryable,
        details=details, run_id=exc.error.run_id,
        correlation_id=exc.error.correlation_id)


def build_edit_working_draft_tools(resolver, place_scope_provider=None, poi_provider=None,
                                   report_readiness_provider=None):
    async def edit(operation, receipt_arguments, expected_draft_version=_UNSET, expected_revision_id=_UNSET,
                   days=None, activities=None, day_index=None, activity_id=None, activity_ids=None,
                   position=None, target_day_index=None, round_trip_required=None, *, actor_user_id=None, thread_id=None,
                   run_id=None, is_cancelled=None, execution_context=None, **fields):
        if not actor_user_id or not thread_id or not run_id or not callable(is_cancelled):
            raise _error(ErrorCode.VALIDATION_ERROR, "缺少可信的会话执行上下文")
        # 报告 Run 读取冻结版本，只能写解说；后续规划 Run 可以继续编辑。
        context = execution_context or {}
        report_active = bool(context.get("report_action")
                             or context.get("report_request_key"))
        if not report_active:
            # 自主启动的报告同样按本 Run 的任务归属判定，历史未结算操作
            # 不应把整个对话永久锁成报告阶段。
            composition = resolver()
            deps = getattr(composition, "deps", None) or composition
            report_service = getattr(deps, "report_service", None)
            operations = getattr(report_service, "operations", None)
            if operations is not None:
                try:
                    latest = operations.latest_for_run(run_id, actor_user_id)
                except Exception:  # noqa: BLE001 — 查询失败不阻断正常编辑
                    latest = None
                report_active = bool(latest and latest.get("status") == "open")
        if report_active:
            raise _error(
                ErrorCode.VALIDATION_ERROR,
                "报告任务进行中不能修改工作稿：请基于当前工作稿写报告；"
                "若工作稿确实缺条件，先结束本次报告、补齐后再生成。",
                details={"kind": "report_task_read_only",
                         "next_step": "直接用 read_working_draft 的现有内容写 notes；"
                                      "不要编辑工作稿，也不要重新 begin_report_task。"})
        _cancel(is_cancelled)
        persistence = resolver().persistence
        draft, plan, revision, current = working_snapshot(persistence.planning_store, persistence.plan_store, thread_id, actor_user_id)
        # 一次编辑内共享坐标证据缓存：同一地名只查一次，不随活动数放大。
        evidence = _RouteEvidence(persistence, draft, actor_user_id)
        # 版本对齐：省略 expected_* 时使用本 Run 实际读取/保存过的快照
        # （服务端回执），显式传入时仍按 CAS 校验；绝不自动取最新版本覆盖。
        receipts = context.get("_working_receipts")
        basis = None
        if isinstance(receipts, Mapping):
            # 最新已读/已保存快照优先（read-after-write 不得倒回旧写回执）。
            candidate = receipts.get("basis")
            if isinstance(candidate, Mapping):
                basis = candidate
            else:
                for key in ("read", "write"):
                    candidate = receipts.get(key)
                    if isinstance(candidate, Mapping):
                        basis = candidate
                        break
        if (basis is None and (expected_draft_version is _UNSET
                               or expected_revision_id is _UNSET)):
            raise _error(
                ErrorCode.VALIDATION_ERROR,
                "尚未在本 Run 读取或保存工作稿；先调用 read_working_draft 获取当前版本，"
                "或显式传入 expected_revision_id 与 expected_draft_version。",
                details={"kind": "edit_version_required",
                         "next_step": "调用 read_working_draft 读取当前版本后重试；"
                                      "省略版本参数时服务端会按本 Run 最近读取/保存的版本对齐。"})
        if expected_draft_version is _UNSET:
            expected_draft_version = basis.get("requirements_version")
        if expected_revision_id is _UNSET:
            expected_revision_id = basis.get("revision_id")
        if isinstance(expected_draft_version, bool) or expected_draft_version != draft.version:
            raise _error(ErrorCode.PLANNING_DRAFT_CONFLICT, "需求版本已变化，请读取最新工作稿",
                         details={"kind": "requirements_version_conflict",
                                  "current_draft_version": draft.version,
                                  "next_step": "用 read_working_draft 读取当前版本，再按 requirements_version 提交。"})
        if expected_revision_id != (revision.revision_id if revision else None):
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "工作版本不匹配，请读取最新工作稿",
                         details={"kind": "revision_conflict",
                                  "current_revision_id": revision.revision_id if revision else None,
                                  "next_step": "用 read_working_draft 读取当前 working_revision_id，原样作为 expected_revision_id；没有工作版本时使用 JSON null。"})
        if current is None:
            name = draft.requirements.value_of("departure_location")
            current = ActivityPlan(departure=Place(place_id=name, name=name) if name else None)
        requested_days = draft.requirements.value_of("travel_days")
        departure_date = draft.requirements.value_of("plan_date")
        raw = current.to_payload()
        raw["requirements_version"] = draft.version
        if round_trip_required is not None:
            if not isinstance(round_trip_required, bool):
                raise _error(ErrorCode.VALIDATION_ERROR, "往返要求必须是布尔值")
            raw["round_trip_required"] = round_trip_required
        raw["requested_days"], raw["departure_date"] = requested_days, departure_date
        VisitScope.from_requirements(draft.requirements).apply(raw)
        by_day = {day["day_index"]: day for day in raw["days"]}
        existing = {item.activity_id: item for day in current.days for item in day.items}

        if operation in {"update", "remove", "move"} \
                and not (operation == "remove" and activity_ids):
            requested_title = (fields or {}).get("title") if operation == "update" else None
            located_day, located_id, candidates = _edit_locate_activity(
                current, activity_id, day_index, requested_title)
            if located_id:
                day_index, activity_id = located_day, located_id
                # 活动 ID 可单独定位，模型填的日序也可能已过时。整日替换
                # 只能消解实际所属日的更新失败，不得误用调用时声明的日期。
                if operation == "update":
                    receipt_arguments.update(day_index=located_day, activity_id=located_id)
            elif candidates:
                raise _error(
                    ErrorCode.VALIDATION_ERROR,
                    "目标活动不唯一，不能自动定位；请用 activity_id 指定",
                    details={"kind": "activity_ambiguous",
                             "candidates": [{"day_index": day, "activity_id": item}
                                            for day, item in candidates[:8]],
                             "next_step": "从 read_working_draft 选择唯一 activity_id。"})
            else:
                suggestion = _edit_activity_id_suggestion(current, activity_id)
                if suggestion:
                    _edit_raise_activity_id_incomplete(activity_id, suggestion)
        # activity_id 全稿唯一：按 ID 更新/删除/移动时由模型提供的 activity_id 定位所
        # 属日序，无需额外传 day_index。
        if operation in {"update", "remove", "move"} and day_index is None and activity_id:
            day_index = next((day.day_index for day in current.days
                              for item in day.items if item.activity_id == activity_id), None)
        if operation in {"update", "remove", "move"} and day_index is None \
                and not (operation == "remove" and activity_ids):
            suggestion = _edit_activity_id_suggestion(current, activity_id)
            if suggestion:
                _edit_raise_activity_id_incomplete(activity_id, suggestion)
            raise _error(ErrorCode.VALIDATION_ERROR,
                "目标活动不存在或缺少 day_index，本次编辑未生效",
                details={"kind": "activity_target_not_found",
                         "next_step": "请用 read_working_draft 返回的 activity_id 与所属日序重试。"})
        added_ids = []
        removed_ids: list[str] = []
        dropped_days: list[int] = []

        try:
            if operation == "replace_days":
                _edit_replace(days, by_day=by_day, requested_days=requested_days,
                              departure_date=departure_date, persistence=persistence,
                              draft=draft, actor_user_id=actor_user_id,
                              evidence=evidence, added_ids=added_ids)
            elif operation in {"add", "add_many"}:
                _edit_add(activities, fields, day_index, position, by_day=by_day,
                          requested_days=requested_days, departure_date=departure_date,
                          operation=operation, persistence=persistence, draft=draft,
                          actor_user_id=actor_user_id, evidence=evidence,
                          added_ids=added_ids)
            elif operation == "remove" and activity_ids:
                removed_ids = _edit_remove(activity_ids, raw, by_day=by_day,
                                           current=current)
            else:
                target = _edit_day(by_day, requested_days, departure_date,
                                   operation, day_index)
                items = target["items"]
                if operation == "reorder":
                    _edit_reorder(target, items, activity_ids)
                else:
                    index = next((i for i, item in enumerate(items) if item["activity_id"] == activity_id), None)
                    if index is None:
                        suggestion = _edit_activity_id_suggestion(current, activity_id)
                        if suggestion:
                            _edit_raise_activity_id_incomplete(activity_id, suggestion)
                        raise _error(
                            ErrorCode.VALIDATION_ERROR, "目标活动不存在，本次编辑未生效",
                            details={"kind": "activity_target_not_found",
                                     "next_step": "用 read_working_draft 核对所属日序和完整 activity_id 后重试。"})
                    if operation == "update":
                        changes = _same_day_updates(items, activity_id, fields, receipt_arguments)
                        for pos, item in enumerate(items):
                            key = item["activity_id"]
                            if key in changes:
                                items[pos] = _edit_proposal(
                                    changes[key], old=existing[key], day_index=day_index,
                                    position=pos + 1, persistence=persistence, draft=draft,
                                    actor_user_id=actor_user_id, evidence=evidence,
                                    added_ids=added_ids)
                    elif operation == "remove":
                        items.pop(index)
                    elif operation == "move":
                        _edit_move(items, index, target_day_index, position,
                                   by_day=by_day, requested_days=requested_days,
                                   departure_date=departure_date)
                    else:
                        raise ValueError("未知工作稿编辑动作")
            dropped_days = _edit_truncate(by_day, requested_days)
            raw["days"] = [by_day[key] for key in sorted(by_day)]
            # 服务端补营业时间原文：装配了 POI provider 时按 place_id 拉
            # 详情并以提供方原文为准（覆盖模型自带文本）；失败/查无则保留
            # 原值，都不阻断落稿，只影响后续时段冲突发现项。
            _poi = poi_provider() if callable(poi_provider) else poi_provider
            if _poi is not None:
                await _enrich_opening_hours(by_day, current, _poi)
            _edit_validate_days(by_day, operation)
            updated = ActivityPlan.from_payload(raw)
        except ValidationError as exc:
            _edit_validation_error(exc, days)
        except ValueError as exc:
            _edit_request_invalid(exc, operation, days)
        except (KeyError, TypeError):
            raise _error(
                ErrorCode.VALIDATION_ERROR, "活动结构、时间或地点链冲突，请检查提案",
                details={
                    "kind": "activity_validation",
                    "operation": "replace_days" if days else operation,
                    "next_step": (
                        "按活动字段修正后重试；时间重叠调整 start_time/duration；"
                        "交通活动起点须等于前一落点。这次编辑没有产生工作稿；修正后必须再次调用 "
                        "工作稿编辑工具落稿。"),
                }) from None
        route_issues = _route_schedule_validation_issues(
            persistence, draft, actor_user_id, updated, evidence)
        if route_issues:
            _edit_route_conflict_error(route_issues, operation=operation, days=days)
        protected = {pref.heritage_id for pref in draft.manual_preferences}
        before = {item.heritage_id for item in existing.values()} & protected
        after = {item.heritage_id for value in updated.days for item in value.items}
        if before - after:
            raise _error(
                ErrorCode.VALIDATION_ERROR, "手选项目不可静默删替；先明确更新用户要求",
                details={
                    "kind": "manual_preference_protected",
                    "protected_heritage_ids": sorted(before - after),
                    "next_step": (
                        "确认用户是否明确要求删除或替换这些手选项目；得到确认后先更新需求，"
                        "再提交工作稿。未确认前保留原活动。"),
                })
        _cancel(is_cancelled)
        if plan is None:
            plan = persistence.plan_store.create_plan(str(uuid4()), thread_id, actor_user_id)
        new_revision = PlanRevision(revision_id=str(uuid4()), plan_id=plan.plan_id, thread_id=thread_id,
            based_on_revision_id=expected_revision_id, status=RevisionStatus.WORKING,
            payload=updated.to_payload(), created_by_user_id=actor_user_id)
        persistence.plan_store.append_working_revision(new_revision, actor_user_id,
            expected_revision_id=expected_revision_id, expected_requirements_version=draft.version)
        plan = persistence.plan_store.get_plan(plan.plan_id, actor_user_id)
        scope = (place_scope_provider(
            thread_id=thread_id, actor_user_id=actor_user_id, plan=updated)
            if place_scope_provider is not None else None)
        # 成功落稿摘要：让最终回复以工具结果为准，避免模型把“想改”说成“已改”。
        # saved_statement 是权威保存状态：同一 Run 内多次提交时，成功回执
        # 必须携带不可被历史失败覆盖的表述，避免模型把早前失败序列当成
        # 最终状态、把已落稿说成"未保存成功"。
        change_summary: dict = {
            "operation": operation,
            "working_revision_id": new_revision.revision_id,
            "saved_statement": (
                "本次提交已保存，当前行程已更新；此前失败的尝试不改变"
                "本结论，最终回复对保存状态的描述以本回执为准。"),
        }
        if dropped_days:
            change_summary["dropped_days"] = dropped_days
        _edit_change_summary(change_summary, operation=operation, existing=existing,
                             updated=updated, activity_id=activity_id,
                             day_index=day_index, target_day_index=target_day_index,
                             position=position, removed_ids=removed_ids,
                             added_ids=added_ids)
        if operation == "update" and len(changes) > 1:
            change_summary["rescheduled_activity_ids"] = list(changes)[1:]
        _edit_append_run_baseline(change_summary, updated=updated,
                                  new_revision=new_revision,
                                  execution_context=execution_context, run_id=run_id,
                                  thread_id=thread_id, actor_user_id=actor_user_id,
                                  persistence=persistence)
        prediction = (report_readiness_provider(
            thread_id=thread_id, actor_user_id=actor_user_id,
            plan_payload=new_revision.payload)
            if report_readiness_provider is not None else None)
        view = working_view(draft, plan, new_revision, updated, place_scope=scope,
                            report_prediction=prediction)
        # 成功回执只携带版本/变化摘要/交付状态；完整逐日活动不随每次编辑重复
        # 注入上下文——需要完整视图时由 read_working_draft 按需读取。
        return {
            "saved": True,
            "stage": view["stage"],
            "draft_id": view["draft_id"],
            "plan_id": view["plan_id"],
            "working_revision_id": view["working_revision_id"],
            "requirements_version": view["requirements_version"],
            "latest_report_id": view["latest_report_id"],
            "requested_days": view["requested_days"],
            "planned_day_indices": view["planned_day_indices"],
            "missing_day_indices": view["missing_day_indices"],
            "delivery": view["delivery"],
            "findings": view["findings"],
            "activity_ids": added_ids,
            "change_summary": change_summary,
            "view_note": (
                "回执已含保存状态与变化摘要，不含完整逐日工作稿；继续修改未涉及的活动、"
                "逐字核对或重新生成报告前，如缺少当前正文，调用 read_working_draft 读取"
                "当前版本（同版本首次读取返回完整内容）。"),
        }

    def _bind(operation):
        tool_name = EDIT_TOOL_BY_OPERATION[operation]
        # 显式声明可注入形参（执行器按签名判定注入）：与 edit() 同签名，
        # 仅 operation 由工具自身绑定，模型不再传 operation 字段。
        async def _tool(expected_draft_version=_UNSET, expected_revision_id=_UNSET,
                        days=None, activities=None, day_index=None, activity_id=None,
                        activity_ids=None, position=None, target_day_index=None,
                        round_trip_required=None, *, actor_user_id=None, thread_id=None,
                        run_id=None, is_cancelled=None, execution_context=None, **fields):
            # 定位前按请求记录目标。更新定位成功后回填真实活动与所属日，
            # 成功和失败走同一口径，原始请求保留在调用记录中。
            receipt_arguments = {
                "days": days, "activities": activities, "day_index": day_index,
                "activity_id": activity_id, "activity_ids": activity_ids,
                "target_day_index": target_day_index,
            }
            try:
                result = await edit(
                    operation, receipt_arguments, expected_draft_version,
                    expected_revision_id=expected_revision_id, days=days,
                    activities=activities, day_index=day_index, activity_id=activity_id,
                    activity_ids=activity_ids, position=position,
                    target_day_index=target_day_index,
                    round_trip_required=round_trip_required,
                    actor_user_id=actor_user_id, thread_id=thread_id, run_id=run_id,
                    is_cancelled=is_cancelled, execution_context=execution_context,
                    **fields)
            except HarnessRuntimeError as exc:
                raise _with_edit_receipt(exc, tool_name, receipt_arguments)
            # 批量删除与单条定位共用工具，只有实际删除的活动才能消解旧失败。
            if operation == "remove":
                receipt_arguments = result["change_summary"]
                if receipt_arguments.get("removed_activity_ids"):
                    receipt_arguments = {"activity_ids": receipt_arguments["removed_activity_ids"]}
            targets = call_targets(tool_name, receipt_arguments)
            result[EDIT_RECEIPT_KEY] = EditReceipt(
                targets=targets,
                covers_targets=tuple(
                    target for target in targets if target.startswith("day:"))
                if tool_name == "replace_itinerary_days" else (),
                requirement_version=(result.get("requirements_version")
                                     if isinstance(result.get("requirements_version"), int)
                                     and not isinstance(result.get("requirements_version"), bool)
                                     else None),
            ).to_payload()
            return result

        return _tool

    operations = ("replace_days", "add", "update", "remove", "reorder", "move")
    return [AsyncTool(descriptor, _bind(operation))
            for descriptor, operation in zip(
                edit_working_draft_descriptors(), operations, strict=True)]
