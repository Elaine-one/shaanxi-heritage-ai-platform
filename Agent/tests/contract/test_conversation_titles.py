"""标题是有界、可降级的展示投影；账单和授权仍归父 Run。"""
import json
from dataclasses import replace
from uuid import uuid4

import pytest

from Agent.core.contracts import ContextOutput
from Agent.runtime.models.auxiliary_model import AuxiliaryUsage
from Agent.runtime.session.conversation_titles import ConversationTitleGenerator
from Agent.runtime.models.model import ModelRequest, ModelResponse
from Agent.runtime.models.model_accounting import ModelBudget
from Agent.threads.models import ThreadMetadata, TranscriptMessage
from Agent.threads.memory_repository import InMemoryThreadRepository, InMemoryTranscriptRepository


def fixture():
    threads, transcript = InMemoryThreadRepository(), InMemoryTranscriptRepository()
    tid = str(uuid4())
    threads.create(ThreadMetadata(thread_id=tid, user_id="owner", display_metadata={"other": "preserved"}))
    transcript.append(TranscriptMessage(thread_id=tid, message_id=str(uuid4()), sequence=1,
        role="user", content="你好，想了解传统戏剧"))
    request = ModelRequest(thread_id=tid, run_id=str(uuid4()), actor_user_id="owner",
        user_input="陕西皮影有哪些艺术特点？", context=ContextOutput(thread_id=tid, sections=[], total_tokens=0),
        budget=ModelBudget(10000, 1000, lambda _: None), auxiliary_usage=AuxiliaryUsage(),
        remaining_model_steps=5, context_checkpoint={})
    return threads, transcript, request


class TitleModel:
    def __init__(self, content='陕西皮影的历史与艺术', *, action=None):
        self.calls, self.content, self.action = [], content, action

    async def step(self, request):
        self.calls.append(request)
        assert request.context_mode == "isolated" and request.allowed_tools == ()
        assert request.budget.max_output_tokens == 512
        if self.action:
            self.action()
        return ModelResponse(content=self.content, token_usage=25, done=True)


@pytest.mark.asyncio
async def test_title_uses_conversation_and_answer_then_persists_once_with_accounting():
    threads, transcript, request = fixture()
    model = TitleModel()
    generator = ConversationTitleGenerator(threads, transcript)
    answer = ModelResponse(content="皮影以雕刻、透光色彩和影戏表演见长。", done=True, token_usage=100)
    await generator.generate(request, answer, model)
    metadata = threads.get(request.thread_id).display_metadata
    assert metadata == {"other": "preserved", "title": "陕西皮影的历史与艺术", "title_source": "model"}
    payload = json.loads(model.calls[0].user_input)
    assert payload["messages"][0]["content"].startswith("你好")
    assert payload["messages"][-1]["content"] == answer.content
    assert request.auxiliary_usage.drain() == (25, 1)
    await generator.generate(replace(request, context_checkpoint={}), answer, model)
    assert len(model.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ['', '第一行\n第二行', '# 不要标题格式', '{"title":"有效主题","extra":true}'])
async def test_invalid_title_is_optional_and_charged_without_retries(content):
    threads, transcript, request = fixture()
    model = TitleModel(content)
    generator = ConversationTitleGenerator(threads, transcript)
    response = ModelResponse(content="回答", done=True)
    await generator.generate(request, response, model)
    await generator.generate(request, response, model)
    assert "title" not in threads.get(request.thread_id).display_metadata
    assert len(model.calls) == 1
    assert request.auxiliary_usage.drain() == (25, 1)


@pytest.mark.asyncio
async def test_title_does_not_override_explicit_title_or_run_on_another_owner():
    threads, transcript, request = fixture()
    model = TitleModel()
    generator = ConversationTitleGenerator(threads, transcript)
    await generator.generate(replace(request, actor_user_id="other"), ModelResponse(content="回答", done=True), model)
    assert not model.calls
    current = threads.get(request.thread_id)
    current.display_metadata["title"] = "自己命名"
    threads.update(current)
    await generator.generate(request, ModelResponse(content="回答", done=True), model)
    assert not model.calls


@pytest.mark.asyncio
async def test_model_title_refreshes_only_when_trip_revision_changes():
    threads, transcript, request = fixture()
    topic = {"revision_id": "rev-1", "days": 2, "departure": "西安",
             "day_themes": ["宝鸡社火"]}
    generator = ConversationTitleGenerator(
        threads, transcript, trip_reader=lambda _tid, _actor: topic)
    first = TitleModel("宝鸡社火两日游")
    await generator.generate(replace(request, context_checkpoint={}),
                             ModelResponse(content="回答", done=True), first)
    metadata = threads.get(request.thread_id).display_metadata
    assert metadata["title"] == "宝鸡社火两日游"
    assert metadata["title_source"] == "model"
    assert metadata["title_trip_revision"] == "rev-1"
    payload = json.loads(first.calls[0].user_input)
    assert payload["current_trip"]["revision_id"] == "rev-1"

    # 同一行程版本：不重复调用模型
    same = TitleModel("不应覆盖")
    await generator.generate(replace(request, context_checkpoint={}),
                             ModelResponse(content="回答", done=True), same)
    assert not same.calls

    # 行程被修改（版本变化）：自动标题更新为当前行程主题
    topic["revision_id"] = "rev-2"
    topic["departure"] = "渭南"
    topic["day_themes"] = ["华阴老腔"]
    refreshed = TitleModel("渭南老腔两日游")
    await generator.generate(replace(request, context_checkpoint={}),
                             ModelResponse(content="已改为渭南", done=True), refreshed)
    assert len(refreshed.calls) == 1
    metadata = threads.get(request.thread_id).display_metadata
    assert metadata["title"] == "渭南老腔两日游"
    assert metadata["title_trip_revision"] == "rev-2"


@pytest.mark.asyncio
async def test_user_named_title_wins_over_auto_refresh():
    threads, transcript, request = fixture()
    current = threads.get(request.thread_id)
    current.display_metadata = {"title": "我的私有行程名", "title_source": "user",
                                "title_trip_revision": "rev-0"}
    threads.update(current)
    topic = {"revision_id": "rev-9", "days": 3, "departure": "西安"}
    model = TitleModel("自动标题不应写入")
    await ConversationTitleGenerator(
        threads, transcript, trip_reader=lambda _tid, _actor: topic).generate(
            replace(request, context_checkpoint={}),
            ModelResponse(content="回答", done=True), model)
    assert not model.calls
    metadata = threads.get(request.thread_id).display_metadata
    assert metadata["title"] == "我的私有行程名"
    assert metadata["title_source"] == "user"


@pytest.mark.asyncio
async def test_late_title_generation_cannot_override_concurrent_user_rename():
    threads, transcript, request = fixture()
    generator = ConversationTitleGenerator(
        threads, transcript,
        trip_reader=lambda _tid, _actor: {"revision_id": "rev-1"})

    def rename():
        current = threads.get(request.thread_id)
        current.display_metadata = {**current.display_metadata,
                                    "title": "用户刚改名", "title_source": "user"}
        threads.update(current)

    model = TitleModel("模型稍后生成的标题", action=rename)
    await generator.generate(replace(request, context_checkpoint={}),
                             ModelResponse(content="回答", done=True), model)
    metadata = threads.get(request.thread_id).display_metadata
    assert metadata["title"] == "用户刚改名"
    assert metadata["title_source"] == "user"


@pytest.mark.asyncio
async def test_late_title_cannot_revive_a_deleted_thread():
    threads, transcript, request = fixture()
    def delete():
        row = threads.get(request.thread_id)
        row.mark_deleted()
        threads.update(row)
    await ConversationTitleGenerator(threads, transcript).generate(
        request, ModelResponse(content="回答", done=True), TitleModel(action=delete))
    assert "title" not in threads.get(request.thread_id).display_metadata


@pytest.mark.asyncio
async def test_missing_budget_and_waiting_answers_do_not_trigger_auxiliary_calls():
    threads, transcript, request = fixture()
    model = TitleModel()
    generator = ConversationTitleGenerator(threads, transcript)
    await generator.generate(replace(request, budget=ModelBudget(10, 1, lambda _: None)), ModelResponse(content="回答", done=True), model)
    await generator.generate(request, ModelResponse(content="请选择", request_interaction=True, done=True), model)
    assert not model.calls
