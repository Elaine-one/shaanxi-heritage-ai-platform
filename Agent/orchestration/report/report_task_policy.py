"""Report business policy; the generic runtime never inspects report tool names."""
import logging

from Agent.domain.planning_draft.planning import budget_value_is_unspecified
from Agent.runtime.execution.task_policy import TaskContract
from Agent.runtime.tooling.tool_names import EDIT_TOOL_NAMES

_LOG = logging.getLogger(__name__)
from Agent.domain.itinerary.activity_plan import DELIVERY_GAP_LABELS
from Agent.domain.plan_artifacts.report_operation import settlement_operation_outcome


def _retained(operation):
    """Old-report copy follows the persisted pointer, never a fixed claim."""
    # 对游客说"当前行程/上一份攻略"。
    if operation and operation.get("expected_latest_report_id"):
        return "当前行程已保留；上一份攻略仍可查看。"
    return "当前行程已保留；这次没有生成可下载的攻略。"


#: 报告阶段允许暴露的工具（根治"报告里改稿/反复全量检索"）。
#: 保留工作稿/研究只读与少量补查能力；不含编辑、规划工具。
REPORT_STAGE_TOOLS = (
    "begin_report_task", "save_travel_report",
    "read_working_draft", "read_thread_research", "read_spill",
    "query_heritage_graph",
    "lookup_travel_route", "lookup_travel_weather",
    "lookup_travel_location", "lookup_travel_transit",
    "amap_maps_text_search", "amap_maps_search_detail",
    "amap_maps_around_search", "internet_search",
    "search_heritage_knowledge", "load_skill", "search_tools",
    "fetch_webpage", "read_execution_history", "ask_user",
)


#: 截断时需要完整的是一次工具调用，参数范围由当前冻结的目标决定。
REPORT_TRUNCATION_DECLARATIONS = {
    "truncation_save_tool": "save_travel_report",
    "truncation_tool_note": (
        "报告尚未保存时最终须以完整 save_travel_report 调用落库。"),
    "truncation_note": (
        "上一条响应在准备调用 save_travel_report 时因单步输出上限"
        "被截断，工具未执行、报告未保存。请不要重复已输出的内容；"
        "按本次任务绑定的范围压缩待提交内容，保留关键事实与风险，"
        "删去重复铺陈，然后在单步内重新完整调用 "
        "save_travel_report。"),
    "truncation_resume_note": (
        "上一条报告回复因长度上限未写完。请不要重复已经输出的内容，"
        "从中断处继续前先压缩后续篇幅；报告尚未保存，最终须以完整 "
        "save_travel_report 调用落库。"),
}

#: 墙钟收尾文案（原内核硬编码文案迁为任务声明，逐字一致；消费方
#: notes._wall_clock_gate_note 非保存态分支优先取本声明）。
REPORT_WALL_CLOCK_NOTE = (
    "这次攻略处理到时间上限前剩余时间不足，已停止继续调用模型；"
    "攻略是否已保存以攻略卡的实际状态为准。"
    "如还有未完成事项，可回复「继续」接着处理。")


def _finalization_instruction(*, allowed_tools, local_edit: bool | None) -> str:
    """目标尚未形成时先绑定，避免提前指定全文或局部提交。

    阶段感知：阶段禁改稿（工具面不含编辑工具）时不能教模型改稿；保存
    形态按局部编辑声明区分（edit_sections 任务禁止传 content）。
    """
    # 与内核既有口径一致：空工具面 = 不限制（可改稿）；非空且不含编辑
    # 工具 = 阶段禁改稿。
    can_edit = not (allowed_tools and not EDIT_TOOL_NAMES.intersection(allowed_tools))
    edit_step = (
        "按回执修正冲突，联动改时可通过 update_activity 一次提交"
        if can_edit else
        "本阶段不能修改工作稿：只修正报告正文表达，"
        "工作稿缺口如实标注并结束本次报告")
    if local_edit is None:
        save_step = "先用 begin_report_task 形成目标，再按绑定范围调用 save_travel_report。"
    elif local_edit:
        save_step = ("调用 save_travel_report 提交本次局部修改（新标题、edits 或预算分项 expenses，"
                     "禁止传 content，不重写未指定章节）。")
    else:
        save_step = "调用 save_travel_report 保存完整攻略。"
    return ("进入收尾预留：停止非关键研究和拓展，按需核对当前工作稿；"
            + edit_step + "；" + save_step +
            "来源确实变化时才用 begin_report_task + supersedes_operation_id 重绑定，保持 "
            "purpose/core_requirements 不变。不能把未完成任务说成成功；辅助未知可如实标注，"
            "核心缺口必须保留。")


def _trip_facts_text(facts) -> str:
    if not facts:
        return ""
    nights = facts.get("nights") or {}
    lodging = facts.get("lodging") or {}
    route = facts.get("route") or {}
    parts = [f"{facts.get('day_count')} 天"]
    if nights.get("value") is not None:
        prefix = "" if nights.get("status") == "confirmed" else "预计 "
        parts.append(f"{prefix}{nights['value']} 晚")
    elif lodging.get("unresolved_nights"):
        parts.append("住宿晚数未确认")
    expected_nights = int(lodging.get("expected_nights") or 0)
    if lodging.get("status") == "confirmed" and lodging.get("area_only"):
        rows = "、".join(
            f"{row['city']}{row['nights']}晚" for row in lodging.get("by_city") or []
            if row.get("city") and row.get("city") != "unknown")
        parts.append(f"住宿仅锁定区域与晚数：{rows}（具体酒店未定，不要写成已确认酒店；"
                     "预订状态以订单为准，不要断言已预订或未预订）")
    elif lodging.get("status") == "confirmed":
        rows = "、".join(
            f"{row.get('city')}{row.get('nights')}晚"
            for row in lodging.get("by_city") or []
            if row.get("city") and row.get("city") != "unknown")
        parts.append(f"住宿已列入：{rows}（预订状态以订单为准，不要写成已预订，也不要断言未预订）")
    elif expected_nights > 0 or lodging.get("status") in {"partial", "unconfirmed", "arranged"}:
        bits = []
        if int(lodging.get("confirmed_nights") or 0):
            bits.append(f"已列入 {int(lodging.get('confirmed_nights') or 0)} 晚住宿")
        if int(lodging.get("unassigned_nights") or 0):
            bits.append(f"{int(lodging.get('unassigned_nights'))} 晚尚未确定地点")
        if int(lodging.get("missing_nights") or 0):
            bits.append(f"{int(lodging.get('missing_nights'))} 晚未安排住宿")
        if int(lodging.get("self_arranged_nights") or 0):
            bits.append(f"{int(lodging.get('self_arranged_nights'))} 晚自行安排住宿")
        if int(lodging.get("no_lodging_nights") or 0):
            bits.append(f"{int(lodging.get('no_lodging_nights'))} 晚无需住宿")
        if expected_nights > 0:
            summary = "；".join(bits) if bits else "尚无住宿安排"
            parts.append(f"住宿覆盖 {expected_nights} 晚：{summary}；"
                         "不要写成已确定的城市分布或已确认酒店")
    if route.get("status") == "complete":
        verified_count = int(route.get("verified_count", route.get("provider_verified_count")) or 0)
        distance_count = int(route.get("distance_count") or 0)
        duration_count = int(route.get("duration_count") or 0)
        provider_km = float(route.get("provider_total_km", route.get("verified_total_km")) or 0)
        total_minutes = float(route.get("verified_total_minutes") or 0)
        details = []
        if distance_count and provider_km > 0:
            details.append(f"{distance_count} 段有里程，合计约 {provider_km:g} 公里")
        if duration_count and total_minutes > 0:
            details.append(f"{duration_count} 段有耗时，合计约 {total_minutes:g} 分钟")
        detail_text = ("（" + "，".join(details) + "）") if details else ""
        boundary = ("起终点含城市/区域级估算，不含站点、线路与班次，不能写成站点交通已核验"
                    if (route.get("region_level_only")
                        or int(route.get("region_endpoint_count") or 0) > 0)
                    else "不含实时班次与换乘，不能写成已核验站点交通")
        advisory_count = int(route.get("advisory_count") or 0)
        extra = (f"；另有 {advisory_count} 段未纳入测量" if advisory_count else "")
        parts.append(f"路线 {verified_count} 段已由地图服务返回估算{detail_text}；"
                     f"仅统计已测量路段，不得写成全程总里程或全程总耗时；{boundary}{extra}")
        if int(route.get("rail_advisory_count") or 0):
            parts.append("铁路段未纳入路线统计，车次与时长以 12306 为准，"
                         "不得把综合公交估算当高铁车程或硬编码最快时长")
    elif route.get("status") == "unverified_source":
        parts.append("路线记录来源不明，未核实，不能写成已验证")
    elif route.get("status") == "advisory_only":
        scheduled_count = int(route.get("scheduled_count") or 0)
        if scheduled_count:
            parts.append(f"班次时刻：{scheduled_count} 段采用结构化班次证据（未计入路线里程/耗时统计）；"
                         "正文对时刻、车次与依据等级的表述必须与下方班次事实一致")
        elif int(route.get("rail_advisory_count") or 0):
            parts.append("铁路段未纳入路线统计，车次与时长以 12306 为准，"
                         "不得把综合公交估算当高铁车程或硬编码最快时长")
        else:
            parts.append("步行/铁路/航班等路段未提供路线测量，不要自行估算里程")
    elif route.get("status") in {"partial", "unavailable", "mixed_provenance"}:
        unverified = route.get("unverified") or []
        provider_count = int(route.get("provider_verified_count", route.get("verified_count")) or 0)
        verified_count = int(route.get("verified_count") or 0)
        distance_count = int(route.get("distance_count") or 0)
        duration_count = int(route.get("duration_count") or 0)
        total_km = float(route.get("verified_total_km", route.get("provider_total_km")) or 0)
        total_minutes = float(route.get("verified_total_minutes") or 0)
        extent_parts = []
        if distance_count and total_km > 0:
            extent_parts.append(f"{distance_count} 段有里程合计约 {total_km:g} 公里")
        if duration_count:
            extent_parts.append(f"{duration_count} 段有耗时合计约 {total_minutes:g} 分钟")
        extent = ("，" + "，".join(extent_parts)) if extent_parts else ""
        if provider_count == verified_count:
            parts.append(f"路线仅 {provider_count} 段取得地图服务估算{extent}；"
                         f"{len(unverified)} 段未核实，不能写成全程总里程")
        else:
            unknown_count = int(route.get("unknown_count") or 0)
            mix = []
            if provider_count:
                mix.append(f"地图服务 {provider_count} 段")
            if unknown_count:
                mix.append(f"来源未核实 {unknown_count} 段")
            parts.append(f"路线已测量 {verified_count} 段（{'，'.join(mix)}）{extent}；"
                         f"{len(unverified)} 段未核实，不能写成全程总里程")
        if unverified:
            parts.append("未验证段：" + "；".join(
                f"第{row.get('day')}天「{row.get('title')}」{row.get('reason')}"
                for row in unverified[:5]))
    if any(row.get("reason") == "route_endpoint_too_coarse" for row in route.get("unverified") or ()):
        parts.append("区域坐标不能代表具体地点。相关路段须重新定位，勿沿用旧稿中的车程、到站时间或赶车保证。")
    schedule_rows = route.get("schedule_rows") or []
    if schedule_rows:
        basis_labels = {"reference": "参考班次", "target_date": "目标日期班次",
                        "confirmed": "已确认班次"}
        rows = []
        for row in schedule_rows[:8]:
            if not isinstance(row, dict):
                continue
            basis = str(row.get("basis") or "reference")
            date_text = str(row.get("service_date") or "未注日期")
            rows.append(
                f"第{row.get('day')}天 {row.get('service')} "
                f"{row.get('departure_time')}–{row.get('arrival_time')}"
                f"（{basis_labels.get(basis, '参考班次')}；{date_text}）")
        if rows:
            parts.append("结构化班次时刻（报告时间表已按此渲染）：" + "；".join(rows)
                         + "；不得把参考日期班次写成目标日已确认班次，"
                           "也不得另写一套与之冲突的车次/时刻")
    schedule_issues = route.get("schedule_issues") or []
    if schedule_issues:
        rows = [f"第{row.get('day')}天「{row.get('title')}」{row.get('message')}"
                for row in schedule_issues[:4] if isinstance(row, dict)]
        parts.append("班次证据与行程日期或来源不符（报告标为待确认，正文必须如实说明并交用户核实）："
                     + "；".join(rows))
    departures = route.get("departure_issues") or []
    if departures:
        parts.append("出发衔接待处理：" + "；".join(row["message"] for row in departures[:4])
                     + "。不得另编灵活活动的结束时间、假定已经到站或声称可以从容赶上。")
    route_conflicts = route.get("route_time_conflicts") or []
    if route_conflicts:
        parts.append(
            "路线耗时与日程冲突：" + "；".join(
                f"第{row.get('day')}天「{row.get('title')}」{row.get('message')}"
                for row in route_conflicts[:4])
            + "；这些是冻结行程中的真实时间冲突，报告状态为待确认，"
              "正文必须如实写明冲突与需要调整的地方，不能写成可直接执行或已改好")
    referenced = ((facts or {}).get("research") or {}).get("referenced_record_ids") or []
    if referenced:
        parts.append("当前工作稿引用的研究记录 ID：" + "、".join(str(x) for x in referenced[:20])
                     + "；未出现在这些引用中的历史研究记录只是背景资料，不能当作当前行程安排、"
                       "已替换活动或待核实事项的依据")
    heritage = (facts or {}).get("heritage") or []
    if heritage:
        names = "、".join(str(row["name"]) for row in heritage[:6] if row.get("name"))
        parts.append(f"行程关联项目（仅供辨认）：{names}。"
                     "只在逐日行程说明现场看点、参与条件和备选，不写项目简介、历史或名录资料。"
                     "项目存在不代表当天有演出、开放体验或可预约；不能把保护单位当作到访地点。")
    coverage = (facts or {}).get("coverage") or {}
    if coverage.get("meal_uncovered"):
        gaps = [str(day) for day in (coverage.get("meal_gap_days") or [])[:10]]
        gap_text = ("第 " + "、".join(gaps) + " 天") if gaps else "部分日期"
        parts.append(f"餐饮安排：{gap_text}未安排餐饮锚点；仅在受托范围内给出用餐区域/候选或明确写自由用餐"
                     "（可用 dining 活动/区域候选表达，不强制具体 POI，可先用只读工具查公开餐饮信息），"
                     "不能只写丰俭由人把选择全部推给用户")
    budget = ((facts or {}).get("budget") or {}).get("value")
    if budget_value_is_unspecified(budget):
        parts.append("预算未定：正文需给出费用口径与有依据的分项参考；能查到的公开票价/交通/餐饮"
                     "参考范围先查，查不到标待核实并说明估算方法；不要虚构总价，也不要把全部价格项推给用户")
    else:
        parts.append(f"用户预算为「{budget}」：保留原有合计范围和人数。用 expenses 汇总有依据的分项，"
                     "说明单位、来源和未覆盖项。缺价格时可按上限建议分配，注明是建议而非报价")
    structure = (facts or {}).get("structure") or {}
    important_implicit = structure.get("important_implicit_moves") or []
    if important_implicit:
        rows = [f"第{m.get('day_index')}天「{m.get('title')}」{m.get('from', {}).get('name')}"
                f" → {m.get('to', {}).get('name')}" for m in important_implicit[:4]]
        parts.append("重要跨城/跨行政区隐式移动（未安排显式交通，路线未测量）："
                     + "；".join(rows) + "；正文须提示此段交通未安排/需自行衔接，不能写成已核验交通")
    dependencies = structure.get("optional_dependencies") or []
    if dependencies:
        rows = []
        for row in dependencies[:4]:
            rows.append(f"第{row.get('day')}天「{row.get('title')}」起点是备选"
                        f"「{row.get('optional_title')}」")
        parts.append("备选依赖：" + "；".join(rows)
                     + "；备选未确定时该段不成立，正文须如实标注条件或建议改为从上一项确定安排出发")
    gap_count = int(structure.get("gap_count") or 0)
    if gap_count:
        rows = []
        for row in (structure.get("gaps") or [])[:4]:
            missing = "、".join(DELIVERY_GAP_LABELS.get(field, field)
                               for field in row.get("missing") or ())
            rows.append(f"第{row.get('day')}天「{row.get('title')}」缺{missing}")
        parts.append(f"核心安排仍有 {gap_count} 项缺口（" + "；".join(rows) + "），"
                     "正文必须如实标注为待补齐，不要写成已可执行")
    # 统一由末尾句号收束：句内句号保留，段尾句号/分号剥掉后再以分号连接，
    # 避免拼出「。……；」类双标点。
    cleaned = [part.strip().rstrip("。；") for part in parts if str(part).strip()]
    return (" 服务端行程事实（只读，正文必须原样使用，不要自行加减或估算）："
            + "；".join(cleaned) + "。")


class ReportTaskPolicy:
    def __init__(self, service):
        self.service = service

    def recover(self):
        return self.service.operations.settle_orphaned()

    def activate_run(self, *, run_id, thread_id, actor_user_id, execution_token, execution_context):
        """UI 动作在首个模型步前由服务端建操作；无声明则零副作用。"""
        action = (execution_context or {}).get("report_action")
        if not action:
            return
        core_requirements = action.get("core_requirements") or ()
        self.service.activate(actor=actor_user_id, thread_id=thread_id, run_id=run_id,
            execution_token=execution_token,
            expected_revision_id=action.get("expected_revision_id"),
            expected_requirements_version=action.get("expected_draft_version"),
            purpose=action.get("purpose"),
            core_requirements=core_requirements,
            # UI 显式选择的报告风格（schema 受控词表；None=未声明）：目标
            # 形成时 UI style 优先，模型未声明时默认 professional-handbook。
            style=action.get("style"),
            request_key=(execution_context or {}).get("report_request_key"),
            # UI 只声明用途时，任务先激活、目标留给模型首次声明形成；
            # UI 已携带用户核心要求时视为用户已形成，直接冻结。
            goal_pending=not core_requirements)

    def rebind_open_operations(self, *, run_id, thread_id, actor_user_id, execution_token):
        """resume/恢复准入换发新执行令牌后，把同 Run 的 open 操作重绑到新令牌。

        否则保存时的令牌严格比较会以"执行尝试已失效"拒绝已合法恢复的
        报告任务。重绑走 ``bind_attempt`` 的同一 Run 锁内核对（围栏语义
        不变），无 open 操作时零副作用。
        """
        for operation in self.service.operations.list_open_for_run(run_id, actor_user_id):
            self.service.operations.bind_attempt(
                operation["operation_id"], actor=actor_user_id,
                run_id=run_id, execution_token=execution_token)

    def _research_digest(self, thread_id, actor_user_id) -> str:
        """本会话已查资料摘要：注入任务注记，避免跨 Run 重查。

        复用 research_digest.build_research_digest，折叠重复查询并保留
        record_id、可用性与时间；按最新研究记录版本缓存，避免报告阶段
        每个钩子重复扫描研究库；只读、有界，查询失败不阻断报告任务。
        """
        research_store = getattr(getattr(self.service, "persistence", None),
                                 "research_store", None)
        if research_store is None:
            return ""
        cache = getattr(self, "_research_digest_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._research_digest_cache = cache
        version = None
        try:
            latest = research_store.list_for_thread(
                thread_id=thread_id, actor_user_id=actor_user_id, limit=1)
            if isinstance(latest, list) and latest:
                row = latest[0]
                version = row.get("record_id") or row.get("queried_at")
        except Exception:  # noqa: BLE001 — 版本探测失败时退化为不缓存
            version = object()
        key = (thread_id, actor_user_id, version)
        if key in cache:
            return cache[key]
        try:
            from Agent.runtime.session.research_digest import build_research_digest
            digest = build_research_digest(research_store, thread_id, actor_user_id) or ""
        except Exception as error:  # noqa: BLE001 — 摘要失败不阻断任务
            _LOG.warning("research digest skipped: %s", type(error).__name__)
            digest = ""
        cache[key] = digest
        return digest

    def current(self, *, run_id, thread_id, actor_user_id, execution_context=None):
        operation = self.service.operations.latest_for_run(run_id, actor_user_id)
        declared = (execution_context or {}).get("report_action")
        if not operation and not declared:
            return None
        if operation and operation["thread_id"] != thread_id:
            raise ValueError("report task scope mismatch")
        status, summary = "pending", "攻略还未保存。当前行程已保留。"
        if operation:
            purpose = (operation.get("goal") or {}).get("purpose")
            purpose_rule = (f"本次报告用途已由用户操作固定为 {purpose}；调用 begin_report_task 时"
                            f"必须传 purpose=\"{purpose}\"，只补 core_requirements，不得改换用途。"
                            if purpose else "")
            pending_instruction = (
                f"本次报告任务已激活但核心目标尚未形成（操作 {operation['operation_id']}）。"
                + purpose_rule +
                "读取当前工作稿与真实用户消息/需求快照，调用 begin_report_task 声明 purpose 与 "
                "core_requirements；purpose=executable 时至少一条来自用户/需求快照的明确核心目标"
                "（日期/天数、必看非遗/体验、指定到访、返程或其他明确安排），不可传空列表；"
                "形成后目标冻结，不能删改用户要求。若工作稿在激活后已变化，"
                "不传空目标的静默替换——用当前 expected_revision_id/expected_draft_version 并传 "
                f"supersedes_operation_id={operation['operation_id']} 重新绑定并形成目标。"
                "begin_report_task 成功后直接使用返回的 operation_id 调用 save_travel_report，不要重复 begin 或改写已形成目标。"
                "不能以空目标直接发布。")
        else:
            pending_instruction = (
                "本次报告任务已激活但核心目标尚未形成：读取当前工作稿与真实用户消息/需求快照，"
                "先调用 begin_report_task 声明 purpose 与 core_requirements（executable 至少一条"
                "用户明确的日期/天数、必看非遗/体验、指定到访、返程或其他安排；仅 draft 可空）；"
                "形成后目标冻结。"
                "begin_report_task 成功后直接使用返回的 operation_id 调用 save_travel_report，不要重复 begin 或改写已形成目标。"
                "不能只在对话中宣称完成；无法落实时准确说明缺口。")
        if operation:
            if operation["status"] == "saved":
                status = operation["assessment"]
                # 区分"已保存"与"还有待确认事项"，不再用"已保存预览/
                # 待确认预览"这类内部组合词。
                # needs_decision 也会以 saved 落库（预览语义），措辞必须与
                # 卡片"攻略已保存"一致，不得写"还未保存"；partial 不承诺
                # "报告里已逐条标注"（缺日/核心未验证类 partial 只有状态条）。
                purpose = (operation.get("goal") or {}).get("purpose")
                complete_summary = ("出行攻略已生成并保存。"
                                    if purpose == "executable"
                                    else "意向预览已生成并保存。")
                summary = {"complete": complete_summary,
                           "partial": "攻略已保存；其中部分安排还需要核实或确认。",
                           "needs_decision": "攻略已保存（待确认版）：还需要你确认"
                                             "几项核心安排，再生成最终版。"}[status]
                # 仅从已保存版本摘录。历史文件可能没有可读的章节快照。
                if hasattr(self.service, "saved_confirmation"):
                    try:
                        confirmation = self.service.saved_confirmation(operation, actor_user_id)
                    except Exception as error:  # 已保存的事实不因附加说明不可读而改变
                        _LOG.warning("report confirmation unavailable: %s", type(error).__name__)
                        confirmation = ""
                    summary += " 可在攻略卡片查看或下载 HTML。"
                    if confirmation:
                        summary += "\n\n攻略中的出发前确认\n\n" + confirmation
            elif operation["status"] != "open":
                status = "failed"
                summary = "本次攻略未完成保存。" + _retained(operation)
            elif operation["goal_state"] == "formed":
                purpose = (operation.get("goal") or {}).get("purpose")
                summary = ("这次攻略还没保存：内容与核对要求已经就绪，继续完成保存即可。"
                           + _retained(operation))
                # 唯一一段“尚未交付”注记（重绑后 operation_id 以当前有效操作
                # 为准，不再并存“最新/本操作”两种口径）。
                pending_instruction = (
                    f"本次报告任务尚未交付（操作 {operation['operation_id']}"
                    + (f"，用途已固定为 {purpose}" if purpose else "") +
                    "）：按本轮 export-preview 技能完成只读核对、必要补查与写作；"
                    "活动或需求已修改时，先用 begin_report_task 传 "
                    "supersedes_operation_id 显式重新绑定并保持 purpose/核心目标一致，"
                    "随后调用 save_travel_report 保存（operation_id 以当前有效操作为准）。"
                    "一次提交本轮修改，控制在单步输出上限内；细化的正文结构、查证和"
                    "冲突处理规范以 export-preview 技能/参考规范为准。"
                    "手册只写现场看点与出行安排，不写项目简介、历史、名录和保护资料。"
                    "只为影响到访的缺口补查场馆或主办方公告，注明来源与查询时间；"
                    "铁路车次与时长以 12306 为准，不能把综合公交估算当高铁车程；"
                    "解说沿用冻结的预算、时间与住宿晚数，不按天数推算住宿。路线数据须核对起终点、方向及方式，缺证据就留待核实。不得改动冻结工作稿的路线、预算、住宿、时间与行程事实。"
                    "不能只在对话中宣称完成；无法落实时准确说明缺口。")
            else:
                summary = ("这次攻略还没保存：需要继续完成生成；"
                           + _retained(operation))
        # expected_latest_report_id 仅用于版本校验。局部编辑范围由冻结目标指定。
        scope = ((operation or {}).get("goal") or {}).get("edit_sections")
        formed_open = (operation is not None and operation["status"] == "open"
                       and operation.get("goal_state") == "formed")
        if scope and formed_open:
            pending_instruction = (
                f"已绑定上一版攻略。仅修改 {', '.join(scope)}，使用本操作 {operation['operation_id']} "
                "调用 save_travel_report 一次提交指定的新标题、edits 或预算分项 expenses，不传 content，不重写其他章节。"
                "沿用冻结的行程事实，旧文片段仅作编辑资料。需调整行程时交回规划，不在正文中改写时间。")
        elif formed_open:
            pending_instruction += " 用 title 和 content 提交完整攻略，需改变行程事实时先回到规划对话。"
            conflicts = (self.service.current_report_conflicts(operation)
                         if hasattr(self.service, "current_report_conflicts") else [])
            frozen_conflicts = [row for row in conflicts
                                if row.get("scope") != "supplementary"]
            supplementary_conflicts = [row for row in conflicts
                                       if row.get("scope") == "supplementary"]
            if frozen_conflicts:
                core = [row for row in frozen_conflicts if not row.get("optional")]
                optional = [row for row in frozen_conflicts if row.get("optional")]
                pending_instruction += (
                    " 服务端已检测到以下冻结行程冲突，必须在对应日解说里逐条写明："
                    "原安排时间、资料开放时段、调整后会与什么重叠。"
                    "核心项目的冲突需要用户决定；可选项目只需提示可跳过或按开放时段自行调整，"
                    "不要把它写成阻断主行程。不能忽略，也不能把调整后的时间写成已定安排："
                    + "；".join(f"第 {row['day']} 天「{row['activity_title']}」"
                                f"{'（可选）' if row.get('optional') else '（核心）'}：{row['message']}"
                                for row in (core + optional)[:5]))
            if supplementary_conflicts:
                pending_instruction += (
                    " 报告阶段补查新发现以下与冻结行程安排不一致的信息（冻结工作稿未被改动）："
                    + "；".join(f"第 {row['day']} 天「{row['activity_title']}」"
                                f"{'（可选）' if row.get('optional') else '（核心）'}：{row['message']}"
                                for row in supplementary_conflicts[:5])
                    + "。正文必须写明该补查结论及其来源与查询时间，说明行程仍按冻结原安排未改动、"
                      "需用户决定是否回到规划对话调整；核心冲突时本报告会被标为待确认（needs_decision），"
                      "不得写成最终可执行或已按补查结果改好。")
            facts = (self.service.current_trip_facts(operation)
                     if hasattr(self.service, "current_trip_facts") else None)
            pending_instruction += _trip_facts_text(facts)
        digest = "" if scope or status != "pending" else self._research_digest(thread_id, actor_user_id)
        if digest:
            pending_instruction += " " + digest
        # 阶段工具面单一来源：allowed_tools 字段与收尾声明的 can_edit 判定
        # 消费同一值（REPORT_STAGE_TOOLS），不再各写一份。
        stage_tools = REPORT_STAGE_TOOLS
        return TaskContract(key="report",
            # 单次生成约 5–12 步；保留余量覆盖补查与一次结构修正。
            token_budget=600000, model_steps=35, tool_rounds=30,
            share_planning_budget=True,
            allowed_tools=stage_tools,
            wall_seconds=900,
            reserve_tokens=64000, reserve_steps=3, reserve_seconds=90, output_tokens=16384,
            pending_instruction=pending_instruction,
            status=status, summary=summary, operation_id=operation["operation_id"] if operation else None,
            # 任务域声明：引导抑制、截断重试族、墙钟收尾与激活注记前缀
            # 由本策略声明，内核只消费声明。
            guidance_mode="none",
            retry_on_truncation=True,
            **REPORT_TRUNCATION_DECLARATIONS,
            finalization_instruction=_finalization_instruction(
                allowed_tools=stage_tools, local_edit=bool(scope) if formed_open else None),
            wall_clock_note=REPORT_WALL_CLOCK_NOTE,
            activation_note_prefix="本次报告任务已激活：",
            input_state={**{key: operation[key] for key in (
                "operation_id", "goal_state", "goal", "source_revision_id", "requirements_version")},
                "result_artifact_id": operation.get("result_artifact_id")}
                if operation else None)

    def settle(self, *, run_id, actor_user_id, execution_token, status, error_code=None):
        if status in {"waiting_for_user", "running", "queued"}:
            return
        operation = self.service.operations.latest_for_run(run_id, actor_user_id)
        if not operation or operation["status"] != "open":
            return
        if execution_token is None:
            # 停放的交互已释放执行租约，取消后由持久化 owner 核对终态
            # 与租约缺席，再关闭该 Run 的报告操作，不能伪造执行令牌。
            if status == "cancelled":
                self.service.operations.settle_orphaned(run_id=run_id)
            return
        # Validate the closed settlement mapping before writing the execution
        # fence: an invalid status must not mutate the operation's token.
        final, reason = settlement_operation_outcome(status, error_code)
        self.service.operations.bind_attempt(operation["operation_id"], actor=actor_user_id,
            run_id=run_id, execution_token=execution_token, allow_terminal=True)
        self.service.operations.finish(operation["operation_id"], actor=actor_user_id, run_id=run_id,
            execution_token=execution_token, status=final, reason_code=reason)
