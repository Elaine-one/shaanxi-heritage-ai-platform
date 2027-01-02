""" report listing/history API against isolated MySQL (working_revision_id entry).

列表以 ``plans.working_revision_id`` 为入口（已持久化规划即入列，无报告
Plan 也列出）；有报告行仍以 ``plans.latest_report_id`` 为唯一报告入口：
owner 隔离、已删除 Thread 排除、issue 历史版本 legacy_unassessed、keyset
分页不重不漏、畸形历史 payload 降级、下载响应头、style/thread 溯源字段。
"""
import asyncio
import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from Agent.api_v1 import create_app
from Agent.core.contracts import RevisionStatus, RunStatus
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.planning_draft.planning import (
    PlanningDraft,
    PlanningDraftStatus,
    PlanningRequirements,
)
from Agent.infrastructure.object_store import InMemoryReportObjectStore
from Agent.infrastructure.persistence import build_persistence_components, load_persistence_config
from Agent.runtime.execution.run_lifecycle import PersistedRun
from Agent.threads.models import MessageRole, ThreadMetadata, TranscriptMessage
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


class _NoModel:
    async def step(self, request):  # pragma: no cover — listing never calls the model
        raise AssertionError("listing endpoint must not call the model")


@pytest.fixture
def listing():
    objects = InMemoryReportObjectStore()
    persistence = build_persistence_components(
        load_persistence_config(), report_objects=objects)
    actor = f"c71-list-{uuid4().hex}"
    created: list[str] = []
    state = {"persistence": persistence, "actor": actor, "created": created,
             "report_objects": objects}

    def create_report(*, day_title="秦腔专场", created_at=None, payload=None,
                      report_version_hint=None):
        thread_id, plan_id, run_id, token = (str(uuid4()) for _ in range(4))
        now = created_at or datetime.now(timezone.utc).isoformat()
        persistence.thread_store.create(ThreadMetadata(thread_id=thread_id, user_id=actor))
        persistence.planning_store.create_or_get(PlanningDraft(
            draft_id=str(uuid4()), thread_id=thread_id, actor_user_id=actor,
            status=PlanningDraftStatus.COLLECTING, requirements=PlanningRequirements(),
            manual_preferences=(), favorite_preferences=(), version=1,
            created_at=now, updated_at=now), actor)
        plan = persistence.plan_store.create_plan(plan_id, thread_id, actor)
        body = payload if payload is not None else ActivityPlan.from_payload(dict(
            schema_version=10, requirements_version=1, requested_days=1,
            departure=dict(place_id="p-xian", name="西安"),
            days=[dict(day_index=1, items=[dict(activity_id=str(uuid4()), kind="heritage",
                title=day_title, heritage_id="heritage-1", provenance={"source": "model"})])],
        )).to_payload()
        revision = PlanRevision(revision_id=str(uuid4()), plan_id=plan_id, thread_id=thread_id,
            status=RevisionStatus.WORKING, payload=body, created_by_user_id=actor)
        persistence.plan_store.append_working_revision(revision, actor,
            expected_revision_id=None, expected_requirements_version=1)
        persistence.run_store.create(PersistedRun(run_id=run_id, thread_id=thread_id, user_id=actor,
            status=RunStatus.RUNNING, execution_token=token, created_at=now, updated_at=now))
        from Agent.domain.plan_artifacts.report_operation import ReportGoal
        message_id = f"msg-{run_id}-u"
        persistence.transcript_store.append(TranscriptMessage(message_id=message_id,
            thread_id=thread_id, sequence=1, role=MessageRole.USER,
            content="生成攻略", run_id=run_id))
        operation = persistence.report_store.begin(actor=actor, thread_id=thread_id,
            plan_id=plan_id, request_key=f"request-{uuid4().hex}",
            source_revision_id=revision.revision_id, requirements_version=1,
            expected_latest_report_id=None,
            goal=ReportGoal(purpose="draft", source_message_id=message_id),
            run_id=run_id, execution_token=token)
        persistence.report_store.publish(operation_id=operation["operation_id"], actor=actor,
            run_id=run_id, execution_token=token,
            content=f"<!doctype html><title>{day_title}</title>",
            metadata={"title": day_title, "assessment": "partial"}, assessment="partial")
        if created_at is not None:
            with persistence.pool.transaction() as cursor:
                cursor.execute("UPDATE artifacts SET created_at=%s WHERE plan_id=%s",
                               (created_at, plan_id))
        created.append(thread_id)
        return dict(thread_id=thread_id, plan_id=plan_id, revision_id=revision.revision_id,
                    run_id=run_id, token=token)

    def client():
        composition = _composition(state)
        return composition, TestClient(create_app(composition.deps))

    state["create_report"] = create_report
    state["client"] = client
    try:
        yield state
    finally:
        with persistence.pool.transaction() as cursor:
            for thread_id in created:
                for table in ("report_operations", "artifacts", "plan_revisions", "plans",
                              "planning_drafts", "runtime_events", "transcript_messages",
                              "runs", "threads"):
                    cursor.execute(f"DELETE FROM {table} WHERE thread_id=%s", (thread_id,))
        persistence.close()


def _composition(state):
    from Agent.tests.integration._report_composition import build
    identity = SessionIdentityProviderStub()
    identity.add_user(state["actor"])
    composition = build(_NoModel(), state["actor"],
                        report_objects=state["report_objects"])
    return composition


def _headers(actor):
    return SessionIdentityProviderStub.headers(actor)


def test_list_uses_latest_report_and_excludes_deleted_threads(listing):
    first = listing["create_report"](day_title="第一份")
    second = listing["create_report"](day_title="第二份")
    composition, client = listing["client"]()
    try:
        with client:
            response = client.get("/api/v1/plans", headers=_headers(listing["actor"]))
            assert response.status_code == 200, response.text
            rows = {row["plan_id"]: row for row in response.json()["reports"]}
            assert set(rows) == {first["plan_id"], second["plan_id"]}
            row = rows[first["plan_id"]]
            assert row["assessment"] == "partial" and row["report_version"] == 1
            assert row["report_outdated"] is False
            assert row["title"] == "第一份"
            assert row["origin_name"] == "西安" and row["day_count"] == 1
            assert row["content_url"].endswith("/content")
            # 工作稿再次修改 → 旧报告仍可读，列表标 report_outdated
            with listing["persistence"].pool.transaction() as cursor:
                cursor.execute("UPDATE plans SET working_revision_id=%s WHERE plan_id=%s",
                               (str(uuid4()), first["plan_id"]))
            assert next(row for row in client.get("/api/v1/plans",
                headers=_headers(listing["actor"])).json()["reports"]
                if row["plan_id"] == first["plan_id"])["report_outdated"] is True
            # 删除 Thread → 该行不入列
            meta = listing["persistence"].thread_store.get(second["thread_id"])
            from Agent.core.contracts import ThreadStatus, utc_now
            listing["persistence"].thread_store.update(meta.model_copy(update={
                "status": ThreadStatus.DELETED, "deleted_at": utc_now()}))
            remaining = client.get("/api/v1/plans", headers=_headers(listing["actor"])).json()["reports"]
            assert {row["plan_id"] for row in remaining} == {first["plan_id"]}
    finally:
        asyncio.run(composition.aclose())


def test_keyset_pagination_has_no_gap_or_duplicate_on_tied_timestamps(listing):
    timestamp = "2026-09-17T00:00:00+00:00"
    expected = {listing["create_report"](created_at=timestamp)["plan_id"] for _ in range(3)}
    composition, client = listing["client"]()
    try:
        with client:
            seen, cursor = [], None
            for _ in range(5):
                params = {"limit": 1}
                if cursor is not None:
                    params["cursor"] = cursor
                body = client.get("/api/v1/plans", headers=_headers(listing["actor"]),
                                  params=params).json()
                seen.extend(row["plan_id"] for row in body["reports"])
                cursor = body["next_cursor"]
                if cursor is None:
                    break
            assert cursor is None
            assert len(seen) == len(set(seen)) == 3
            assert set(seen) == expected
    finally:
        asyncio.run(composition.aclose())


def test_malformed_historical_payload_degrades_without_breaking_page(listing):
    good = listing["create_report"](day_title="正常")
    bad = listing["create_report"](day_title="损坏")
    persistence = listing["persistence"]
    with persistence.pool.transaction() as cursor:
        cursor.execute('UPDATE plan_revisions SET payload=%s WHERE revision_id=%s',
                       (json.dumps({"schema_version": 10, "days": "broken"}),
                        bad["revision_id"]))
    composition, client = listing["client"]()
    try:
        with client:
            response = client.get("/api/v1/plans", headers=_headers(listing["actor"]))
            assert response.status_code == 200
            rows = {row["plan_id"]: row for row in response.json()["reports"]}
            assert set(rows) == {good["plan_id"], bad["plan_id"]}
            assert rows[bad["plan_id"]]["summary_available"] is False
            assert rows[bad["plan_id"]]["origin_name"] is None
            assert rows[good["plan_id"]]["summary_available"] is True
    finally:
        asyncio.run(composition.aclose())


def test_report_versions_history_marks_legacy_and_latest(listing):
    data = listing["create_report"](day_title="第一版")
    persistence = listing["persistence"]
    with persistence.pool.transaction() as cursor:
        legacy_id = str(uuid4())
        cursor.execute("INSERT INTO artifacts (artifact_id,revision_id,plan_id,thread_id,owner_user_id,"
                       "format,status,request_parameters,metadata,created_at,updated_at,content) "
                       "VALUES (%s,%s,%s,%s,%s,'html','ready','{}',%s,%s,%s,%s)",
                       (legacy_id, data["revision_id"], data["plan_id"], data["thread_id"],
                        listing["actor"], json.dumps({"template_version": "legacy"}),
                        "2026-01-01", "2026-01-01", "<!doctype html><p>旧正文</p>"))
    composition, client = listing["client"]()
    try:
        with client:
            response = client.get(f"/api/v1/plans/{data['plan_id']}/reports",
                                  headers=_headers(listing["actor"]))
            assert response.status_code == 200, response.text
            reports = response.json()["reports"]
            # report_version 倒序：新版本在前，历史旧正文（NULL）如实标未评估
            assert [row["legacy_unassessed"] for row in reports] == [False, True]
            assert reports[1]["report_version"] is None and reports[1]["assessment"] is None
            assert reports[0]["is_latest"] is True and reports[0]["report_version"] == 1
            assert reports[0]["report_outdated"] is False and reports[1]["report_outdated"] is False
            # 下载：attachment + RF87 中文文件名；正文仍是保存的 HTML
            download = client.get(reports[0]["content_url"], headers=_headers(listing["actor"]),
                                  params={"download": "1"})
            assert download.status_code == 200
            assert download.headers["content-disposition"].startswith("attachment;")
            assert "filename*=UTF-8''" in download.headers["content-disposition"]
            assert download.headers["x-content-type-options"] == "nosniff"
            assert "第一版" in download.text
    finally:
        asyncio.run(composition.aclose())


def test_report_versions_pagination_keeps_legacy_rows_beyond_first_page(listing):
    """B9：版本历史按键集翻页，legacy(NULL→0) 多行不再提前终止或丢失。"""
    data = listing["create_report"](day_title="第一版",
        created_at="2026-02-01T00:00:00+00:00")
    persistence = listing["persistence"]

    def add(artifact_id, version, created_at, title):
        with persistence.pool.transaction() as cursor:
            cursor.execute(
                "INSERT INTO artifacts (artifact_id,revision_id,plan_id,thread_id,"
                "owner_user_id,format,status,request_parameters,metadata,created_at,"
                "updated_at,content,report_version) VALUES (%s,%s,%s,%s,%s,'html','ready',"
                "'{}',%s,%s,%s,%s,%s)",
                (artifact_id, data["revision_id"], data["plan_id"], data["thread_id"],
                 listing["actor"], json.dumps({"title": title}), created_at, created_at,
                 f"<!doctype html><p>{title}</p>", version))

    ids = {"v3": str(uuid4()), "v2": str(uuid4()),
           "l1": str(uuid4()), "l2": str(uuid4())}
    add(ids["v3"], 3, "2026-02-04T00:00:00+00:00", "第三版")
    add(ids["v2"], 2, "2026-02-03T00:00:00+00:00", "第二版")
    add(ids["l1"], None, "2026-01-02T00:00:00+00:00", "旧正文一")
    add(ids["l2"], None, "2026-01-01T00:00:00+00:00", "旧正文二")
    composition, client = listing["client"]()
    try:
        with client:
            headers = _headers(listing["actor"])
            seen, cursor, pages = [], None, 0
            while True:
                params = {"limit": 2}
                if cursor:
                    params["cursor"] = cursor
                response = client.get(
                    f"/api/v1/plans/{data['plan_id']}/reports",
                    headers=headers, params=params)
                assert response.status_code == 200, response.text
                body = response.json()
                seen.extend(body["reports"])
                cursor = body["next_cursor"]
                pages += 1
                assert pages <= 5
                if not cursor:
                    break
            assert [row["report_version"] for row in seen] == [3, 2, 1, None, None]
            assert [row["artifact_id"] for row in seen] == [
                ids["v3"], ids["v2"], seen[2]["artifact_id"], ids["l1"], ids["l2"]]
            assert [row["legacy_unassessed"] for row in seen] == [False, False, False, True, True]
            assert len({row["artifact_id"] for row in seen}) == 5

            # 旧版数值游标仍按“版本严格小于”解释，且下一轮返回新格式游标。
            legacy = client.get(
                f"/api/v1/plans/{data['plan_id']}/reports",
                headers=headers, params={"limit": 10, "cursor": "2"})
            assert legacy.status_code == 200, legacy.text
            assert [row["report_version"] for row in legacy.json()["reports"]] == [1, None, None]
            assert legacy.json()["next_cursor"] is None

            bad = client.get(
                f"/api/v1/plans/{data['plan_id']}/reports",
                headers=headers, params={"limit": 10, "cursor": "not-a-cursor"})
            assert bad.status_code == 422
    finally:
        asyncio.run(composition.aclose())


def test_other_owner_cannot_read_versions(listing):
    data = listing["create_report"]()
    composition, client = listing["client"]()
    try:
        with client:
            response = client.get(f"/api/v1/plans/{data['plan_id']}/reports",
                                  headers=_headers("c71-intruder"))
            assert response.status_code in {403, 404}
            assert "第一版" not in response.text
    finally:
        asyncio.run(composition.aclose())


def test_plans_listing_includes_plans_without_report(listing):
    """已持久化规划（有 working_revision_id）即使没有报告也入列。

    无报告行 artifact 相关字段为 null（content_url=None），规划摘要按
    工作稿可读；无报告行排在有报告行之后（空 created_at 落尾），keyset
    分页跨过该边界仍不重不漏；有报告行语义不变。
    """
    with_report = listing["create_report"](day_title="有报告")
    persistence = listing["persistence"]
    actor = listing["actor"]
    thread_id, plan_id = str(uuid4()), str(uuid4())
    now = datetime.now(timezone.utc).isoformat()
    persistence.thread_store.create(ThreadMetadata(thread_id=thread_id, user_id=actor))
    persistence.planning_store.create_or_get(PlanningDraft(
        draft_id=str(uuid4()), thread_id=thread_id, actor_user_id=actor,
        status=PlanningDraftStatus.COLLECTING, requirements=PlanningRequirements(),
        manual_preferences=(), favorite_preferences=(), version=1,
        created_at=now, updated_at=now), actor)
    persistence.plan_store.create_plan(plan_id, thread_id, actor)
    revision = PlanRevision(revision_id=str(uuid4()), plan_id=plan_id,
        thread_id=thread_id, status=RevisionStatus.WORKING,
        payload=ActivityPlan.from_payload(dict(
            schema_version=10, requirements_version=1, requested_days=1,
            departure=dict(place_id="p-xian", name="西安"),
            days=[dict(day_index=1, items=[dict(activity_id=str(uuid4()),
                kind="heritage", title="无报告规划", heritage_id="heritage-1",
                provenance={"source": "model"})])],
        )).to_payload(), created_by_user_id=actor)
    persistence.plan_store.append_working_revision(revision, actor,
        expected_revision_id=None, expected_requirements_version=1)
    listing["created"].append(thread_id)
    composition, client = listing["client"]()
    try:
        with client:
            headers = _headers(actor)
            response = client.get("/api/v1/plans", headers=headers)
            assert response.status_code == 200, response.text
            rows = response.json()["reports"]
            assert {row["plan_id"] for row in rows} == {
                with_report["plan_id"], plan_id}
            bare = next(row for row in rows if row["plan_id"] == plan_id)
            assert bare["artifact_id"] is None
            assert bare["source_revision_id"] is None
            assert bare["content_url"] is None
            assert bare["created_at"] is None
            assert bare["report_version"] is None
            assert bare["report_outdated"] is False
            # 规划摘要按工作稿可读（无报告不阻塞「我的规划」展示）
            assert bare["summary_available"] is True
            assert bare["origin_name"] == "西安"
            # 无报告行排在有报告行之后（空 created_at 落尾）
            assert rows[-1]["plan_id"] == plan_id
            # 有报告行语义不变
            rich = next(row for row in rows
                        if row["plan_id"] == with_report["plan_id"])
            assert rich["artifact_id"]
            assert rich["content_url"].endswith("/content")
            assert rich["title"] == "有报告"
            # 分页跨过空 created_at 边界仍不重不漏
            seen, cursor = [], None
            for _ in range(4):
                params = {"limit": 1}
                if cursor is not None:
                    params["cursor"] = cursor
                body = client.get("/api/v1/plans", headers=headers,
                                  params=params).json()
                seen.extend(row["plan_id"] for row in body["reports"])
                cursor = body["next_cursor"]
                if cursor is None:
                    break
            assert len(seen) == 2 and len(set(seen)) == 2
            assert set(seen) == {with_report["plan_id"], plan_id}
            assert seen[-1] == plan_id
    finally:
        asyncio.run(composition.aclose())


def test_report_rows_and_versions_expose_style_and_thread(listing):
    """报告列表行与版本历史返回 report style 与来源 Thread（id/标题）。"""
    data = listing["create_report"](day_title="杂志风")
    persistence = listing["persistence"]
    with persistence.pool.transaction() as cursor:
        cursor.execute(
            "SELECT metadata FROM artifacts WHERE artifact_id="
            "(SELECT latest_report_id FROM plans WHERE plan_id=%s)",
            (data["plan_id"],))
        metadata = json.loads(cursor.fetchone()[0])
        metadata.update(style="travel-magazine", title="杂志风",
                        assessment="partial")
        cursor.execute(
            "UPDATE artifacts SET metadata=%s WHERE artifact_id="
            "(SELECT latest_report_id FROM plans WHERE plan_id=%s)",
            (json.dumps(metadata), data["plan_id"]))
        cursor.execute("UPDATE threads SET display_metadata=%s WHERE thread_id=%s",
                       (json.dumps({"title": "丝路会话"}), data["thread_id"]))
    composition, client = listing["client"]()
    try:
        with client:
            headers = _headers(listing["actor"])
            rows = client.get("/api/v1/plans", headers=headers).json()["reports"]
            row = next(r for r in rows if r["plan_id"] == data["plan_id"])
            assert row["style"] == "travel-magazine"
            assert row["thread_id"] == data["thread_id"]
            versions = client.get(
                f"/api/v1/plans/{data['plan_id']}/reports",
                headers=headers)
            assert versions.status_code == 200, versions.text
            version_rows = versions.json()["reports"]
            assert version_rows[0]["style"] == "travel-magazine"
            assert version_rows[0]["thread_id"] == data["thread_id"]
            assert version_rows[0]["thread_title"] == "丝路会话"
    finally:
        asyncio.run(composition.aclose())
