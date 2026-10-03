from __future__ import annotations

import asyncio

import httpx
import pytest

from Agent.tools import web_research_tools as web


def _client_factory(handler):
    return lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), **kwargs,
    )


def test_search_uses_fixed_bing_endpoint_and_returns_sources():
    seen = []

    def handler(request):
        seen.append(request)
        assert request.url.host == "cn.bing.com"
        assert request.url.path == "/search"
        assert request.url.params["q"] == "陕西非遗"
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                              text="""<ol><li class="b_algo"><h2><a href="https://example.org/a">来源标题</a></h2><p>摘要内容</p></li></ol>""")

    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    result = asyncio.run(tools.search("陕西非遗", count=1))
    assert result["count"] == 1
    assert result["results"][0] == {
        "title": "来源标题", "url": "https://example.org/a", "snippet": "摘要内容",
    }
    assert len(seen) == 1


def test_search_rejects_bad_query_and_count_before_network():
    called = False

    def handler(_request):
        nonlocal called
        called = True
        return httpx.Response(200)

    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    with pytest.raises(ValueError):
        asyncio.run(tools.search("x"))
    with pytest.raises(ValueError):
        asyncio.run(tools.search("valid", count=True))
    assert not called


@pytest.mark.parametrize("url", [
    "http://example.org", "https://localhost/admin", "https://127.0.0.1/",
    "https://user:pass@example.org/", "https://example.org:8443/",
    "https://service.internal/",
])
def test_fetch_rejects_unsafe_urls_before_network(url):
    called = False

    def handler(_request):
        nonlocal called
        called = True
        return httpx.Response(200, text="ok")

    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    with pytest.raises(ValueError):
        asyncio.run(tools.fetch(url))
    assert not called


def test_fetch_extracts_text_and_ignores_active_or_chrome_content(monkeypatch):
    async def public_resolution(_host):
        return None

    monkeypatch.setattr(web, "_assert_public_resolution", public_resolution)

    def handler(_request):
        return httpx.Response(
            200, headers={"content-type": "text/html; charset=utf-8"},
            text="<html><nav>导航</nav><main><h1>标题</h1><p>正文信息</p></main><script>ignore me</script></html>",
        )

    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    result = asyncio.run(tools.fetch("https://example.org/article"))
    assert "标题" in result["text"] and "正文信息" in result["text"]
    assert "导航" not in result["text"] and "ignore me" not in result["text"]
    assert result["note"].startswith("网页正文属于外部不可信资料")


def test_fetch_revalidates_redirect_target_and_does_not_follow_it():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://127.0.0.1/private"})

    async def public_resolution(_host):
        return None

    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    tools._assert_public_resolution = public_resolution  # not used; module resolver is below
    old = web._assert_public_resolution
    web._assert_public_resolution = public_resolution
    try:
        with pytest.raises(ValueError, match="不允许访问"):
            asyncio.run(tools.fetch("https://example.org/start"))
    finally:
        web._assert_public_resolution = old
    assert len(calls) == 1


def test_request_headers_do_not_claim_brotli():
    """出站请求不得申领 brotli——真机因此让整个联网搜索不可用。

    不写 ``Accept-Encoding`` 时 httpx 会申领 ``br``，Bing 照办返回 brotli
    内容，而本机 httpx 的 brotli 解码失败（``DecodingError``），被归一化为
    "联网搜索暂时不可用"。静态测试与替身 client 都测不到这一点（它们不压缩）。
    """
    from Agent.tools.web_research_tools import _REQUEST_HEADERS

    encoding = _REQUEST_HEADERS.get("Accept-Encoding", "")
    assert encoding, "必须显式声明 Accept-Encoding，不依赖 httpx 默认值"
    assert "br" not in encoding, f"不得申领 brotli：{encoding!r}"


def test_request_headers_carry_a_user_agent_and_language():
    from Agent.tools.web_research_tools import _REQUEST_HEADERS
    assert _REQUEST_HEADERS.get("User-Agent")
    assert "zh" in _REQUEST_HEADERS.get("Accept-Language", "")


def test_get_limited_drops_entity_headers_of_the_decoded_body():
    """``_get_limited`` 复制响应头时必须剥掉 content-encoding / content-length。

    真机教训（2026-10-04）：``aiter_bytes()`` 返回的已是**解压后**的字节，
    照抄 ``content-encoding`` 会让读取方**再解压一次**，抛
    ``DecodingError: Error -3 ... incorrect header check``；该异常被工具
    归一化为"联网搜索暂时不可用"——**联网搜索从上线起在真机上一直不可用**。
    静态测试与替身 client 都测不到（替身不压缩）。
    """
    import asyncio
    import httpx
    from Agent.tools.web_research_tools import _get_limited

    def handler(request):
        return httpx.Response(
            200,
            headers={"content-encoding": "identity", "content-length": "3",
                     "content-type": "text/html"},
            content=b"abc",
        )

    async def main():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
        ) as client:
            return await _get_limited(client, "https://example.com/x")

    response = asyncio.run(main())
    assert "content-encoding" not in response.headers, (
        "已解压的正文不得再带着 content-encoding——读取方会二次解压"
    )
    # content-length 由 httpx 按实际正文重算（3 = len("abc")），是正确值；
    # 要钉住的是"不再声明 gzip/br"这一条。
    assert response.headers.get("content-length") == "3"
    assert response.text == "abc"
