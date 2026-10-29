"""Fixed-endpoint HTML search adapter, replaceable through SearchProvider."""
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit, parse_qs
import httpx

from Agent.core.contracts import utc_now
from Agent.domain.research.web import SearchHit, SearchObservation
from Agent.infrastructure.web.http import WebResearchError, _get_limited, _TIMEOUT, _validate_public_https_url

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


class DuckDuckGoHtmlSearchProvider:
    def __init__(self, *, client_factory=httpx.AsyncClient):
        self._client_factory = client_factory

    async def search(self, query, count=5):
        if not isinstance(query, str) or not 2 <= len(query.strip()) <= 300:
            raise ValueError("搜索词需为 2 到 300 字")
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 6:
            raise ValueError("搜索条数需为 1 到 6")
        query = query.strip()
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
