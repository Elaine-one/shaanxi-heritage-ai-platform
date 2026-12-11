from __future__ import annotations

import asyncio

import httpx
import pytest

from Agent.tools import web_research_tools as web
from Agent.infrastructure.web import fetch as page_transport


def _client_factory(handler):
    return lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), **kwargs,
    )


def test_search_uses_fixed_provider_endpoint_and_returns_unverified_sources():
    seen = []

    def handler(request):
        seen.append(request)
        assert request.url.host == "html.duckduckgo.com"
        assert request.url.path == "/html/"
        assert request.url.params["q"] == "陕西非遗"
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                              text="""<title>陕西非遗 at DuckDuckGo</title><a class="result__a" href="https://example.org/a">来源标题</a><a class="result__snippet">摘要内容</a>""")

    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    result = asyncio.run(tools.search("陕西非遗", count=1))
    assert result["count"] == 1
    assert result["results"][0] == {
        "title": "来源标题", "url": "https://example.org/a", "snippet": "摘要内容",
    }
    assert len(seen) == 1
    assert result["answer_verified"] is False and result["outcome"] == "leads"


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
        return ("93.184.216.34",)

    monkeypatch.setattr(page_transport, "_assert_public_resolution", public_resolution)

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
        return ("93.184.216.34",)

    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    old = page_transport._assert_public_resolution
    page_transport._assert_public_resolution = public_resolution
    try:
        with pytest.raises(ValueError, match="不允许访问"):
            asyncio.run(tools.fetch("https://example.org/start"))
    finally:
        page_transport._assert_public_resolution = old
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


@pytest.mark.parametrize("first", ["connect_error", 503, 403])
def test_fetch_has_bounded_public_address_failover_without_bypassing_denials(monkeypatch, first):
    async def addresses(_host):
        return ("93.184.216.34", "93.184.216.35", "93.184.216.36")
    monkeypatch.setattr(page_transport, "_assert_public_resolution", addresses)
    seen = []
    def handler(request):
        seen.append(request.url.host)
        assert request.headers["host"] == "example.org"
        if len(seen) == 1:
            if first == "connect_error":
                raise httpx.ConnectError("unreachable", request=request)
            return httpx.Response(first, text="unavailable")
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<main>公开接待规则</main>")
    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    if first == 403:
        with pytest.raises(web.WebResearchError):
            asyncio.run(tools.fetch("https://example.org/rules"))
        assert len(seen) == 1
    else:
        assert asyncio.run(tools.fetch("https://example.org/rules"))["text"] == "公开接待规则"
        assert seen == ["93.184.216.34", "93.184.216.35"]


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


def test_fetch_decodes_gbk_page_declared_only_in_meta(monkeypatch):
    async def public_resolution(_host):
        return ("93.184.216.34",)

    monkeypatch.setattr(page_transport, "_assert_public_resolution", public_resolution)
    body = ('<html><head><meta charset="gb2312"><title>秦腔演出</title></head>'
            '<body><p>陕西省戏曲研究院 029-12345678</p></body></html>').encode("gbk")

    def handler(_request):
        return httpx.Response(200, headers={"content-type": "text/html"}, content=body)

    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    result = asyncio.run(tools.fetch("https://example.org/gbk"))
    assert "陕西省戏曲研究院" in result["text"]
    assert "029-12345678" in result["text"]
    assert result["charset"] == "gb18030"
    assert result["title"] == "秦腔演出"
    assert result["content_sha256"] and result["bytes"] == len(body)


def test_fetch_page_declaring_gbk_but_encoded_utf8_is_not_mojibake(monkeypatch):
    async def public_resolution(_host):
        return ("93.184.216.34",)

    monkeypatch.setattr(page_transport, "_assert_public_resolution", public_resolution)

    def handler(_request):
        return httpx.Response(200, headers={"content-type": "text/html; charset=gbk"},
                              content="<html><body><p>易俗社剧场</p></body></html>".encode("utf-8"))

    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    result = asyncio.run(tools.fetch("https://example.org/utf8"))
    assert result["text"] == "易俗社剧场"
    assert result["charset"] == "utf-8"


def test_fetch_separates_inline_latin_text_and_keeps_footer_contacts(monkeypatch):
    async def public_resolution(_host):
        return ("93.184.216.34",)

    monkeypatch.setattr(page_transport, "_assert_public_resolution", public_resolution)

    def handler(_request):
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
            text="<html><main><p>Shanxi<b>Opera</b>Show</p></main>"
                 "<footer>咨询电话 029-87654321</footer></html>")

    tools = web.build_web_research_tools(client_factory=_client_factory(handler))
    result = asyncio.run(tools.fetch("https://example.org/contact"))
    assert "Shanxi Opera Show" in result["text"]
    assert "咨询电话 029-87654321" in result["text"]
