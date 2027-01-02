"""双协议流边界契约。所有响应都来自本地 MockTransport。"""
import asyncio
import json

import httpx
import pytest

from Agent.runtime.model_provider import (
    ModelProviderFailureError,
    ModelProviderFailureKind,
    OpenAICompatibleTransport,
    ResponsesTransport,
)


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, body, failure):
        self.body = body
        self.failure = failure
        self.closed = False

    async def __aiter__(self):
        # 在 UTF-8 多字节、CRLF 和字段中间切块。
        for b in self.body.encode():
            yield bytes([b])
        if self.failure:
            raise self.failure()

    async def aclose(self):
        self.closed = True


@pytest.fixture(params=[OpenAICompatibleTransport, ResponsesTransport], ids=["chat", "responses"])
def transport(request):
    return request.param


def _frame(transport):
    if transport is ResponsesTransport:
        event = {"type": "response.completed", "response": {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "鼓"}]}],
            "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
        }}
    else:
        event = {"choices": [{"delta": {"content": "鼓"}}], "usage": {"total_tokens": 4}}
    return "data: " + json.dumps(event, ensure_ascii=False)


async def _collect(transport, body, *, mime="text/event-stream", failure=None):
    stream = ByteStream(body, failure)
    headers = {"Content-Type": mime} if mime else {}

    def respond(_request):
        return httpx.Response(200, stream=stream, headers=headers)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        api = transport(base_url="https://fixture.invalid", api_key="", timeout_seconds=1, client=client)
        try:
            return [frame async for frame in api.stream({})]
        finally:
            assert stream.closed


pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("mime", [None, "text/plain", "text/event-stream; charset=utf-8"])
async def test_ignore_event_only_and_accept_whitespace_separator(transport, mime):
    data = _frame(transport).replace("{", "{\r\ndata: ", 1)
    body = ":ping\r\nevent: ping\r\n\r\n" + data + "\r\n \r\ndata: [DONE]\n\ndata: bad\n\n"
    frames = await _collect(transport, body, mime=mime)
    assert frames[0]["choices"][0]["delta"]["content"] == "鼓"
    assert frames[-1]["usage"]["total_tokens"] == 4


async def test_only_responses_flushes_unterminated_final_event(transport):
    frames = await _collect(transport, _frame(transport))
    if transport is ResponsesTransport:
        assert frames[-1]["usage"]["total_tokens"] == 4
    else:
        assert frames == []


async def test_malformed_data_does_not_become_success(transport):
    with pytest.raises(ModelProviderFailureError) as error:
        await _collect(transport, "data: bad\n\n")
    assert error.value.kind == ModelProviderFailureKind.MALFORMED_RESPONSE


async def test_cancelled_read_is_propagated_and_closed(transport):
    with pytest.raises(asyncio.CancelledError):
        await _collect(transport, "data: unfinished", failure=asyncio.CancelledError)
