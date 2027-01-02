"""Probe the existing search request/response boundary using public queries only."""
from __future__ import annotations

import asyncio
import hashlib
from html.parser import HTMLParser
import json

import httpx

from Agent.tools.web_research_tools import _BING_SEARCH_URL, _BingResults, _get_limited, _TIMEOUT


class SearchPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = ""
        self.in_title = False
        self.query = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag == "input" and attrs.get("name") == "q":
            self.query = attrs.get("value")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, value):
        if self.in_title:
            self.title += value


async def main():
    for query in ("东雷上锣鼓 洽川 展演", "渭南 非遗 展演 2026年10月", "秦腔 国家级非物质文化遗产"):
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False) as client:
                response = await _get_limited(client, _BING_SEARCH_URL, {"q": query, "count": 5})
            results, page = _BingResults(), SearchPage()
            results.feed(response.text)
            page.feed(response.text)
            record = dict(query=query, sent_query=response.request.url.params.get("q"),
                          status=response.status_code, title=page.title, echoed_query=page.query,
                          content_type=response.headers.get("content-type"),
                          body_sha256=hashlib.sha256(response.content).hexdigest(), results=results.items[:5])
        except Exception as exc:
            record = dict(query=query, error_type=type(exc).__name__)
        print(json.dumps(record, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
