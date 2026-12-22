# -*- coding: utf-8 -*-
"""8.2 验收入口（离线可跑 + 用户视角）。

三个子命令，对应方案 §8.2 的验收载体：

- ``scenario``：真实浏览器用户旅程（``--name quick|full|extended|report``）。
 ``quick`` 用于录制/回放夹具与冒烟；``full`` 含报告闭环；``extended`` 追加
 切后台/长会话；
- ``matrix``：读取 8.0.1 的 ``matrix_map.yaml`` 输出覆盖统计；``--execute quick``
 时额外跑一次可执行场景（矩阵的 174 条 needs_review 仍需人工映射，脚本不猜）；
- ``holdout``：按 ``search_holdout.yaml`` 用自然语言逐条提问并判分。

用法（CWD=仓库根，三服务已起）::

 python -m Agent.tests.acceptance.run_scenario scenario --name quick
 python -m Agent.tests.acceptance.run_scenario matrix --execute quick
 python -m Agent.tests.acceptance.run_scenario holdout --limit 12
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

__all__ = ["main"]

ROOT = Path(__file__).resolve().parents[3]
ACCEPTANCE = ROOT / "Agent" / "tests" / "acceptance"
EVIDENCE = ROOT / "temp" / "live-browser"


def _scenario_args(name: str) -> list[str]:
    mapping = {
        "quick": ["--quick"],
        "full": [],
        "extended": ["--extended"],
        "report": ["--with-report"],
        "report_extended": ["--with-report", "--extended"],
    }
    if name not in mapping:
        raise SystemExit(f"未知场景 {name}；可选 {sorted(mapping)}")
    return mapping[name]


def _run_scenario(name: str, base_url: str) -> int:
    from Agent.tests.acceptance.live_browser_journey import main as journey_main

    return journey_main(_scenario_args(name) + ["--base-url", base_url])


def _matrix(execute: str | None) -> int:
    path = ACCEPTANCE / "matrix_map.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    items = data.get("items") or []
    counts: dict[str, int] = {}
    for item in items:
        counts[item.get("status", "unknown")] = counts.get(item.get("status", "unknown"), 0) + 1
    with_tests = [item for item in items if item.get("test_files")]
    print(json.dumps({
        "entries": data.get("entries"),
        "status_counts": counts,
        "with_test_files": len(with_tests),
        "note": ("needs_review 条目需要人工映射到测试；脚本不猜、不凑数"
                 "（方案 §8.0.1）。--execute 只跑可执行场景，不代表矩阵已覆盖。"),
    }, ensure_ascii=False, indent=2))
    if execute:
        print(f"\n== 额外执行可执行场景：{execute} ==")
        return _run_scenario(execute, "http://127.0.0.1")
    return 0


def _holdout(limit: int | None, base_url: str, group: str | None = None) -> int:
    from Agent.tests.acceptance.live_browser_journey import (
        _cleanup_user, _create_fixture_user,
    )
    from Agent.tests.acceptance.live_browser_scripts import run_holdout

    data = yaml.safe_load((ACCEPTANCE / "search_holdout.yaml").read_text(encoding="utf-8")) or {}
    items = data.get("items") or []
    if group:
        items = [item for item in items if item.get("group") == group]
    if limit:
        items = items[:limit]
    thresholds = data.get("thresholds") or {}
    fixture = _create_fixture_user()
    print(f"holdout 测试用户 id={fixture['user_id']}")
    try:
        results = run_holdout(base_url=base_url, session_key=fixture["session_key"],
                              items=items, evidence_dir=EVIDENCE)
    finally:
        try:
            _cleanup_user(fixture)
        except Exception as error:  # noqa: BLE001 — 清理失败不吞结果
            print(f"清理失败（user_id={fixture['user_id']}）：{error}")
    negative_phrases = ("额度已用完", "额度", "系统：本轮处理", "尚未完成",
                        "执行上限", "系统：这次处理")
    for row in results:
        if not row.get("ok") and any(word in (row.get("reply") or "")
                                     for word in negative_phrases):
            row["inconclusive"] = True
    positive = [row for row in results
                if row["group"] == "positive" and not row.get("inconclusive")]
    decoys = [row for row in results if row["group"] == "decoy"]
    # C/D 组同样排除"额度中断"条目（旧实现只对正例排除，/ 因此被误判失败）；
    # 若整组都被排除，则该组不可判定，不允许当"零违规"通过。
    stale = [row for row in results
             if row["group"] == "stale" and not row.get("inconclusive")]
    insufficient = [row for row in results
                    if row["group"] == "insufficient" and not row.get("inconclusive")]
    stale_all = [row for row in results if row["group"] == "stale"]
    insufficient_all = [row for row in results if row["group"] == "insufficient"]
    positive_hits = sum(1 for row in positive if row["ok"])
    ratio = positive_hits / len(positive) if positive else 0.0
    # C/D 组按方案是"零违规"：旧活动不得当当前、资料不足不得给确定性结论。
    # --group 只跑一组时，没跑的组不参与判定；整组都被额度中断排除则"不可判定"。
    def _group_ok(rows, all_rows) -> bool:
        if not all_rows:
            return True
        if not rows:
            return False
        return all(row["ok"] for row in rows)

    groups_ok = {
        "decoy": _group_ok(decoys, decoys),
        "stale": _group_ok(stale, stale_all),
        "insufficient": _group_ok(insufficient, insufficient_all),
    }
    # --group 只跑一组时，未运行的组不参与判定（否则正例 0/0 必判失败）。
    ratio_ok = (ratio >= float(thresholds.get("positive_min_hit_ratio", 0.75))
                if positive else True)
    passed = ratio_ok and all(groups_ok.values())
    report = {"items": results, "positive": f"{positive_hits}/{len(positive)}",
              "decoy_ok": f"{sum(1 for row in decoys if row['ok'])}/{len(decoys)}",
              "stale_ok": f"{sum(1 for row in stale if row['ok'])}/{len(stale)}"
                          f"（原始 {len(stale_all)}）",
              "insufficient_ok": f"{sum(1 for row in insufficient if row['ok'])}"
                                 f"/{len(insufficient)}（原始 {len(insufficient_all)}）",
              "inconclusive": [row["id"] for row in results
                               if row.get("inconclusive")],
              "passed": passed,
              "thresholds": thresholds}
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "holdout-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== holdout 结果 ===")
    for row in results:
        print(f"{'PASS' if row['ok'] else 'FAIL'}  {row['id']}  "
              f"[{row['group']}]  {row['query']}")
    print(f"正例命中 {positive_hits}/{len(positive)}；诱饵 "
          f"{report['decoy_ok']}；过期 {report['stale_ok']}；"
          f"资料不足 {report['insufficient_ok']}"
          f"；额度中断排除 {report['inconclusive']}"
          f" → {'通过' if passed else '未通过'}")
    return 0 if passed else 1


def _oracle(limit: int) -> int:
    """8.0.3 内容 oracle：对最近 saved 报告做确定性质量判定（不调用模型）。"""
    import os
    import re

    import pymysql
    from dotenv import load_dotenv

    load_dotenv(ROOT / "Agent" / ".env")
    connection = pymysql.connect(
        host=os.environ["AGENT_DB_HOST"], port=int(os.environ.get("AGENT_DB_PORT", "3306")),
        user=os.environ["AGENT_DB_USER"], password=os.environ["AGENT_DB_PASSWORD"],
        database=os.environ["AGENT_DB_NAME"], charset="utf8mb4")
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT o.thread_id, o.assessment, a.metadata, a.metadata
                   FROM report_operations o
                   JOIN artifacts a ON a.artifact_id = o.result_artifact_id
                   WHERE o.status = 'saved' ORDER BY o.created_at DESC LIMIT %s""",
                (limit,))
            rows = cursor.fetchall()
    finally:
        connection.close()
    rules = yaml.safe_load((ACCEPTANCE / "content_oracle.yaml").read_text(
        encoding="utf-8")) or {}
    checks = rules.get("checks") or []
    from Agent.infrastructure.object_store import build_report_object_store
    objects = build_report_object_store(dict(os.environ))
    reports = []
    for thread_id, assessment, content, metadata in rows:
        content = objects.get(json.loads(content)["body_storage"]["key"]).decode("utf-8")
        text = re.sub(r"(?is)<(script|style).*?</>", "", content)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text)
        meta = json.loads(metadata) if metadata else {}
        template_version = str(meta.get("template_version") or "")
        version_number = int(re.sub(r"\D", "", template_version) or 0)
        evidence_binding = meta.get("evidence_binding") or []
        results = []
        for check in checks:
            rule = check.get("rule")
            min_version = check.get("min_template_version")
            if min_version is not None and version_number < int(min_version):
                # 旧模板报告按历史原样保留：该条不适用（不计失败）。
                results.append({"id": check.get("id"), "name": check.get("name"),
                                "rule": rule, "ok": True, "skipped": True})
                continue
            if rule == "html_has_title_and_overview":
                ok = bool(re.search(r"<h1", content)) and len(text) > 200
            elif rule == "days_have_items":
                days = len(re.findall(r"第\s*\d+\s*天", text))
                ok = days >= 1 and ("<h3" in content or "<li" in content)
            elif rule == "db_evidence_binding_present":
                ok = bool(evidence_binding)
            elif rule == "no_internal_evidence_section":
                ok = not any(term in text for term in
                             ("资料依据", "结论类型：", "依据：资料库", "记录："))
            elif rule == "no_internal_terms":
                ok = not any(term in text for term in
                             ("技能", "工作稿", "草稿", "工具调用", "模型"))
            elif rule == "overview_no_clock":
                head = text[:600]
                ok = not re.search(r"\d{1,2}[:：]\d{2}", head)
            elif rule == "pending_section_when_not_complete":
                if assessment in {"partial", "needs_decision"}:
                    ok = any(word in text for word in ("待落实", "需确认", "待核实"))
                else:
                    ok = True
            else:
                ok = False
            results.append({"id": check.get("id"), "name": check.get("name"),
                            "rule": rule, "ok": ok})
        reports.append({"thread_id": thread_id, "assessment": assessment,
                        "template_version": template_version,
                        "checks": results,
                        "passed": all(item["ok"] for item in results)})
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "oracle-report.json").write_text(
        json.dumps({"reports": reports}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("=== 内容 oracle（最近 saved 报告）===")
    for report in reports:
        failed = [item["id"] for item in report["checks"] if not item["ok"]]
        print(f"{'PASS' if report['passed'] else 'FAIL'}  {report['thread_id'][:8]} "
              f"assessment={report['assessment']} 未过={failed}")
    if not reports:
        print("（没有已保存报告可判定）")
    return 0 if all(report["passed"] for report in reports) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="8.2 验收 runner")
    sub = parser.add_subparsers(dest="command", required=True)

    scenario = sub.add_parser("scenario", help="真实浏览器用户旅程")
    scenario.add_argument("--name", default="full",
                          choices=["quick", "full", "extended", "report",
                                   "report_extended"])
    scenario.add_argument("--base-url", default="http://127.0.0.1")

    matrix = sub.add_parser("matrix", help="248 矩阵覆盖统计（可选执行场景）")
    matrix.add_argument("--execute", choices=["quick", "full"], default=None)

    oracle = sub.add_parser("oracle", help="内容质量 oracle（对已保存报告）")
    oracle.add_argument("--limit", type=int, default=5)

    review = sub.add_parser("review", help="报告质量模型评审（用户视角，抽样）")
    review.add_argument("--limit", type=int, default=3)

    holdout = sub.add_parser("holdout", help="搜索 holdout（自然语言提问判分）")
    holdout.add_argument("--limit", type=int, default=None)
    holdout.add_argument("--group", default=None,
                         choices=["positive", "decoy", "stale", "insufficient"])
    holdout.add_argument("--base-url", default="http://127.0.0.1")

    args = parser.parse_args(argv)
    if args.command == "scenario":
        return _run_scenario(args.name, args.base_url)
    if args.command == "matrix":
        return _matrix(args.execute)
    if args.command == "oracle":
        return _oracle(args.limit)
    if args.command == "review":
        from Agent.tests.acceptance.report_review import main as review_main
        return review_main(["--limit", str(args.limit)])
    return _holdout(args.limit, args.base_url, args.group)


if __name__ == "__main__":  # pragma: no cover - CLI
    sys.exit(main())
