"""网络研究的观察契约：搜索命中、搜索观察结果与检索/抓取方协议。

只有数据契约，不拥有网络访问实现；接入方按协议注入 provider。
"""

from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    snippet: str


@dataclass(frozen=True)
class SearchObservation:
    query: str
    provider: str
    queried_at: str
    outcome: Literal["leads", "no_results"]
    hits: tuple[SearchHit, ...]


class SearchProvider(Protocol):
    async def search(self, query: str, count: int) -> SearchObservation: ...


class PageFetcher(Protocol):
    async def fetch(self, url: str) -> dict: ...
