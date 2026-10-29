# -*- coding: utf-8 -*-
"""C71 QUALITY-02/03 逐题评分器：搜索与原文支持，人工独立判定输入。

输入：c71_search_probe 的 jsonl（真实检索 + 原文读取凭据）。
评分：对每条 development 正例，检查 Top5 是否含相关来源（QUALITY-02）
与原文是否实际包含 required_support（QUALITY-03）。oracle URL 仅用于
独立核验对照，不进入被测系统。输出逐题明细与分组分数。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

FIXTURE = Path(__file__).parents[1] / "fixtures" / "c71_search_quality.json"


def normalize(text):
    return re.sub(r"\s+", "", text or "")


def host_of(url):
    return (urlsplit(url).hostname or "").lower()


def score_case(case, record):
    """返回 dict(id, top5_relevant, original_support, notes)。

    相关性判定（QUALITY-02，确定性代理）：Top5 中存在与 reference_url
    同域，或标题/摘要同时含 required_support 中全部词元。真实语义相关性
    由人工在 B6 签收时复核，本评分器给出可复核的初判。
    支持判定（QUALITY-03）：实际读取的原文 text 包含 required_support
    全部词元（normalize 后子串），且原文来自真实 fetch 而非搜索摘要。
    """
    support_terms = [normalize(term) for term in case["required_support"]]
    reference_host = host_of(case.get("reference_url") or "")
    search = record.get("search") or {}
    hits = search.get("hits") or []
    top5_relevant = False
    relevant_rank = None
    for index, hit in enumerate(hits[:5]):
        same_host = reference_host and host_of(hit.get("url", "")) == reference_host
        blob = normalize(hit.get("title", "")) + normalize(hit.get("snippet", ""))
        terms_hit = all(term in blob for term in support_terms)
        if same_host or terms_hit:
            top5_relevant = True
            relevant_rank = index + 1
            break
    original_support = False
    supporting_url = None
    for source in record.get("sources", []):
        observation = source.get("observation")
        if not observation:
            continue
        body = normalize(observation.get("text", ""))
        if body and all(term in body for term in support_terms):
            original_support = True
            supporting_url = source.get("url")
            break
    return dict(id=case["id"], category=case["category"],
                top5_relevant=top5_relevant, relevant_rank=relevant_rank,
                original_support=original_support, supporting_url=supporting_url,
                hits=len(hits), originals_read=sum(
                    1 for source in record.get("sources", []) if "observation" in source))


def main(jsonl_path):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    cases = {case["id"]: case for case in fixture["cases"]}
    records = [json.loads(line) for line in Path(jsonl_path).read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = []
    for record in records:
        case = cases.get(record.get("case_id"))
        if not case or case["split"] != "development" or case["expected"] != "supported":
            continue
        rows.append(score_case(case, record))
    top5 = sum(row["top5_relevant"] for row in rows)
    support = sum(row["original_support"] for row in rows)
    by_category = {}
    for row in rows:
        bucket = by_category.setdefault(row["category"], dict(total=0, top5=0, support=0))
        bucket["total"] += 1
        bucket["top5"] += row["top5_relevant"]
        bucket["support"] += row["original_support"]
    print(json.dumps(dict(
        cases=len(rows), top5_relevant=f"{top5}/{len(rows)}",
        original_support=f"{support}/{len(rows)}",
        by_category=by_category), ensure_ascii=False, indent=1))
    for row in rows:
        flag = "OK " if row["top5_relevant"] and row["original_support"] else "MISS"
        print(flag, row["id"], row["category"],
              f"top5={row['top5_relevant']}(rank={row['relevant_rank']})",
              f"support={row['original_support']}",
              f"originals={row['originals_read']}",
              row["supporting_url"] or "")


if __name__ == "__main__":
    main(sys.argv[1])
