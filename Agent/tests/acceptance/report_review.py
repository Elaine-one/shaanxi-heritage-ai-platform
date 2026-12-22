# -*- coding: utf-8 -*-
"""报告质量**模型评审**（用户视角），与脚本硬门互补。

口径（定）：
- 脚本 oracle（``content_oracle.yaml``）抓硬缺陷：缺章节、内部术语泄漏、概览混入
 钟点、partial 缺"待落实"段。它快、确定、每次跑，但判不了"这份攻略好不好用"。
- 本模块补质量层：把**已保存报告的用户可见正文**交给模型，按真实用户读报告的
 标准打分（真实性/可用性/节奏/语言/完整性），并要求指出原文片段级问题。
 慢、有波动，只抽样跑。

纪律：
- 只读数据库里的 saved 报告，不写业务库；
- 模型必须返回严格 JSON，解析失败**报错**而不是静默给 0 分；
- 评分不是验收门禁（不阻断），但 / 问题必须进交付清单。

用法（CWD=仓库根，Agent/.env 提供 LLM_*）::

 python -m Agent.tests.acceptance.report_review --limit 3
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

__all__ = ["load_reports", "review_report", "main"]

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "temp" / "live-browser"

#: 用户视角评分维度（1=不可用，5=可直接照着走）。
RUBRIC = {
    "truthfulness": "是否把没核实的事实说成已核实（5=完全没有，1=多处编造）",
    "usability": "照着这份报告能不能直接安排行程（5=能，1=只能当参考）",
    "pacing": "节奏是否合理、是否考虑休息与转场（5=合理，1=明显赶或散）",
    "language": "是否像人写的、有没有内部系统用语（5=自然，1=机器味重）",
    "completeness": "该有的信息是否齐全（逐日活动/交通/吃饭/待确认项）",
}

_SYSTEM = """你是刚拿到一份旅行攻略的普通用户，不是开发者。请按真实用户的标准读这份攻略并打分。

只输出一个 JSON 对象，不要输出任何其它文字。格式：
{
  "scores": {"truthfulness": 1-5, "usability": 1-5, "pacing": 1-5,
             "language": 1-5, "completeness": 1-5},
  "issues": [
    {"severity": "P0|P1|P2", "quote": "报告原文片段（<=40字）",
     "problem": "用户会怎么不舒服/被误导", "fix": "一句话建议"}
  ],
  "summary": "一句话总评（用户口吻）"
}

评分标准：1=不可用，3=能用但明显有瑕疵，5=可以直接照着走。
严重度：P0=会误导用户或无法执行；P1=明显影响体验；P2=小瑕疵。
只报告你**在报告正文里看得到**的问题；不要臆测后台数据。"""


def _plain_text(html: str) -> str:
    # 必须整段删除 script/style 的内容：旧写法 `.*?</>` 只吃到第一个 ">"，
    # 把标签删了、CSS 正文留下来，评审模型会误判"正文开头露出 CSS"。
    text = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", " ", html)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def load_reports(limit: int) -> list[dict]:
    """读最近 N 份 saved 报告（只读）。"""
    import pymysql
    from dotenv import load_dotenv

    load_dotenv(ROOT / "Agent" / ".env")
    connection = pymysql.connect(
        host=os.environ["AGENT_DB_HOST"],
        port=int(os.environ.get("AGENT_DB_PORT", "3306")),
        user=os.environ["AGENT_DB_USER"],
        password=os.environ["AGENT_DB_PASSWORD"],
        database=os.environ["AGENT_DB_NAME"], charset="utf8mb4")
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT o.thread_id, o.assessment, a.metadata, o.created_at
                   FROM report_operations o
                   JOIN artifacts a ON a.artifact_id = o.result_artifact_id
                   WHERE o.status = 'saved'
                   ORDER BY o.created_at DESC LIMIT %s""", (limit,))
            rows = cursor.fetchall()
    finally:
        connection.close()
    from Agent.infrastructure.object_store import build_report_object_store
    objects = build_report_object_store(dict(os.environ))
    return [{"thread_id": thread_id, "assessment": assessment,
             "text": _plain_text(objects.get(json.loads(metadata)["body_storage"]["key"]).decode("utf-8")), "created_at": created_at}
            for thread_id, assessment, metadata, created_at in rows]


def _chat(messages: list[dict], *, retries: int = 2) -> str:
    """调用 OpenAI 兼容端点（httpx 同步；与生产 provider 同协议）。

 该项目端点会把大量 token 花在 reasoning 上；空 content 视为失败并重试，
 而不是当成"模型没意见"。
 """
    import httpx

    base = os.environ["LLM_BASE_URL"].rstrip("/")
    payload = {
        "model": os.environ["LLM_MODEL"],
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": 6000,
        "stream": False,
    }
    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {os.environ['LLM_API_KEY']}"}
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with httpx.Client(timeout=180.0) as client:
                response = client.post(base + "/chat/completions",
                                       json=payload, headers=headers)
            response.raise_for_status()
            body = response.json()
            content = body["choices"][0]["message"].get("content") or ""
            if not content.strip():
                raise ValueError("模型返回空内容（可能全部 token 用于思考）")
            return content
        except (httpx.HTTPError, KeyError, ValueError) as error:
            last = error
            if attempt < retries:
                time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"调用失败：{type(last).__name__}: {last}")


def _extract_json(text: str) -> dict:
    """从模型输出里取 JSON 对象；取不到就报错（不静默）。"""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"模型未返回 JSON：{text[:200]}")
    return json.loads(text[start:end + 1])


def review_report(report: dict, *, retries: int = 2) -> dict:
    prompt = (
        "这是一份刚生成的旅行攻略（报告的自评状态为 "
        f"{report['assessment']}）。请按用户视角评审：\n\n"
        + report["text"][:8000])
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            raw = _chat([
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": prompt},
            ])
            parsed = _extract_json(raw)
            scores = parsed.get("scores") or {}
            missing = [key for key in RUBRIC if key not in scores]
            if missing:
                raise ValueError(f"评分缺维度：{missing}")
            parsed["thread_id"] = report["thread_id"]
            parsed["assessment"] = report["assessment"]
            return parsed
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as error:
            last = error
            if attempt < retries:
                time.sleep(1.5)
    raise RuntimeError(f"评审失败：{type(last).__name__}: {last}")


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    load_dotenv(ROOT / "Agent" / ".env")
    parser = argparse.ArgumentParser(description="报告质量模型评审（用户视角）")
    parser.add_argument("--limit", type=int, default=3)
    args = parser.parse_args(argv)

    reports = load_reports(args.limit)
    if not reports:
        print("没有已保存报告可评审")
        return 1
    results = []
    for report in reports:
        try:
            results.append(review_report(report))
        except Exception as error:  # noqa: BLE001 — 单份失败不吞其余，但必须显性记录
            results.append({"thread_id": report["thread_id"],
                            "assessment": report["assessment"],
                            "error": f"{type(error).__name__}: {error}"})
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "report-review.json").write_text(
        json.dumps({"reports": results}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print("=== 报告质量评审（用户视角）===")
    failures = 0
    for row in results:
        if "error" in row:
            failures += 1
            print(f"ERROR {row['thread_id'][:8]} {row['error']}")
            continue
        scores = row["scores"]
        average = sum(scores.values()) / len(scores)
        issues = row.get("issues") or []
        high = [i for i in issues if i.get("severity") in {"P0", "P1"}]
        print(f"{row['thread_id'][:8]} 均分 {average:.1f} "
              f"({', '.join(f'{k}={v}' for k, v in scores.items())}) "
              f"问题 {len(issues)}（P0/P1 {len(high)}）")
        for issue in high:
            print(f"   [{issue.get('severity')}] {issue.get('quote')} → "
                  f"{issue.get('problem')}")
    print(f"\n明细：{EVIDENCE / 'report-review.json'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":  # pragma: no cover - CLI
    sys.exit(main())
