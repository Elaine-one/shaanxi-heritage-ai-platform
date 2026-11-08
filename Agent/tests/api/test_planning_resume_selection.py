# -*- coding: utf-8 -*-
"""批量提问中的收藏项目题：真实 resume 入口 + 真实落库（2026-11-08）。

背景（集成审查缺口）：批量 sink 用顶层 ``interaction.options``（批量为空）
校验项目选择，合法答案被静默跳过——HTTP 200、草稿没写；非法/互斥冲突也
被当成成功。本文件走**真实 resume 端点**（answers[] → 校验器 → sink →
草稿存储），核对最终持久化结果，而不是只看响应码。
"""

import time

from Agent.orchestration.planning_interaction import (
    build_interaction_answer_sink,
    build_interaction_answer_validator,
)
from Agent.runtime import ModelResponse

from test_planning_api import (
    InMemoryPlanningDraftStore,
    SessionIdentityProviderStub,
    _build_app,
    _create_draft,
    _create_thread,
)

_HEADERS = SessionIdentityProviderStub.headers("u1")
# 与 _DEFAULT_FAVORITES（_entry(name, category="传统戏剧", region="陕西")）一致。
_LABEL_PUPPET = "陕西皮影戏 · 传统戏剧 · 陕西"
_LABEL_CLAY = "凤翔泥塑 · 传统戏剧 · 陕西"
_USE_FAVORITES = "按我的收藏推荐"


class _BatchProjectModel:
    """每个 Run 第一次调用即挂起：项目题（field=selected_heritage_ids）+
    普通条件题（travel_mode / travel_days）。"""

    def __init__(self):
        self.steps: dict[str, int] = {}

    async def step(self, request):
        step = self.steps.get(request.run_id, 0)
        self.steps[request.run_id] = step + 1
        if step == 0:
            return ModelResponse(
                request_interaction=True,
                interaction_prompt="两件事想和你确认",
                interaction_questions=(
                    {
                        "id": "items", "prompt": "想看哪些项目？",
                        "field": "selected_heritage_ids", "multi_select": True,
                        "allow_free_text": False,
                        "options": [_LABEL_PUPPET, _LABEL_CLAY, _USE_FAVORITES],
                    },
                    {
                        "id": "mode", "prompt": "怎么走？",
                        "field": "travel_mode",
                        "options": ["自驾", "公共交通"],
                    },
                    {"id": "days", "prompt": "玩几天？", "field": "travel_days"},
                ),
                token_usage=1,
            )
        return ModelResponse(done=True, token_usage=1)


def _build_selection_app():
    planning_repo = InMemoryPlanningDraftStore()
    app, model, _provider = _build_app(
        model=_BatchProjectModel(),
        planning_repo=planning_repo,
        interaction_answer_sink=build_interaction_answer_sink(planning_repo),
        interaction_answer_validator=build_interaction_answer_validator(
            planning_repo),
    )
    return app, planning_repo


def _suspend(client, thread_id):
    r = client.post(f"/api/v1/threads/{thread_id}/runs",
                    json={"user_input": "规划"}, headers=_HEADERS)
    assert r.status_code == 201, r.text
    run_id = r.json()["run_id"]
    for _ in range(100):
        snap = client.get(f"/api/v1/runs/{run_id}", headers=_HEADERS).json()
        if snap["status"] == "waiting_for_user" and snap.get("interaction_id"):
            return run_id, snap["interaction_id"]
        time.sleep(0.02)
    raise AssertionError("未进入 waiting_for_user")


def _draft(client, draft_id):
    r = client.get(f"/api/v1/planning/drafts/{draft_id}", headers=_HEADERS)
    assert r.status_code == 200, r.text
    return r.json()


def _ids(items):
    return [item["heritage_id"] for item in items]


class TestBatchProjectSelectionResume:
    def test_manual_selection_and_other_answers_persist(self):
        app, _repo = _build_selection_app()
        from fastapi.testclient import TestClient

        with TestClient(app) as client:
            thread_id = _create_thread(client, "u1")
            draft = _create_draft(client, thread_id, "u1")
            run_id, interaction_id = _suspend(client, thread_id)
            r = client.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answers": [
                    {"id": "items", "answer": _LABEL_PUPPET},
                    {"id": "mode", "answer": "自驾"},
                    {"id": "days", "answer": "5"},
                ]},
                headers=_HEADERS,
            )
            assert r.status_code == 200, r.text
            stored = _draft(client, draft["draft_id"])

        # 持久化核验（不是只看 200）：具体项目进 manual，其余收藏留参考，
        # 其他题答案同批落库。
        assert _ids(stored["manual_preferences"]) == ["heritage-1"]
        assert _ids(stored["favorite_preferences"]) == ["heritage-2"]
        entries = stored["requirements"]
        assert entries["travel_mode"]["value"] == "self_driving"
        assert entries["travel_days"]["value"] == 5

    def test_favorites_default_persists_reference_without_manual(self):
        app, _repo = _build_selection_app()
        from fastapi.testclient import TestClient

        with TestClient(app) as client:
            thread_id = _create_thread(client, "u1")
            draft = _create_draft(client, thread_id, "u1")
            run_id, interaction_id = _suspend(client, thread_id)
            r = client.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answers": [
                    {"id": "items", "answer": _USE_FAVORITES},
                    {"id": "mode", "answer": "公共交通"},
                    {"id": "days", "answer": "3"},
                ]},
                headers=_HEADERS,
            )
            assert r.status_code == 200, r.text
            stored = _draft(client, draft["draft_id"])

        assert stored["manual_preferences"] == []
        assert _ids(stored["favorite_preferences"]) == [
            "heritage-1", "heritage-2"]
        entries = stored["requirements"]
        assert entries["travel_mode"]["value"] == "public_transport"

    def test_mixed_default_and_selection_is_rejected_not_silently_accepted(self):
        app, _repo = _build_selection_app()
        from fastapi.testclient import TestClient

        with TestClient(app) as client:
            thread_id = _create_thread(client, "u1")
            draft = _create_draft(client, thread_id, "u1")
            run_id, interaction_id = _suspend(client, thread_id)
            r = client.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answers": [
                    {"id": "items",
                     "answer": _LABEL_PUPPET + "、" + _USE_FAVORITES},
                    {"id": "mode", "answer": "自驾"},
                    {"id": "days", "answer": "5"},
                ]},
                headers=_HEADERS,
            )
            # 422 走既有校验反馈（交互卡显示 message、Run 保持挂起可重试）。
            assert r.status_code == 422, r.text
            assert r.json()["code"] == "VALIDATION_ERROR"
            assert "收藏项目选择无法识别" in r.json()["message"]
            snap = client.get(f"/api/v1/runs/{run_id}", headers=_HEADERS).json()
            stored = _draft(client, draft["draft_id"])

        assert snap["status"] == "waiting_for_user", "拒绝后 Run 必须保持挂起"
        assert snap["interaction_id"] == interaction_id
        # 整批不落：项目题被拒，同一批里的普通答案也不得偷偷写入。
        assert stored["manual_preferences"] == []
        entries = stored["requirements"]
        assert "travel_mode" not in entries

    def test_unknown_project_is_rejected(self):
        app, _repo = _build_selection_app()
        from fastapi.testclient import TestClient

        with TestClient(app) as client:
            thread_id = _create_thread(client, "u1")
            draft = _create_draft(client, thread_id, "u1")
            run_id, interaction_id = _suspend(client, thread_id)
            r = client.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answers": [
                    {"id": "items", "answer": "编造项目"},
                    {"id": "mode", "answer": "自驾"},
                    {"id": "days", "answer": "5"},
                ]},
                headers=_HEADERS,
            )
            stored = _draft(client, draft["draft_id"])

        assert r.status_code == 422, r.text
        assert stored["manual_preferences"] == []
