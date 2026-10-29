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
