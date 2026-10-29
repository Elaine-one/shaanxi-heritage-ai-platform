"""Public search/source receipts, development only; no LLM or automatic quality pass.

python -m Agent.tests.evaluation.c71_search_probe --output logs/c71-search-attempt-1.jsonl
The output is exclusive-created so a failed attempt is never overwritten.
"""
import argparse
import asyncio
from dataclasses import asdict
import json
from pathlib import Path
from urllib.parse import urlsplit

from Agent.infrastructure.web.search import DuckDuckGoHtmlSearchProvider
from Agent.infrastructure.web.fetch import PublicPageFetcher


def primary_candidate(url):
    host = urlsplit(url).hostname or ""
    return host.endswith((".gov.cn", ".edu.cn")) or host in {
        "www.ihchina.cn", "www.sxhm.com", "www.beilin-museum.com", "www.bmy.com.cn", "www.xabwy.com"}


async def probe(output):
    fixture = Path(__file__).parents[1] / "fixtures" / "c71_search_quality.json"
    all_cases = json.loads(fixture.read_text(encoding="utf-8"))["cases"]
    cases = [case for case in all_cases if case["split"] == "development"]
    search, fetch = DuckDuckGoHtmlSearchProvider(), PublicPageFetcher()
    for case in cases:
        record = dict(case_id=case["id"], query=case["query"], split="development", review="pending", sources=[])
        try:
            observation = await search.search(case["query"], 5)
            record["search"] = asdict(observation)
            candidates = sorted(enumerate(observation.hits), key=lambda pair: (not primary_candidate(pair[1].url), pair[0]))
            # Read all top-five originals, prioritizing official candidates.
            # Neither the reference URL nor support words enter provider input.
            for rank, hit in candidates:
                source = dict(rank=rank + 1, url=hit.url)
                try:
                    source["observation"] = await fetch.fetch(hit.url)
                except Exception as exc:
                    source["error_type"] = type(exc).__name__
                    source["reason"] = str(exc)
                record["sources"].append(source)
        except Exception as exc:
            record["error_type"] = type(exc).__name__
            record["reason"] = str(exc)
        output.write(json.dumps(record, ensure_ascii=False) + "\n")
        output.flush()
        print(json.dumps(dict(case_id=case["id"], hits=len(record.get("search", {}).get("hits", [])),
            originals=sum("observation" in source for source in record["sources"]), review="pending")), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    with Path(args.output).open("x", encoding="utf-8") as output:
        asyncio.run(probe(output))
