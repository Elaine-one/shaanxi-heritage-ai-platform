# -*- coding: utf-8 -*-
"""工作稿编辑回执的领域语义：目标标识、失败分类与未消解失败的覆盖消解。

本模块以纯函数承担编辑回执的状态推演：目标如何从调用参数提取、整日
replace 是否覆盖失败、多日部分覆盖如何拆分、无效 ``update_activity``
目标如何降级为工具级失败、需求版本推进如何把既有失败标记 stale——
全部在此一处；内核只构建
:class:`EditRoundFact` 并保存 reduce 结果。

依赖方向：只依赖 ``Agent.core``，不感知 runtime/工具注册。
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Mapping, Sequence

from Agent.core.contracts.tool_receipts import EditRoundFact
from Agent.core.contracts.tool_names import APPLY_TIMELINE, PREVIEW_TIMELINE

#: 整日替换工具（覆盖消解规则中"最宽编辑"的领域锚点）。
#: 与 runtime.tooling.tool_names.EDIT_TOOL_BY_OPERATION 的 replace_days
#: 绑定同一名称。
REPLACE_DAYS_TOOL = "replace_itinerary_days"


class EditErrorCode(str, Enum):
    """编辑工具失败的领域错误码（中文文案只留给模型展示）。"""

    #: update_activity 指向不存在/缺 day_index 的目标：无效目标而非可等待
    #: 覆盖的业务修改——按工具级失败跟踪，同工具后续成功即视为已修正。
    ACTIVITY_TARGET_NOT_FOUND = "activity_target_not_found"
    #: 目标活动不唯一（多候选需模型确认）。
    ACTIVITY_TARGET_AMBIGUOUS = "activity_target_ambiguous"
    #: activity_id 被截断（唯一前缀命中完整 UUID）。
    ACTIVITY_ID_INCOMPLETE = "activity_id_incomplete"
    #: 本 Run 尚未读取/保存过工作稿，缺版本对齐依据。
    EDIT_VERSION_REQUIRED = "edit_version_required"
    #: 需求版本（requirements_version）已变化（CAS 失败）。
    REQUIREMENTS_VERSION_CONFLICT = "requirements_version_conflict"
    #: 工作版本（working_revision_id）不匹配（CAS 失败）。
    REVISION_CONFLICT = "revision_conflict"
    #: 其余编辑拒绝（字段校验、路线冲突、来源校验等）。
    EDIT_REJECTED = "edit_rejected"


def call_targets(tool_name: str, arguments: Mapping[str, Any]) -> tuple[str, ...]:
    """编辑调用的稳定目标标识（排序元组）。

    与既有内核 ``_edit_call_targets`` 逐条同口径：
    - ``replace_itinerary_days``：days[].day_index；
    - ``add_activities``：顶层 day_index + activities[].day_index；
    - ``update_activity``/``remove_activities``/``reorder_activities``/
      ``move_activity``：day_index（定位/归属目标，供整日 replace 证明
      覆盖）+ activity_id/activity_ids；``move_activity`` 另含
      target_day_index；
    - 提取不到任何目标时回落 ``tool:<name>``（工具级跟踪）。
    """
    args = dict(arguments or {})
    name = tool_name
    targets: set[str] = set()

    def add_day(value) -> None:
        if isinstance(value, int) and not isinstance(value, bool):
            targets.add(f"day:{value}")

    if name == APPLY_TIMELINE:
        add_day(args.get("day_index"))
    elif name in {REPLACE_DAYS_TOOL, "add_activities"}:
        if name == "add_activities":
            add_day(args.get("day_index"))
        entries = args.get("days" if name == REPLACE_DAYS_TOOL else "activities")
        if isinstance(entries, (list, tuple)):
            for item in entries:
                if isinstance(item, Mapping):
                    add_day(item.get("day_index"))
    elif name in {"update_activity", "remove_activities", "reorder_activities",
                  "move_activity"}:
        # day_index 是工具定位/归属目标；保留它，后续整日 replace 才能
        # 证明覆盖了当日失败的 activity 修改（复合请求按目标消解）。
        add_day(args.get("day_index"))
        activity_ids = []
        if isinstance(args.get("activity_id"), str) and args.get("activity_id"):
            activity_ids.append(args["activity_id"])
        if isinstance(args.get("activity_ids"), (list, tuple)):
            activity_ids.extend(str(item) for item in args["activity_ids"] if item)
        if activity_ids:
            targets.update(f"activity:{item}" for item in activity_ids)
        if name == "move_activity":
            add_day(args.get("target_day_index"))
    if not targets:
        targets.add(f"tool:{name}")
    return tuple(sorted(targets))


def classify_failure(details: Mapping[str, Any] | None) -> EditErrorCode:
    """只采用工具的结构化原因。未知原因保留原始编辑目标。"""
    kind = (details or {}).get("kind")
    if kind == "activity_ambiguous":
        return EditErrorCode.ACTIVITY_TARGET_AMBIGUOUS
    try:
        return EditErrorCode(kind)
    except ValueError:
        return EditErrorCode.EDIT_REJECTED


def failure_targets(code: EditErrorCode | str, tool_name: str,
                    targets: Sequence[str], details: Mapping[str, Any] | None = None
                    ) -> tuple[str, ...]:
    """整体回滚后继续跟踪已定位目标及唯一候选，以完整 ID 核对后续重试。"""
    details = details or {}
    candidate = details.get("candidate")
    unique_id = (candidate.get("activity_id") if isinstance(candidate, Mapping)
                 and code == EditErrorCode.ACTIVITY_ID_INCOMPLETE else None)
    if tool_name == "remove_activities":
        resolved = details.get("resolved_activity_ids")
        if isinstance(resolved, (list, tuple)):
            ids = set(resolved)
            if unique_id:
                ids.add(unique_id)
                ids.update((details.get("candidate_activity_ids") or {}).values())
            return tuple(sorted(f"activity:{aid}" for aid in ids)) or (f"tool:{tool_name}",)
        if sum(target.startswith("activity:") for target in targets) > 1:
            return tuple(targets)
    if unique_id:
        # 更新和删除只需要活动 ID。移动还要核对目标日期。
        days = tuple(target for target in targets if target.startswith("day:"))
        return (f"activity:{unique_id}",) + (days if tool_name == "move_activity" else ())
    if code == EditErrorCode.ACTIVITY_TARGET_NOT_FOUND:
        # 指向不存在的 activity_id 是无效目标而非可等待覆盖的业务修改：
        # 按工具级失败跟踪，同工具后续成功即视为已修正。
        return (f"tool:{tool_name}",)
    return tuple(targets)


def build_round_fact(*, call_id: str, tool: str, ok: bool, arguments: Mapping[str, Any],
                     content, error_text: str = "", details: Mapping[str, Any] | None = None,
                     structured_receipt=None) -> EditRoundFact:
    """单调用结算事实构建：结构化回执优先，缺失时按领域口径兜底推导。

    ``structured_receipt`` 是工具随结果携带的 ``edit_receipt``（成功在
    content、失败在 details）；兜底路径目标取自调用参数、失败分类取自
    领域 :func:`classify_failure`——两条路径对同一调用产出同一目标口径。
    """
    content_map = content if isinstance(content, Mapping) else {}
    receipt = structured_receipt if isinstance(structured_receipt, Mapping) else None
    if receipt:
        targets = tuple(str(item) for item in (receipt.get("targets") or ()))
        failure = tuple(str(item) for item in (receipt.get("failure_targets") or ()))
        covers = tuple(str(item) for item in (receipt.get("covers_targets") or ()))
        code = receipt.get("error_code")
        if not failure and not ok:
            failure = failure_targets(code or EditErrorCode.EDIT_REJECTED, tool, targets, details)
    else:
        targets = call_targets(tool, arguments)
        code = None if ok else classify_failure(details).value
        failure = failure_targets(code, tool, targets, details) if code else ()
        covers = ()
    revision = content_map.get("working_revision_id")
    return EditRoundFact(
        call_id=str(call_id), tool=str(tool), ok=bool(ok),
        targets=targets, failure_targets=failure, covers_targets=covers,
        error_code=(str(code) if code is not None else None),
        revision_id=(str(revision) if isinstance(revision, str) and revision else None),
        error_text=str(error_text or "")[:300],
        content=dict(content_map),
    )


def reduce_requirements_review(receipts: dict[str, Any], sync: Mapping[str, Any],
                               version: int | None) -> None:
    """对本轮账本副本应用增量核对回执。字段表示待核对范围，不是最终值差异。"""
    status = sync.get("status")
    if status in {"reconciled", "not_applicable"}:
        receipts.pop("requirements_review", None)
        return
    if status != "needs_itinerary_review":
        # 本次没有变化或未检查，都不能证明上次的变更已经核对。
        return
    previous = receipts.get("requirements_review")
    previous = previous if isinstance(previous, Mapping) else {}

    def fields(key):
        return list(dict.fromkeys(field for source in (previous, sync)
                                  for field in source.get(key) or ()
                                  if isinstance(field, str) and field))

    # 后续软条件的确认建议不能覆盖结构变更要求；存储异常等仍提示本次原因。
    advice = (previous if previous.get("review_kind") == "structural"
              and sync.get("review_kind") == "soft" else sync)
    review = {
        "review_fields": fields("review_fields"),
        "changed_fields": fields("changed_fields"),
        "next_step": str(advice.get("next_step") or "")[:500],
        "requirements_version": version,
    }
    kind = ("structural" if previous.get("review_kind") == "structural"
            else sync.get("review_kind"))
    if kind:
        review["review_kind"] = kind
    if sync.get("reason"):
        review["reason"] = sync["reason"]
    receipts["requirements_review"] = review


def _gap_keys(delivery):
    """按活动身份区分已有和新增缺口。触及展示上限时不能证明集合完整。"""
    gaps = delivery.get("arrangement_gaps") if isinstance(delivery, Mapping) else None
    if not isinstance(gaps, list) or len(gaps) >= 20:
        return None
    keys = set()
    for gap in gaps:
        if (not isinstance(gap, Mapping) or type(gap.get("day")) is not int
                or not isinstance(gap.get("activity_id"), str) or not gap["activity_id"]
                or not isinstance(gap.get("missing"), list) or not gap["missing"]):
            return None
        for field in gap["missing"]:
            if not isinstance(field, str):
                return None
            keys.add((gap["day"], gap["activity_id"], field))
    return keys


def _inherited_gaps(receipts: Mapping[str, Any]) -> bool:
    initial = receipts.get("initial_gaps")
    write = receipts.get("write")
    delivery = receipts.get("delivery")
    if not all(isinstance(x, Mapping) for x in (initial, write, delivery)):
        return False
    version = initial.get("requirements_version")
    if (not version or version != write.get("requirements_version")
            or version != delivery.get("requirements_version")
            or delivery.get("revision_id") != write.get("revision_id")):
        return False
    current = _gap_keys(delivery)
    return bool(current) and current <= {tuple(row) for row in initial["keys"]}


def reduce_round(receipts: Mapping[str, Any] | None, facts: Sequence[EditRoundFact],
                 *, edit_tools: frozenset[str], planning_tools: frozenset[str],
                 read_tool: str) -> dict[str, Any]:
    """一轮工具事实 → ``working_receipts`` 增量（纯函数）。

    与既有内核结算逐条同语义：
    - 只有规划草稿工具（编辑/读稿/start_planning/update_draft）产生回执；
    - 编辑/读稿成功回执里的 ``delivery`` 是服务端派生事实，供后续注记
      与收尾核对复用；
    - ``start_planning``/``update_draft`` 成功推进需求版本：仅编辑基线对齐
      新版本，旧需求版本下的未消解失败标记 stale（版本未推进不标）；
    - 编辑失败进入目标级未消解跟踪；编辑成功按覆盖语义消解旧失败
      （整日替换最宽、可整日覆盖；局部失败只由同工具同目标消解）；
      成功编辑同时消解 ``requirements_review``（已按最新版本落稿）；
    - 读稿成功记录读取快照与 basis（首次规划工作稿为空时
      ``revision_id`` 为 None 也是有效快照）。

    兼容读入：``receipts`` 即 checkpoint 持久化的 ``working_receipts``
    旧形（write/read/basis/unresolved_edit_failures…）——账本原样传入，
    本函数只读旧键、输出同一 schema，存量现场无需迁移。
    """
    receipts = dict(receipts or {})
    participant_tools = edit_tools | planning_tools | {read_tool, PREVIEW_TIMELINE}
    for fact in facts:
        if fact.tool not in participant_tools:
            continue
        content = fact.content
        if fact.tool == PREVIEW_TIMELINE:
            # 试算只产生候选，不推进版本。按确认回执的顺序保留最近八个不同方案。
            key = content.get("proposal_id")
            if (fact.ok and content.get("feasible") and isinstance(key, str)
                    and isinstance(content.get("proposal"), Mapping)):
                proposals = dict(receipts.get("timing_proposals") or {})
                proposals.pop(key, None)
                proposals[key] = dict(content["proposal"])
                receipts["timing_proposals"] = dict(list(proposals.items())[-8:])
            continue
        revision = fact.revision_id
        if fact.ok and isinstance(content.get("delivery"), Mapping):
            # 编辑/读稿回执里的交付状态是服务端派生事实：供后续执行
            # 事实注记与收尾前核对复用，不依赖模型记忆。
            receipts["delivery"] = dict(content["delivery"])
        if fact.tool in planning_tools:
            # 规划工具成功回执也是模型已掌握的快照：草稿版本来自回执，
            # 当前工作版本沿用此前已知值（首次为空）。后续编辑省略版本
            # 参数时据此对齐；若外部再次改变需求版本仍会 CAS 失败。
            if fact.ok and "version" in content:
                new_version = content.get("version")
                if content.get("applied_offsets"):
                    receipts["applied_offsets"] = {
                        **receipts.get("applied_offsets", {}), **content["applied_offsets"]}
                basis = receipts.get("basis")
                known_revision = (basis.get("revision_id")
                                  if isinstance(basis, Mapping) else None)
                if known_revision is None:
                    for key in ("write", "read"):
                        record = receipts.get(key)
                        if isinstance(record, Mapping):
                            known_revision = record.get("revision_id")
                            break
                # basis 是下一次 CAS 的依据；已经发生的读写仍属于当时的需求版本。
                if not isinstance(receipts.get("read"), Mapping):
                    receipts["read"] = {"revision_id": known_revision,
                                        "requirements_version": new_version}
                receipts["basis"] = {"revision_id": known_revision,
                                     "requirements_version": new_version}
                # 需求条件已在成功回执中更新：此前针对旧需求版本的失败
                # 修改不再作为当前阻断项（保留记录，标记 stale；新失败照常
                # 跟踪。版本未推进（如幂等 start_planning/同版回执）不标 stale）。
                failures = receipts.get("unresolved_edit_failures")
                if failures and new_version is not None:
                    updated_failures = []
                    for item in failures:
                        if (isinstance(item, Mapping) and not item.get("stale")
                                and (item.get("requirements_version") is None
                                     or item.get("requirements_version") != new_version)):
                            updated_failures.append({**item, "stale": True,
                                "stale_reason": "requirements_version_changed"})
                        else:
                            updated_failures.append(item)
                    receipts["unresolved_edit_failures"] = updated_failures
                sync = content.get("working_plan_sync")
                if isinstance(sync, Mapping):
                    reduce_requirements_review(receipts, sync, new_version)
            continue
        if fact.tool in edit_tools:
            receipts = _reduce_edit_fact(receipts, fact, revision)
            continue
        # 读稿分支：只有成功且声明需求版本的回执进入读取快照。
        if not fact.ok or not isinstance(content, Mapping):
            continue
        if "requirements_version" not in content:
            continue
        # 首次规划时工作稿为空：working_revision_id 为 None 也是有效
        # 的读取快照（证明模型已读取当前需求版本），必须记录。
        if revision is not None and (not isinstance(revision, str) or not revision):
            continue
        if revision and "read" not in receipts and "write" not in receipts:
            delivery = content.get("delivery")
            keys = _gap_keys(delivery)
            if (keys and delivery.get("revision_id") == revision
                    and delivery.get("requirements_version") == content.get("requirements_version")):
                receipts["initial_gaps"] = {
                    "requirements_version": content["requirements_version"],
                    "keys": [list(k) for k in sorted(keys)],
                }
        receipts["read"] = {
            "revision_id": revision,
            "requirements_version": content.get("requirements_version"),
        }
        receipts["basis"] = dict(receipts["read"])
    if _inherited_gaps(receipts):
        receipts["gaps_unchanged"] = True
    else:
        receipts.pop("gaps_unchanged", None)
    return receipts


def _reduce_edit_fact(receipts: dict[str, Any], fact: EditRoundFact,
                      revision) -> dict[str, Any]:
    """单个编辑工具事实的簿记：计数、写入快照与目标级失败消解。"""
    content = fact.content
    receipts["edit_attempts"] = int(receipts.get("edit_attempts") or 0) + 1
    if not fact.ok or not isinstance(revision, str) or not revision:
        receipts["edit_failures"] = int(receipts.get("edit_failures") or 0) + 1
        receipts["write_status"] = "failed"
        error_text = fact.error_text[:300]
        receipts["last_edit_failure"] = error_text
        failures = list(receipts.get("unresolved_edit_failures") or ())
        failure_version = None
        basis = receipts.get("basis")
        if isinstance(basis, Mapping):
            failure_version = basis.get("requirements_version")
        if failure_version is None:
            for key in ("read", "write"):
                record = receipts.get(key)
                if (isinstance(record, Mapping)
                        and record.get("requirements_version") is not None):
                    failure_version = record.get("requirements_version")
                    break
        targets = sorted(fact.failure_targets or fact.targets)
        entry = {"tool": fact.tool, "targets": targets, "error": error_text}
        if failure_version is not None:
            entry["requirements_version"] = failure_version
        # 同日联动修改整体回滚，按活动跟踪，避免仅修复或移动其中一项
        # 就清掉其他失败。每次提交仍只计一次 edit_failures。
        activities = [t for t in targets if t.startswith("activity:")]
        if fact.tool == "update_activity" and len(activities) > 1:
            days = [t for t in targets if t.startswith("day:")]
            pending = [{**entry, "targets": [activity, *days]} for activity in activities]
        else:
            pending = [entry]
        # 重试次数已由 edit_failures 记录，不重复堆积同一版本、目标与错误。
        failures = [old for old in failures if old not in pending] + pending
        receipts["unresolved_edit_failures"] = failures
        return receipts
    receipts["edit_successes"] = int(receipts.get("edit_successes") or 0) + 1
    change = content.get("change_summary")
    since = (change.get("since_run_start")
             if isinstance(change, Mapping) else None)
    receipts["write"] = {
        "revision_id": revision,
        "requirements_version": content.get("requirements_version"),
        "baseline_revision_id": (since.get("baseline_revision_id")
                                 if isinstance(since, Mapping) else None),
        "saved_statement": (change.get("saved_statement")
                            if isinstance(change, Mapping)
                            and isinstance(change.get("saved_statement"), str)
                            else None),
    }
    receipts["write_status"] = "ok"
    receipts["basis"] = {
        "revision_id": revision,
        "requirements_version": content.get("requirements_version"),
    }
    # 已按最新需求版本保存过行程：结构性变更的待核对提醒由
    # 真实编辑成功回执消解（不依赖模型自述）。
    receipts.pop("requirements_review", None)
    _resolve_failures_by_success(receipts, fact)
    return receipts


def _resolve_failures_by_success(receipts: dict[str, Any], fact: EditRoundFact) -> None:
    """目标级失败消解（覆盖语义），与既有内核逐条同规则：

    - 失败调用没有稳定目标（``tool:<name>``）时，只有同一工具再次成功
      才算解决；
    - 整日替换是最宽的编辑，其失败只能由另一次成功的整日替换覆盖同一批
      日期来消解（局部单条更新不能证明整日已重排）；多日整批替换失败后
      逐日修复时，已覆盖日期从失败目标移除、剩余继续跟踪；
    - 成功的整日替换覆盖该日所有活动，可消解该日内的局部失败；
    - 其它局部失败只由同一工具对相同目标的成功调用消解。
    """
    success_targets = set(fact.targets)
    success_days = {target for target in (fact.covers_targets or fact.targets)
                    if target.startswith("day:")}
    remaining = []
    for failure in receipts.get("unresolved_edit_failures") or ():
        if isinstance(failure, Mapping) and failure.get("stale"):
            continue
        failed_targets = (set(failure.get("targets") or ())
                          if isinstance(failure, Mapping) else set())
        failed_tool = (str(failure.get("tool") or "")
                       if isinstance(failure, Mapping) else "")
        if fact.tool == "move_activity" and failed_tool == "update_activity":
            # 移动不等于修正。活动仍在稿中，整日替换的覆盖范围随它一起迁移。
            change = fact.content.get("change_summary")
            if isinstance(change, Mapping):
                activity_id = change.get("activity_id")
                destination = change.get("target_day_index")
                if (activity_id and f"activity:{activity_id}" in failed_targets
                        and type(destination) is int and destination > 0):
                    targets = call_targets(failed_tool, {
                        "activity_id": activity_id, "day_index": destination})
                    remaining.append({**failure, "targets": list(targets)})
                    continue
        failed_days = {target for target in failed_targets
                       if target.startswith("day:")}
        if failed_targets and all(
                target.startswith("tool:") for target in failed_targets):
            resolved = fact.tool == failed_tool
        elif (fact.tool == failed_tool == "remove_activities" and failed_targets
              and all(target.startswith("activity:") for target in failed_targets)):
            leftover = failed_targets - success_targets
            if leftover:
                remaining.append({**failure, "targets": sorted(leftover)})
            continue
        elif failed_tool == REPLACE_DAYS_TOOL:
            if fact.tool == REPLACE_DAYS_TOOL and failed_days:
                leftover = failed_days - success_days
                if not leftover:
                    resolved = True
                elif leftover != failed_days:
                    # 多日整批替换失败后逐日修复：本次成功覆盖的
                    # 日期从失败目标移除，剩余日期继续跟踪。
                    remaining.append({**failure, "targets": sorted(leftover)})
                    continue
                else:
                    resolved = False
            else:
                resolved = False
        elif (fact.tool == REPLACE_DAYS_TOOL
              and failed_days and failed_days <= success_days):
            resolved = True
        else:
            resolved = (fact.tool == failed_tool
                        and bool(failed_targets)
                        and failed_targets <= success_targets)
        if resolved:
            continue
        remaining.append(failure)
    if remaining:
        receipts["unresolved_edit_failures"] = remaining
    else:
        receipts.pop("unresolved_edit_failures", None)
