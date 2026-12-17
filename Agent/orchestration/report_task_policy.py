"""Report business policy; the generic runtime never inspects report tool names."""
import json
import logging

from Agent.runtime.task_policy import TaskContract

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
    else:
        parts.append("住宿晚数未确认")
    if lodging.get("status") == "confirmed":
        rows = "、".join(
            f"{row['city']}{row['nights']}晚" for row in lodging.get("by_city") or []
            if row.get("city") and row.get("city") != "unknown")
        if lodging.get("area_only"):
            parts.append(f"住宿仅锁定区域与晚数：{rows}（具体酒店与是否预订未确认，"
                         "不要写成已确认酒店或已预订）")
        else:
            parts.append(f"住宿已列入：{rows}（是否已预订未确认，不要写成已预订）")
    elif lodging.get("status") == "partial":
        unassigned = int(lodging.get("unassigned_nights") or 0)
        if unassigned:
            parts.append(f"住宿仅部分落位：{unassigned} 晚尚未确定地点，不要写成已确定城市分布")
        else:
            parts.append("住宿夜次仅部分已列入工作稿，不要写成已确定的城市分布")
    elif lodging.get("status") == "unconfirmed":
        parts.append("住宿夜次未在工作稿锁定，不要写成已确定的城市分布")
    if route.get("status") == "complete":
        provider_count = int(route.get("provider_verified_count", route.get("verified_count")) or 0)
        provider_km = float(route.get("provider_total_km", route.get("verified_total_km")) or 0)
        total_minutes = int(round(float(route.get("verified_total_minutes") or 0)))
        details = []
        if provider_km > 0:
            details.append(f"约 {provider_km:g} 公里")
        if total_minutes > 0:
            details.append(f"耗时合计约 {total_minutes} 分钟")
        detail_text = ("（" + "，".join(details) + "）") if details else ""
        boundary = ("起终点为城市/区域级估算，不含站点、线路与班次，不能写成站点交通已核验"
                    if route.get("region_level_only") else "不含实时班次与换乘，不能写成已核验站点交通")
        extra = (f"；另有 {int(route.get('advisory_count') or 0)} 段步行等未测量"
                 if int(route.get("advisory_count") or 0) else "")
        parts.append(f"路线 {provider_count} 段已由地图服务返回估算{detail_text}；{boundary}{extra}")
    elif route.get("status") == "synthetic_only":
        parts.append(f"路线数据为测试构造，合计约 {route.get('synthetic_total_km')} 公里，"
                     "未调用真实地图服务，不能写成已验证或已核验")
    elif route.get("status") == "unverified_source":
        parts.append("路线记录来源不明，未核实，不能写成已验证")
    elif route.get("status") == "advisory_only":
        parts.append("步行/铁路/航班等路段未提供路线测量，不要自行估算里程")
    elif route.get("status") in {"partial", "unavailable", "mixed_provenance"}:
        unverified = route.get("unverified") or []
        provider_count = int(route.get("provider_verified_count", route.get("verified_count")) or 0)
        provider_km = float(route.get("provider_total_km", route.get("verified_total_km")) or 0)
        extent = f"，约 {provider_km:g} 公里" if provider_km > 0 else ""
        parts.append(f"路线仅 {provider_count} 段取得地图服务估算{extent}；"
                     f"{len(unverified)} 段未核实，不能写成全程总里程")
        if route.get("synthetic_count"):
            parts.append(f"另有 {route.get('synthetic_count')} 段为测试构造，不能写成真实核验")
        if unverified:
            parts.append("未验证段：" + "；".join(
                f"第{row.get('day')}天「{row.get('title')}」{row.get('reason')}"
                for row in unverified[:5]))
    heritage = (facts or {}).get("heritage") or []
    if heritage:
        rows = []
        for row in heritage[:6]:
            rows.append(f"{row.get('heritage_id')} {row.get('name')}（{row.get('level')}"
                        f"，{row.get('batch')}，{row.get('category')}，{row.get('region')}）")
        parts.append("已绑定非遗项目事实：" + "；".join(rows)
                     + "；级别/批次/名称只按已绑定项目表述，不要把其他名称套用同一级别")
    coverage = (facts or {}).get("coverage") or {}
    if coverage.get("meal_uncovered"):
        parts.append("餐饮安排：工作稿未安排餐饮锚点；正文需给出各天用餐区域/候选或明确写自由用餐"
                     "（可先用只读工具查公开餐饮信息），不能只写丰俭由人把选择全部推给用户")
    budget = ((facts or {}).get("budget") or {}).get("value")
    if not budget or str(budget).strip() in {"暂不确定", "不确定", "未定", "待定", "还没想好", "未知"}:
        parts.append("预算未定：正文需给出费用口径与有依据的分项参考；能查到的公开票价/交通/餐饮"
                     "参考范围先查，查不到标待核实并说明估算方法；不要虚构总价，也不要把全部价格项推给用户")
    structure = (facts or {}).get("structure") or {}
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
    return " 服务端行程事实（只读，正文必须原样使用，不要自行加减或估算）：" + "；".join(parts) + "。"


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
            request_key=(execution_context or {}).get("report_request_key"),
            # D2：UI 只声明用途时，任务先激活、目标留给模型首次声明形成；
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

        一次性给出条数与查询词，让模型引用前先核对 record_id。
        只读、有界（最多 20 条 / 每词 60 字符，与 store 上限一致），
        查询失败不阻断报告任务。
        """
        research_store = getattr(getattr(self.service, "persistence", None),
                                 "research_store", None)
        if research_store is None:
            return ""
        try:
            # store 上限 20（research_store.py 校验 1..20）；超限会 ValueError
            # 被下面的 except 吞掉 → digest 恒空。
            rows = research_store.list_for_thread(
                thread_id=thread_id, actor_user_id=actor_user_id, limit=20)
        except Exception as error:  # noqa: BLE001 — 摘要失败不阻断任务
            _LOG.warning("research digest skipped: %s", type(error).__name__)
            return ""
        if not rows:
            return ""
        terms = []
        for row in rows:
            query = row.get("query")
            text = query.strip() if isinstance(query, str) else json.dumps(
                query, ensure_ascii=False) if query else ""
            if text:
                terms.append(text[:60])
        if not terms:
            return ""
        shown = "；".join(dict.fromkeys(terms).keys())[:600]
        return (f"本会话已查资料 {len(rows)} 条（{shown}）。引用前先用 "
                "read_thread_research(view=summary) 核对 record_id，"
                "不要凭印象重新查询同一内容。")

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
                "core_requirements；形成后目标冻结，不能删改用户要求。若工作稿在激活后已变化，"
                "不传空目标的静默替换——用当前 expected_revision_id/expected_draft_version 并传 "
                f"supersedes_operation_id={operation['operation_id']} 重新绑定并形成目标。"
                "begin_report_task 成功后直接使用返回的 operation_id 调用 save_travel_report，不要重复 begin 或改写已形成目标。"
                "不能以空目标直接发布。")
        else:
            pending_instruction = (
                "本次报告任务已激活但核心目标尚未形成：读取当前工作稿与真实用户消息/需求快照，"
                "先调用 begin_report_task 声明 purpose 与 core_requirements；形成后目标冻结。"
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
                summary = {"complete": "攻略已生成并保存，可作为最终攻略使用。",
                           "partial": "攻略已保存；其中部分安排还需要核实或确认。",
                           "needs_decision": "攻略已保存（待确认版）：还需要你确认"
                                             "几项核心安排，再生成最终版。"}[status]
            elif operation["status"] != "open":
                status = "failed"
                summary = "本次攻略未完成保存。" + _retained(operation)
            elif operation["goal_state"] == "formed":
                purpose = (operation.get("goal") or {}).get("purpose")
                summary = ("这次攻略还没保存：内容与核对要求已经就绪，继续完成保存即可。"
                           + _retained(operation))
                pending_instruction = (
                    f"本次报告任务尚未交付（操作 {operation['operation_id']}"
                    + (f"，用途已固定为 {purpose}" if purpose else "") +
                    "）：读取当前工作稿，若活动或需求已修改，先用 begin_report_task 传 "
                    "supersedes_operation_id 显式重新绑定并保持 purpose/核心目标一致；"
                    "随后以 begin_report_task 返回的最新 operation_id 调用 save_travel_report。"
                    "不能只在对话中宣称完成；无法落实时准确说明缺口。")
            else:
                summary = ("这次攻略还没保存：需要继续完成生成；"
                           + _retained(operation))
        if operation and operation.get("expected_latest_report_id"):
            # 明确更新请求：报告阶段只能改解说；改行程事实必须先回规划链路。
            pending_instruction += (
                " 本次是对已保存报告的明确更新。报告阶段只能更新解说、结构和表达，"
                "不能修改工作稿里的价格、时间、地点、交通、活动或顺序。"
                "如果用户要求改这些行程事实：不要保存新版，先用一句话说明需要回到规划对话"
                "修改工作稿，等 revision 更新后再重新生成；不得在正文里声称已经改好。"
                "只有纯内容改写（不动行程事实）才直接保存新版；未变化的行程事实由服务端渲染，"
                "不要重写逐日时间表。")
        if operation and operation["status"] == "open" and operation.get("goal_state") == "formed":
            pending_instruction += (
                " 生成攻略时先用 read_working_draft 核对活动与时间；再用 "
                "read_thread_research(view=index, limit=20) 取目录，"
                "next_offset 非空时按该值继续；再用 record_ids 取需要的 summary/fields，"
                "不要用重叠 offset。需要具体主题时用 targets/query_text/tool_name 精确查；报告阶段允许使用地图、"
                "互联网工具补查。先按 export-preview 的公开实用信息查证流程，完成影响核心到访和交通的公开查询；"
                "在 `## 实用信息` 写已查到的结论，来源、查询日期和时效说明用 Markdown 引用行附注。"
                "“出发前确认”保留实际联系/预订、实时变化或确实未读到可靠资料的事项，不能把可查的营业规则整项推给用户。"
                "也可使用 RAG、图谱等只读研究工具补充背景。先把能查到的地址、开放时间、"
                "酒店候选和路线写进正文；只有确实需要预约、实时价格或场次确认的信息才放进"
                "“出发前确认”，不要把已有资料也写成待核实。"
                "演出/剧场类活动必须区分场馆营业时间与演出场次：先用地图、官网、票务或"
                "互联网工具查当日排期；只有查到与行程日期一致的具体开演/场次时间，才算已确认；"
                "只提到“有排期/有演出”或只有场馆营业时间都不算，工作稿时间只能写成建议，"
                "并说明以官方排期为准，不得把营业时间当成演出时间，也不得写成已确认场次。"
                "工作稿中仍标为待核实/待定的地点、场馆和路线按现有信息如实表述并标注缺口，"
                "不要为了逐项补齐这些待核实项反复查询或重复 read_thread_research；"
                "核心公开信息（已定活动的开放时间、路线是否可测）确实缺失时做一次必要核对即可。"
                "各日解说简洁完整，控制在单步输出上限内，随后立即通过 "
                "save_travel_report(operation_id, title, content) 保存完整内容。"
                "单步输出上限 16384 tokens（含思考过程）：不要为了追求篇幅写到超限，"
                "优先保证结构完整、可一次保存；重复套话和逐日流水账一律省略。"
                "只写用户明确给出的数量；不要推断车辆数、座位数、门票张数等未明确条件。"
                "content 用 Markdown，包含 `## 总览`、`### 第 1 天` 到 `### 第 N 天`、"
                "`## 住宿`、`## 预算`、`## 出发前清单`、`## 出发前确认`；逐日部分只写解说、看点、"
                "建议和取舍，具体时间/地点/交通由服务端渲染，不要另写时间表。"
                "只有资料没有明确覆盖且只读工具也查不到的价格、预约、场次才写“待核实”；已有资料写事实，不要编造。"
                "服务端发现冻结行程冲突时只做标记，正文要如实说明并请用户决定，"
                "不能自行改时间或把调整后的时间写成既定安排。")
            conflicts = (self.service.current_report_conflicts(operation)
                         if hasattr(self.service, "current_report_conflicts") else [])
            if conflicts:
                core = [row for row in conflicts if not row.get("optional")]
                optional = [row for row in conflicts if row.get("optional")]
                pending_instruction += (
                    " 服务端已检测到以下冻结行程冲突，必须在对应日解说里逐条写明："
                    "原安排时间、资料开放时段、调整后会与什么重叠。"
                    "核心项目的冲突需要用户决定；可选项目只需提示可跳过或按开放时段自行调整，"
                    "不要把它写成阻断主行程。不能忽略，也不能把调整后的时间写成已定安排："
                    + "；".join(f"第 {row['day']} 天「{row['activity_title']}」"
                                f"{'（可选）' if row.get('optional') else '（核心）'}：{row['message']}"
                                for row in (core + optional)[:5]))
            facts = (self.service.current_trip_facts(operation)
                     if hasattr(self.service, "current_trip_facts") else None)
            pending_instruction += _trip_facts_text(facts)
        digest = self._research_digest(thread_id, actor_user_id)
        if digest:
            pending_instruction += " " + digest
        return TaskContract(key="report",
            # 融合版实测：单次生成约 5–12 步；保留余量覆盖补查与一次结构修正。
            token_budget=600000, model_steps=35, tool_rounds=30,
            allowed_tools=REPORT_STAGE_TOOLS,
            wall_seconds=900,
            reserve_tokens=64000, reserve_steps=3, reserve_seconds=90, output_tokens=16384,
            pending_instruction=pending_instruction,
            status=status, summary=summary, operation_id=operation["operation_id"] if operation else None,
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
