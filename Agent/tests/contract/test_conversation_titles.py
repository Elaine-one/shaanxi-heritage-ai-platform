"""标题是有界、可降级的展示投影；账单和授权仍归父 Run。"""
import json
from dataclasses import replace
from uuid import uuid4

import pytest

from Agent.core.contracts import ContextOutput
from Agent.runtime.auxiliary_model import AuxiliaryUsage
from Agent.runtime.conversation_titles import ConversationTitleGenerator
from Agent.runtime.model import ModelRequest, ModelResponse
from Agent.runtime.model_accounting import ModelBudget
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
