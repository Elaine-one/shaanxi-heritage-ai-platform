# -*- coding: utf-8 -*-
"""B07-C14 HTML 报告与"我的规划"API/契约层反例（批次文档 §4 R5-R11/R13-R16/R19）。

- R5 内存 finalize 补偿：渲染失败 / 草稿 CAS miss → plan/revision/草稿
  还原 + artifact 零残留（P1-2 回归锁，无半成功状态）；
- R6 占位 artifact 升级（D-9 三分支：REQUESTED 占位 → finalize → READY
  + 正文，禁止 committed + 无正文终态）；
- R7 双 finalize 并发恰一胜（栅栏）+ artifact 唯一；
- R8 finalize 与 artifacts 请求并发同键终态收敛（ready + 正文可读）；
- R9 串行二次 finalize 409 且 artifact 不重建；
- R10/R11 GET /artifacts/{id}/content 错误语义与直出响应头四件套；
- R13/R14/R19 GET /plans 投影 / keyset 分页 / 畸形行韧性降级；
- R15/R16 候选响应 artifact 三态与契约快照（键集 = 既有 + artifact）。

MySQL 侧 R4/R6/R8/R17/R18 在 tests/integration/test_candidate_transitions.py；
网关三头在 backend heritage_api.tests（R12）；渲染器单测 R1-R3 在
tests/contract/test_report_renderer.py。
"""

import uuid

import pytest

from Agent.core.contracts import (
    ErrorCode,
    RevisionStatus,
    ThreadStatus,
    new_plan_id,
    new_revision_id,
    new_thread_id,
    utc_now,
)
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.itinerary.travel_planning import (
    CandidateItinerary,
    InformationStatus,
    ItineraryDay,
    ItineraryLeg,
    ItineraryPendingItem,
    ItineraryStop,
    LocationPrecision,
    LocationRef,
    LocationSource,
    candidate_to_payload,
    items_from_stops_and_blocks,
)
from Agent.runtime import HarnessRuntimeError
from Agent.infrastructure.rendering.html_report_renderer import (
    report_script_csp_source,
)
from Agent.threads import ThreadMetadata
from Agent.orchestration.travel_candidate_actions import InMemoryCandidateTransitions

from test_planning_api import (
    SessionIdentityProviderStub,
    _candidate_action,
    _FixedPlanner,
    _generate_candidate_in,
    _generation_env,
    _run_barrier,
)


# ── 替身与造数辅助 ────────────────────────────────────────────────────────

class _FailingRenderer:
    """渲染失败替身：finalize 渲染步骤注入确定性异常（补偿路径验证）。"""

    def render(self, revision):
        raise RuntimeError("渲染失败（测试注入）")


class _CasMissPlanningStore:
    """草稿 CAS miss 替身：``transition_status`` 恒返回 None（无进展）。"""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def transition_status(self, *args, **kwargs):
        return None


def _plan_payload(*, pending=False):
    """直造 committed revision 的行程 payload（经 candidate_to_payload，
    与生成链路同一序列化路径）。"""
    origin = LocationRef(
        raw_text="西安市", name="西安市", longitude="108.94",
        latitude="34.34", precision=LocationPrecision.EXACT,
        source=LocationSource.PROVIDER,
    )
    stop_location = LocationRef(
        raw_text="安塞腰鼓", name="安塞腰鼓", longitude="109.32",
        latitude="36.86", precision=LocationPrecision.EXACT,
        source=LocationSource.HERITAGE_DB,
    )
    itinerary = CandidateItinerary(
        itinerary_id="itin-fixed", draft_id="d-fixed", origin=origin,
        days=(ItineraryDay(day_index=1, items=items_from_stops_and_blocks((ItineraryStop(
            heritage_id="heritage-1", location=stop_location,
            preference_priority="manual",
        ),), (), id_seed="reports-api-day")),),
        legs=(ItineraryLeg(
            from_location=origin, to_location=stop_location,
            transport_mode="self_driving", distance_km=45.2,
            duration_minutes=60,
            information_status=InformationStatus.ESTIMATED,
            source="fake_route",
        ),),
        weather=(),
        pending_items=(
            ItineraryPendingItem(
                kind="weather_unavailable", reason="以出行当日实际预报为准",
            ),
        ) if pending else (),
        assumptions=("出行方式按草稿受控字段取值",),
    )
    return candidate_to_payload(itinerary)


def _commit_direct(plan_repo, *, actor="u1", payload=None, committed_at=None,
                   thread_repo=None):
    """直造一行 committed 数据（绕过生成链路；GET /plans 投影专用）。

    路径：create_plan → add_revision(CANDIDATE) → PREVIEW → APPROVED →
    commit（plan 仓储既有状态机路径，与 transition 语义一致）。
    ``committed_at`` 提供时白盒改写（R14 并列键构造）。
    Thread 元数据同步创建——列表投影对已删除/不存在 Thread 过滤，
    不建元数据的行会被静默滤除。
    """
    thread_id = new_thread_id()
    if thread_repo is not None:
        thread_repo.create(ThreadMetadata(thread_id=thread_id, user_id=actor))
    plan_id = new_plan_id()
    plan_repo.create_plan(plan_id, thread_id, actor)
    revision = plan_repo.add_revision(PlanRevision(
        revision_id=new_revision_id(), plan_id=plan_id, thread_id=thread_id,
        payload=payload if payload is not None else _plan_payload(),
        created_by_user_id=actor,
    ), actor)
    plan_repo.transition_status(plan_id, revision.revision_id,
                                RevisionStatus.PREVIEW, actor)
    plan_repo.transition_status(plan_id, revision.revision_id,
                                RevisionStatus.APPROVED, actor)
    plan_repo.commit(plan_id, revision.revision_id, None, actor)
    committed = plan_repo.get_revision(revision.revision_id, actor)
    assert committed.status is RevisionStatus.COMMITTED
    if committed_at is not None:
        plan_repo._revisions[revision.revision_id] = committed.model_copy(
            update={"committed_at": committed_at})
    return plan_id, revision.revision_id, thread_id


def _accepted_candidate(env):
    """生成候选并接受（返回 draft_id / thread_id / candidate revision id）。

    R1：accept 端点退役——经候选事务协调器直接推进（与原 HTTP 端点
    同一领域语义：revision →APPROVED + 草稿 →APPROVED，单事务原子）。
    """
    draft_id, thread_id = _generate_candidate_in(env)
    from Agent.api_v1.planning_routes import _candidate_transitions
    revision = _candidate_transitions(
        env.client.app.state.deps,
    ).accept_candidate(draft_id=draft_id, actor_user_id="u1")
    plan = env.plan_repo.list_plans_by_thread(thread_id, "u1")[0]
    return draft_id, thread_id, plan.candidate_revision_id


def _coordinator(env):
    from Agent.api_v1.planning_routes import _candidate_transitions
    return _candidate_transitions(env.client.app.state.deps)


def _artifact_svc(env):
    return env.client.app.state.deps.artifact_service


def _get_plans(env, user_id="u1", *, params=None):
    return env.client.get(
        "/api/v1/plans", params=params or {},
        headers=SessionIdentityProviderStub.headers(user_id),
    )


# ── R5：finalize 补偿（渲染失败 / CAS miss）──────────────────────────────

class TestFinalizeCompensation:
    """渲染步骤失败统一 503 + 全量还原（零半成功，P1-2 回归锁）。"""

    def _assert_fully_rolled_back(self, env, draft_id, thread_id,
                                  candidate_revision_id):
        plan = env.plan_repo.get_plan(
            env.plan_repo.list_plans_by_thread(thread_id, "u1")[0].plan_id,
            "u1")
        assert plan.committed_revision_id is None
        assert plan.candidate_revision_id == candidate_revision_id
        revision = env.plan_repo.get_revision(candidate_revision_id, "u1")
        assert revision.status is RevisionStatus.APPROVED
        assert revision.committed_at is None
        assert _artifact_svc(env).find_for_revision(
            candidate_revision_id, "html", "u1") is None
        assert env.draft(draft_id).json()["status"] == "approved"

    def test_r5a_render_failure_rolls_back_everything(self):
        with _generation_env() as env:
            draft_id, thread_id, rid = _accepted_candidate(env)
            coordinator = InMemoryCandidateTransitions(
                env.plan_repo, env.planning_repo,
                artifact_service=_artifact_svc(env),
                report_renderer=_FailingRenderer(),
            )
            with pytest.raises(HarnessRuntimeError) as exc_info:
                coordinator.finalize_candidate(
                    draft_id=draft_id, actor_user_id="u1")
            assert exc_info.value.code is ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE
            self._assert_fully_rolled_back(env, draft_id, thread_id, rid)

    def test_r5b_draft_cas_miss_rolls_back_everything(self):
        with _generation_env() as env:
            draft_id, thread_id, rid = _accepted_candidate(env)
            coordinator = InMemoryCandidateTransitions(
                env.plan_repo,
                _CasMissPlanningStore(env.planning_repo),
                artifact_service=_artifact_svc(env),
            )
            with pytest.raises(HarnessRuntimeError) as exc_info:
                coordinator.finalize_candidate(
                    draft_id=draft_id, actor_user_id="u1")
            assert exc_info.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
            self._assert_fully_rolled_back(env, draft_id, thread_id, rid)


# ── R6/R7/R8/R9：占位升级 / 并发 / 二次 finalize ─────────────────────────

class TestFinalizeArtifactTransitions:
    def test_r6_placeholder_artifact_upgrades_to_ready(self):
        with _generation_env() as env:
            draft_id, _, rid = _accepted_candidate(env)
            svc = _artifact_svc(env)
            stored = env.plan_repo.get_revision(rid, "u1")
            placeholder = svc.request(stored, "html", "u1")
            assert placeholder.status.value == "requested"
            # finalize 走 deps 共享 artifact 仓储（同一实例，占位升级）；
            # R1：端点退役 → 协调器直调（同一领域语义）。
            _coordinator(env).finalize_candidate(
                draft_id=draft_id, actor_user_id="u1")
            final = svc.find_for_revision(rid, "html", "u1")
            assert final.artifact_id == placeholder.artifact_id
            assert final.status.value == "ready"
            fmt, content = svc.get_content(placeholder.artifact_id, "u1")
            assert fmt == "html" and content

    def test_r7_double_finalize_barrier_exactly_one_wins(self):
        with _generation_env() as env:
            draft_id, _, rid = _accepted_candidate(env)
            coordinator = InMemoryCandidateTransitions(
                env.plan_repo, env.planning_repo,
                artifact_service=_artifact_svc(env),
            )
            outcomes = _run_barrier([
                lambda: coordinator.finalize_candidate(
                    draft_id=draft_id, actor_user_id="u1"),
                lambda: coordinator.finalize_candidate(
                    draft_id=draft_id, actor_user_id="u1"),
            ])
            assert outcomes.count("ok") == 1
            assert outcomes.count(ErrorCode.PLANNING_DRAFT_CONFLICT) == 1
            # 终态收敛：恰一 ready artifact、正文可读、草稿 confirmed
            svc = _artifact_svc(env)
            assert len(svc._artifacts) == 1
            final = svc.find_for_revision(rid, "html", "u1")
            assert final is not None and final.status.value == "ready"
            _, content = svc.get_content(final.artifact_id, "u1")
            assert content
            assert env.draft(draft_id).json()["status"] == "confirmed"

    def test_r8_finalize_and_artifact_request_converge(self):
        with _generation_env() as env:
            draft_id, _, rid = _accepted_candidate(env)
            svc = _artifact_svc(env)
            stored = env.plan_repo.get_revision(rid, "u1")
            coordinator = InMemoryCandidateTransitions(
                env.plan_repo, env.planning_repo, artifact_service=svc,
            )
            outcomes = _run_barrier([
                lambda: svc.request(stored, "html", "u1"),
                lambda: coordinator.finalize_candidate(
                    draft_id=draft_id, actor_user_id="u1"),
            ])
            assert outcomes == ["ok", "ok"]
            final = svc.find_for_revision(rid, "html", "u1")
            assert final.status.value == "ready"
            _, content = svc.get_content(final.artifact_id, "u1")
            assert content
            assert env.draft(draft_id).json()["status"] == "confirmed"

    def test_r9_second_finalize_conflict_artifact_not_rebuilt(self):
        with _generation_env() as env:
            draft_id, _, rid = _accepted_candidate(env)
            svc = _artifact_svc(env)
            _coordinator(env).finalize_candidate(
                draft_id=draft_id, actor_user_id="u1")
            first = svc.find_for_revision(rid, "html", "u1")
            artifact_id = first.artifact_id
            with pytest.raises(HarnessRuntimeError) as second:
                _coordinator(env).finalize_candidate(
                    draft_id=draft_id, actor_user_id="u1")
            assert second.value.code == ErrorCode.PLANNING_DRAFT_CONFLICT
            assert len(svc._artifacts) == 1
            final = svc.find_for_revision(rid, "html", "u1")
            assert final.artifact_id == artifact_id
            assert final.status.value == "ready"


# ── R10/R11：content 直出端点 ─────────────────────────────────────────────

class TestReportContentEndpoint:
    def _finalized(self, env):
        draft_id, thread_id, rid = _accepted_candidate(env)
        _coordinator(env).finalize_candidate(
            draft_id=draft_id, actor_user_id="u1")
        artifact_id = _artifact_svc(env).find_for_revision(
            rid, "html", "u1").artifact_id
        return draft_id, thread_id, rid, artifact_id

    def test_r10_owner_reads_html_intruder_forbidden_same_message(self):
        with _generation_env() as env:
            _, _, _, artifact_id = self._finalized(env)
            url = f"/api/v1/artifacts/{artifact_id}/content"
            r = env.client.get(
                url, headers=SessionIdentityProviderStub.headers("u1"))
            assert r.status_code == 200
            assert "<!DOCTYPE html>" in r.text
            intruder = env.client.get(
                url, headers=SessionIdentityProviderStub.headers("u2"))
            assert intruder.status_code == 403
            assert intruder.json()["code"] == ErrorCode.THREAD_FORBIDDEN.value
            # 与 get 同文案：不向非 owner 泄露存在性差异
            assert intruder.json()["message"] == "无权访问该 Artifact"

    def test_r10_unknown_artifact_404(self):
        with _generation_env() as env:
            r = env.client.get(
                f"/api/v1/artifacts/{uuid.uuid4()}/content",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 404
            assert r.json()["code"] == ErrorCode.PLAN_REVISION_NOT_FOUND.value

    def test_r10_contentless_placeholder_404_fixed_message(self):
        with _generation_env() as env:
            _, _, rid, _ = self._finalized(env)
            stored = env.plan_repo.get_revision(rid, "u1")
            placeholder = _artifact_svc(env).request(stored, "pdf", "u1")
            r = env.client.get(
                f"/api/v1/artifacts/{placeholder.artifact_id}/content",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 404
            assert r.json()["code"] == ErrorCode.PLAN_REVISION_NOT_FOUND.value
            assert r.json()["message"] == "报告内容不存在"

    def test_r11_content_response_security_headers(self):
        with _generation_env() as env:
            _, _, _, artifact_id = self._finalized(env)
            r = env.client.get(
                f"/api/v1/artifacts/{artifact_id}/content",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200
            assert r.headers["content-type"] == "text/html; charset=utf-8"
            assert r.headers["x-content-type-options"] == "nosniff"
            # B07-C29：script-src 由内容哈希放行报告自身那一段脚本——注入
            # 的内联脚本哈希不匹配，照样被拒；外部资源位仍然全禁。
            # B07-C37：``img-src 'self'`` 随项目图集下线**移除**——报告
            # 已不含任何 ``<img>``，自包含红线要求零外部引用。``default-src
            # 'none'`` 仍把图片收在"禁止"上，删掉专用指令不放松任何东西。
            # 断言的是**推导值**而非硬编码字面量：哈希跟着脚本常量走，
            # 脚本改了本断言自动跟随（与渲染器同源，不会脱节）。
            csp = r.headers["content-security-policy"]
            assert csp == (
                "default-src 'none'; style-src 'unsafe-inline'; "
                "script-src " + report_script_csp_source()
            )
            assert "img-src" not in csp
            assert "'unsafe-inline'" not in csp.split("script-src")[1]
            assert r.headers["content-disposition"] == "inline"
            assert r.headers["cache-control"] == "private, no-store"


# ── R13/R14/R19：GET /plans 我的规划列表 ──────────────────────────────────

class TestMyPlansList:
    def test_r13_lists_own_committed_with_projections(self):
        with _generation_env() as env:
            deps = env.client.app.state.deps
            pid, rid, tid = _commit_direct(
                env.plan_repo, actor="u1", thread_repo=deps.thread_repo)
            _commit_direct(env.plan_repo, actor="u2",
                           thread_repo=deps.thread_repo)
            r = _get_plans(env)
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["next_cursor"] is None
            assert [row["plan_id"] for row in body["plans"]] == [pid]
            row = body["plans"][0]
            assert row["thread_id"] == tid
            assert row["revision_id"] == rid
            assert row["draft_id"] is None  # 直造数据无草稿绑定
            assert row["summary_available"] is True
            assert row["origin_name"] == "西安市"
            assert row["day_count"] == 1
            assert row["stop_count"] == 1
            assert row["heritage_names"] == ["安塞腰鼓"]
            assert row["pending_count"] == 0
            assert row["artifact"] is None  # 未 finalize 无报告引用
            assert row["saved_at"]

    def test_r13_candidate_phase_and_uncommitted_not_listed(self):
        with _generation_env() as env:
            _generate_candidate_in(env)  # 候选期 revision（未 commit）
            r = _get_plans(env)
            assert r.status_code == 200
            assert r.json()["plans"] == []

    def test_r13_deleted_thread_plan_excluded(self):
        with _generation_env() as env:
            deps = env.client.app.state.deps
            _commit_direct(env.plan_repo, actor="u1",
                           thread_repo=deps.thread_repo)
            # 该行所在 Thread 保留；另造一行并删除其 Thread
            pid_deleted, _, tid_deleted = _commit_direct(
                env.plan_repo, actor="u1", thread_repo=deps.thread_repo)
            meta = deps.thread_repo.get(tid_deleted)
            deps.thread_repo.update(meta.model_copy(update={
                "status": ThreadStatus.DELETED,
                "deleted_at": utc_now().isoformat(),
            }))
            body = _get_plans(env).json()
            assert [row["plan_id"] for row in body["plans"]]
            assert pid_deleted not in {row["plan_id"] for row in body["plans"]}

    def test_r13_r19_malformed_payload_row_degrades_page_survives(self):
        with _generation_env() as env:
            deps = env.client.app.state.deps
            pid_bad, _, _ = _commit_direct(
                env.plan_repo, actor="u1", payload={},
                thread_repo=deps.thread_repo)
            pid_ok, _, _ = _commit_direct(
                env.plan_repo, actor="u1", thread_repo=deps.thread_repo)
            r = _get_plans(env)
            assert r.status_code == 200, r.text
            rows = {row["plan_id"]: row for row in r.json()["plans"]}
            assert set(rows) == {pid_bad, pid_ok}
            bad = rows[pid_bad]
            assert bad["summary_available"] is False
            assert bad["origin_name"] is None
            assert bad["day_count"] is None
            assert bad["stop_count"] is None
            assert bad["heritage_names"] == []
            assert bad["pending_count"] is None
            assert bad["revision_id"] and bad["saved_at"]
            good = rows[pid_ok]
            assert good["summary_available"] is True
            assert good["origin_name"] == "西安市"

    def test_r13_limit_bounds_422(self):
        with _generation_env() as env:
            for limit in ("0", "51"):
                r = _get_plans(env, params={"limit": limit})
                assert r.status_code == 422, limit

    def test_r14_keyset_pagination_no_gap_no_dup_on_tied_keys(self):
        with _generation_env() as env:
            deps = env.client.app.state.deps
            ts = "2026-09-17T00:00:00+00:00"
            expected = {
                _commit_direct(env.plan_repo, actor="u1", committed_at=ts,
                               thread_repo=deps.thread_repo)[1]
                for _ in range(3)
            }
            seen, cursor = [], None
            for _ in range(5):
                params = {"limit": 1}
                if cursor is not None:
                    params["cursor"] = cursor
                body = _get_plans(env, params=params).json()
                seen.extend(row["revision_id"] for row in body["plans"])
                cursor = body["next_cursor"]
                if cursor is None:
                    break
            assert cursor is None
            assert len(seen) == 3
            assert set(seen) == expected
            assert len(set(seen)) == 3  # 不重不漏


# ── R15/R16：候选响应 artifact 三态与契约快照 ─────────────────────────────

class TestCandidateArtifactContract:
    def test_r15_artifact_three_states_across_lifecycle(self):
        with _generation_env() as env:
            draft_id, _ = _generate_candidate_in(env)
            assert env.candidate(draft_id).json()["artifact"] is None
            accepted = _coordinator(env).accept_candidate(
                draft_id=draft_id, actor_user_id="u1")
            # accept 的护栏锚在草稿态（candidate revision 指针语义见协调器）
            assert env.draft(draft_id).json()["status"] == "approved"
            assert _artifact_svc(env).find_for_revision(
                accepted.revision_id, "html", "u1") is None  # accept 恒无 artifact
            _coordinator(env).finalize_candidate(
                draft_id=draft_id, actor_user_id="u1")
            ref = _artifact_svc(env).find_for_revision(
                accepted.revision_id, "html", "u1")
            assert ref.status.value == "ready"
            # confirmed 读 committed：报告引用有值且一致
            confirmed = env.candidate(draft_id).json()
            assert confirmed["draft_status"] == "confirmed"
            assert confirmed["artifact"]["artifact_id"] == ref.artifact_id

    def test_r15_discard_action_artifact_null(self):
        with _generation_env() as env:
            draft_id, _ = _generate_candidate_in(env)
            r = _candidate_action(env, draft_id, "discard")
            assert r.status_code == 200
            assert r.json()["artifact"] is None

    def test_r16_response_keys_only_add_artifact(self):
        with _generation_env() as env:
            draft_id, _ = _generate_candidate_in(env)
            candidate = env.candidate(draft_id).json()
            assert set(candidate.keys()) == {
                "draft_id", "thread_id", "plan_id", "revision_id",
                "draft_status", "revision_status", "origin", "days", "legs",
                "weather", "transit_options", "profiles", "narration",
                "pending_items", "tradeoffs", "assumptions", "artifact",
                "round_trip_required", "return_journey",
                "findings",
            }
            # R1：accept 端点退役，动作响应键集断言随端点退役删除
            # （candidate 读取响应键集仍由上方断言锁定）。


# ── B07-C21：空行程守卫（blocked 候选不落空报告） ─────────────────────────

class TestFinalizeEmptyItineraryGuard:

    def test_blocked_candidate_accept_rejected(self):
        """主守卫：无行程日的生成不得进入待接受态，accept 因此拒绝。

        正式规格 §90：未过路线质量门的草稿停在可恢复的 ``ready``（不是
        ``candidate_ready``），accept 以"没有可接受的候选"409 拒绝——
        blocked 候选走不到最终确认；诊断行程仍可查看。
        """
        with _generation_env(planner=_FixedPlanner(empty=True)) as env:
            draft_id, _ = _generate_candidate_in(env, expect_status="ready")
            with pytest.raises(HarnessRuntimeError) as rejected:
                _coordinator(env).accept_candidate(
                    draft_id=draft_id, actor_user_id="u1",
                    acknowledge_open_items=True)
            assert rejected.value.code == ErrorCode.PLANNING_DRAFT_CONFLICT
            assert env.draft(draft_id).json()["status"] == "ready"

    def test_accepted_candidate_emptied_payload_finalize_conflict(self):
        """finalize 二次守卫：已接受候选的 payload 无行程日（历史残留/
        异常窗口）时 409 拒绝，草稿停留 approved，不落库空报告。"""
        with _generation_env() as env:
            draft_id, _ = _generate_candidate_in(env)
            accepted = _coordinator(env).accept_candidate(
                draft_id=draft_id, actor_user_id="u1")
            revision_id = accepted.revision_id
            # 模拟残留：candidate revision payload 被清空行程日
            revision = env.plan_repo._revisions[revision_id]
            emptied = dict(revision.payload)
            emptied["days"] = []
            env.plan_repo._revisions[revision_id] = revision.model_copy(
                update={"payload": emptied},
            )
            with pytest.raises(HarnessRuntimeError) as finalized:
                _coordinator(env).finalize_candidate(
                    draft_id=draft_id, actor_user_id="u1")
            assert "没有任何行程日" in str(finalized.value)
            assert env.draft(draft_id).json()["status"] == "approved"
