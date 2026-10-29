"""C71 retrieval success != supporting evidence; no silent provider fallback."""
import asyncio
import httpx
import pytest
from Agent.infrastructure.web.search import DuckDuckGoHtmlSearchProvider
from Agent.infrastructure.web.http import WebResearchError
from Agent.tools.web_research_tools import WebResearchTools


def provider(html, status=200):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(status, text=html, headers={"content-type": "text/html; charset=utf-8"})
    return DuckDuckGoHtmlSearchProvider(client_factory=lambda **kwargs:
        httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs)), calls


def test_provider_preserves_full_query_and_decodes_real_target_without_promoting_snippets():
    query = "华阴 老腔 2026-10-25 场次"
    impl, calls = provider(f'<title>{query} at DuckDuckGo</title><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fa%3Fid%3D2">老腔资料</a><a class="result__snippet">历史资料，不是场次证明</a>')
    result = asyncio.run(WebResearchTools(search_provider=impl).search(query))
    assert calls[0].url.params["q"] == query
    assert result["results"][0]["url"] == "https://example.org/a?id=2"
    assert result["results"][0]["snippet"] == "历史资料，不是场次证明"
    assert result["answer_verified"] is False and result["outcome"] == "leads"


@pytest.mark.parametrize("html,status,reason", [
    ("<title>Captcha</title>", 200, "invalid_response"),
    ("<title>其他查询 at DuckDuckGo</title>", 200, "invalid_response"),
    ("<title>陕西非遗 at DuckDuckGo</title>", 200, "invalid_response"),
    ("", 429, "rate_limited"), ("", 503, "unavailable"),
])
def test_anomalous_search_response_is_a_service_error_not_a_clean_no_match(html, status, reason):
    impl, calls = provider(html, status)
    with pytest.raises(WebResearchError) as caught:
        asyncio.run(impl.search("陕西非遗", 5))
    assert caught.value.error.details["failure_kind"] == reason and len(calls) == 1


def test_explicit_no_result_is_distinct_from_service_failure():
    impl, _ = provider('<title>陕西非遗 at DuckDuckGo</title><div class="no-results">No results found</div>')
    result = asyncio.run(impl.search("陕西非遗", 5))
    assert result.outcome == "no_results" and result.hits == ()


def test_unsafe_targets_are_never_exposed_as_search_evidence():
    impl, _ = provider('<title>陕西非遗 at DuckDuckGo</title><a class="result__a" href="https://127.0.0.1/private">伪造来源</a>')
    with pytest.raises(WebResearchError):
        asyncio.run(impl.search("陕西非遗", 5))
