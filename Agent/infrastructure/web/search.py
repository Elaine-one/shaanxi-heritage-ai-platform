"""Fixed-endpoint HTML search adapter, replaceable through SearchProvider."""
from base64 import urlsafe_b64decode
from binascii import Error as BinasciiError
from html import unescape
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit, parse_qs
import httpx

from Agent.core.contracts import utc_now
from Agent.domain.research.web import SearchHit, SearchObservation
from Agent.infrastructure.web.http import (
    WebResearchError, _BING_SEARCH_URL, _BingResults, _get_limited, _TIMEOUT,
    _validate_public_https_url,
)

SEARCH_URL = "https://html.duckduckgo.com/html/"


class DuckResults(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self.current = None
        self.part = None
        self.in_title = False
        self.title = ""
        self.no_results = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if tag == "title":
            self.in_title = True
        if "no-results" in classes:
            self.no_results = True
        if tag == "a" and "result__a" in classes:
            self.current = {"title": "", "url": attrs.get("href", ""), "snippet": ""}
            self.items.append(self.current)
            self.part = "title"
        elif "result__snippet" in classes and self.current is not None:
            self.part = "snippet"

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag == "a":
            self.part = None

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        if self.part and self.current is not None:
            self.current[self.part] += data


def direct_result_url(value):
    parts = urlsplit("https:" + value if value.startswith("//") else value)
    if parts.hostname in {"duckduckgo.com", "html.duckduckgo.com"} and parts.path == "/l/":
        value = parse_qs(parts.query).get("uddg", [""])[0]
    _, value = _validate_public_https_url(value)
    return value.split("#", 1)[0]


_BING_REDIRECT_HOSTS = {"bing.com", "www.bing.com", "cn.bing.com"}
_TITLE_PATTERN = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _direct_bing_result_url(value):
    parts = urlsplit("https:" + value if value.startswith("//") else value)
    if parts.hostname in _BING_REDIRECT_HOSTS and parts.path.startswith("/ck/"):
        encoded = parse_qs(parts.query).get("u", [""])[0]
        if not encoded.startswith("a1"):
            raise ValueError("unsupported bing redirect")
        raw = encoded[2:]
        try:
            decoded = urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
        except (BinasciiError, UnicodeDecodeError):
            raise ValueError("invalid bing redirect target") from None
        _, value = _validate_public_https_url(decoded)
    else:
        _, value = _validate_public_https_url(value)
    return value.split("#", 1)[0]


def _search_normalize(value):
    return re.sub(r"\s+", "", value).casefold()


def _validated_search_args(query, count):
    if not isinstance(query, str) or not 2 <= len(query.strip()) <= 300:
        raise ValueError("搜索词需为 2 到 300 字")
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 6:
        raise ValueError("搜索条数需为 1 到 6")
    return query.strip()


class DuckDuckGoHtmlSearchProvider:
    def __init__(self, *, client_factory=httpx.AsyncClient):
        self._client_factory = client_factory

    async def search(self, query, count=5):
        query = _validated_search_args(query, count)
        try:
            async with self._client_factory(timeout=_TIMEOUT, follow_redirects=False) as client:
                response = await _get_limited(client, SEARCH_URL, {"q": query})
            if response.status_code != 200:
                raise WebResearchError("搜索服务暂时不可用", reason="rate_limited" if response.status_code == 429 else "unavailable")
            parser = DuckResults()
            parser.feed(response.text)
            normalize = lambda value: re.sub(r"\s+", "", value).casefold()
            if normalize(query) not in normalize(parser.title):
                raise WebResearchError("搜索服务返回异常页面", reason="invalid_response")
            hits, seen = [], set()
            for item in parser.items:
                try:
                    url = direct_result_url(item["url"])
                except ValueError:
                    continue
                title = " ".join(item["title"].split())
                if url in seen or not title:
                    continue
                seen.add(url)
                hits.append(SearchHit(title=title[:300], url=url, snippet=" ".join(item["snippet"].split())[:800]))
                if len(hits) >= count:
                    break
            if not hits and not parser.no_results:
                raise WebResearchError("搜索服务没有返回可识别结果", reason="invalid_response")
            return SearchObservation(query=query, provider="duckduckgo_html", queried_at=utc_now().isoformat(),
                outcome="leads" if hits else "no_results", hits=tuple(hits))
        except (ValueError, WebResearchError):
            raise
        except Exception:
            raise WebResearchError("搜索服务暂时不可用") from None


class BingHtmlSearchProvider:
    """Bing 普通结果页备用源；复用 http 层既有固定端点与解析器。

    仅在主源失败时兜底，输出仍标记 provider="bing_html"，不把摘要当证据。
    """

    def __init__(self, *, client_factory=httpx.AsyncClient):
        self._client_factory = client_factory

    async def search(self, query, count=5):
        query = _validated_search_args(query, count)
        try:
            async with self._client_factory(timeout=_TIMEOUT, follow_redirects=False) as client:
                response = await _get_limited(
                    client, _BING_SEARCH_URL, {"q": query, "count": count})
            if response.status_code != 200:
                raise WebResearchError(
                    "搜索服务暂时不可用",
                    reason="rate_limited" if response.status_code == 429 else "unavailable")
            title_match = _TITLE_PATTERN.search(response.text)
            page_title = unescape(title_match.group(1)) if title_match else ""
            if _search_normalize(query) not in _search_normalize(page_title):
                raise WebResearchError("搜索服务返回异常页面", reason="invalid_response")
            parser = _BingResults()
            parser.feed(response.text)
            hits, seen = [], set()
            for item in parser.items:
                try:
                    url = _direct_bing_result_url(item.get("url", ""))
                except ValueError:
                    continue
                title = " ".join(str(item.get("title") or "").split())
                if url in seen or not title:
                    continue
                seen.add(url)
                hits.append(SearchHit(
                    title=title[:300], url=url,
                    snippet=" ".join(str(item.get("snippet") or "").split())[:800]))
                if len(hits) >= count:
                    break
            if not hits:
                lowered = response.text.casefold()
                no_results = ("没有与此相关的结果" in lowered
                              or "there are no results" in lowered
                              or 'class="b_no"' in lowered)
                if not no_results:
                    raise WebResearchError(
                        "搜索服务没有返回可识别结果", reason="invalid_response")
            return SearchObservation(
                query=query, provider="bing_html",
                queried_at=utc_now().isoformat(),
                outcome="leads" if hits else "no_results", hits=tuple(hits))
        except (ValueError, WebResearchError):
            raise
        except Exception:
            raise WebResearchError("搜索服务暂时不可用") from None


class FallbackSearchProvider:
    """按顺序尝试主源与备用源；仅在主源抛出服务错误时切换。

    主源明确返回 no_results 时不切换（避免把不同索引的差异伪装成同一
    事实）；两个源都失败时保留主源错误，便于如实呈现失败类别。
    """

    def __init__(self, primary, fallback):
        self._primary = primary
        self._fallback = fallback

    async def search(self, query, count=5):
        try:
            return await self._primary.search(query, count)
        except WebResearchError as primary_error:
            try:
                return await self._fallback.search(query, count)
            except WebResearchError:
                raise primary_error from None
