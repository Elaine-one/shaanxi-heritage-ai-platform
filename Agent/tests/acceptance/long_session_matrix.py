# -*- coding: utf-8 -*-
"""50 轮真实用户测试（10 个会话 × 5 轮，天数随机 5–14）。

目的不是打分，而是**自己当用户把系统跑出问题**并留下证据：

- 每轮记录助手原话、是否弹卡、耗时；
- 每个会话结束后从 MySQL 汇总该 Thread 的真实指标：Run 数、工具调用总数与
  分布、token 总消耗、是否额度耗尽、工作稿是否就绪、报告是否保存；
- 参数随机但可复现（固定种子）：天数 5–14、出发地/人数/交通/预算/偏好。

用法（CWD=仓库根，三服务已启动）::

    python -m Agent.tests.acceptance.long_session_matrix            # 全部 10 个会话
    python -m Agent.tests.acceptance.long_session_matrix --only 3   # 前 3 个
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from pathlib import Path

__all__ = ["build_scenarios", "run_scenario", "main"]

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "temp" / "live-browser"

ORIGINS = ["西安", "延安", "宝鸡", "咸阳", "渭南", "汉中", "榆林", "安康"]
MODES = ["自驾", "高铁+当地打车", "自驾"]
BUDGETS = ["5000", "8000", "12000", "15000", "20000"]
PACES = ["轻松一点", "劳逸结合", "想尽量多看"]
TOPICS = ["秦腔、皮影", "社火、年画", "民歌、腰鼓", "手工技艺", "非遗美食", "随你推荐"]


def build_scenarios(count: int = 10, seed: int = 20261102) -> list[dict]:
    rng = random.Random(seed)
    scenarios = []
    for index in range(count):
        days = rng.randint(5, 14)
        origin = rng.choice(ORIGINS)
        party = rng.randint(1, 5)
        mode = rng.choice(MODES)
        budget = rng.choice(BUDGETS)
        pace = rng.choice(PACES)
        topic = rng.choice(TOPICS)
        scenarios.append({
            "id": f"S{index + 1:02d}",
            "days": days, "origin": origin, "party": party, "mode": mode,
            "budget": budget, "pace": pace, "topic": topic,
            # 前 3 个会话要求生成攻略（其余不生成，覆盖“只规划不交付”路径）
            "report": index < 3,
            "opening": (f"我从{origin}出发，计划玩 {days} 天，{party} 个人，"
                        f"{mode}，预算 {budget} 元左右，{pace}，想看{topic}，帮我安排一下"),
        })
    return scenarios


def _db_metrics(thread_id: str) -> dict:
    """从 MySQL 汇总该 Thread 的真实执行指标（只读）。"""
    import pymysql
    from dotenv import load_dotenv

    load_dotenv(ROOT / "Agent" / ".env")
    conn = pymysql.connect(
        host=os.environ["AGENT_DB_HOST"],
        port=int(os.environ.get("AGENT_DB_PORT", "3306")),
        user=os.environ["AGENT_DB_USER"],
        password=os.environ["AGENT_DB_PASSWORD"],
        database=os.environ["AGENT_DB_NAME"], charset="utf8mb4")
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT run_id, status, error_code FROM runs
                           WHERE thread_id=%s ORDER BY created_at""", (thread_id,))
            runs = cur.fetchall()
            tokens = 0
            tools: dict[str, int] = {}
            exhausted = False
            for run_id, status, code in runs:
                cur.execute("""SELECT payload FROM runtime_events
                               WHERE run_id=%s AND type='model_usage'
                                 AND payload LIKE '%%settled%%'""", (run_id,))
                for (payload,) in cur.fetchall():
                    try:
                        tokens += int(json.loads(payload).get("actual_tokens") or 0)
                    except Exception:
                        pass
                cur.execute("""SELECT payload FROM runtime_events
                               WHERE run_id=%s AND type='tool_call'""", (run_id,))
                for (payload,) in cur.fetchall():
                    try:
                        name = json.loads(payload).get("name") or "?"
                        tools[name] = tools.get(name, 0) + 1
                    except Exception:
                        pass
                cur.execute("""SELECT payload FROM runtime_events
                               WHERE run_id=%s AND type='content_delta'
                                 AND (payload LIKE '%%额度已用完%%' OR payload LIKE '%%执行上限%%')""", (run_id,))
                if cur.fetchone():
                    exhausted = True
            cur.execute("""SELECT assessment FROM report_operations
                           WHERE thread_id=%s AND status='saved'
                           ORDER BY created_at DESC LIMIT 1""", (thread_id,))
            row = cur.fetchone()
            # 结构化预算判据（审核 2026-11-02 P1）：不能只靠用户可见文案。
            # runs.error_code / report_operations 的 incomplete+budget_exhausted
            # 才是权威终态；content_delta 文案只作兜底。
            cur.execute("""SELECT status, reason_code FROM report_operations
                           WHERE thread_id=%s ORDER BY created_at DESC LIMIT 5""",
                        (thread_id,))
            ops = cur.fetchall()
            structured_exhausted = (
                any(status == "incomplete" and reason == "budget_exhausted"
                    for status, reason in ops)
                or any(code == "RUN_LIMIT_EXCEEDED"
                       for _rid, _status, code, _kind in
                       [(r[0], r[1], r[2], None) for r in runs]))
    finally:
        conn.close()
    return {
        "runs": [{"status": status, "code": code} for _, status, code in runs],
        "tool_calls": sum(tools.values()),
        "tool_mix": dict(sorted(tools.items(), key=lambda kv: -kv[1])[:6]),
        "tokens": tokens,
        "budget_exhausted": exhausted or structured_exhausted,
        "saved_report": row[0] if row else None,
    }


def run_scenario(spec: dict, *, base_url: str) -> dict:
    from playwright.sync_api import sync_playwright

    from Agent.tests.acceptance.live_browser_journey import (
        _cleanup_user, _create_fixture_user,
    )
    from Agent.tests.acceptance.live_browser_scripts import (
        _answer_question_if_any, _send, _shot,
    )

    fixture = _create_fixture_user()
    record: dict = {**spec, "user_id": fixture["user_id"], "turns": []}
    pw = sync_playwright().start()
    browser = pw.chromium.launch(channel="msedge", headless=True)
    context = browser.new_context(viewport={"width": 1600, "height": 1000})
    context.add_cookies([{"name": "sessionid", "value": fixture["session_key"],
                          "url": base_url + "/"}])
    page = context.new_page()
    thread_id = None
    try:
        page.goto(base_url + "/pages/agent-workbench.html",
                  wait_until="domcontentloaded", timeout=30000)
        page.wait_for_function(
            "() => document.documentElement.dataset.workbenchReady === '1'",
            timeout=30000)
        page.click("#new-thread-button")
        page.wait_for_function(
            "() => { const el = document.querySelector('#message-input');"
            " return el && !el.disabled; }", timeout=20000)
        turns = [
            spec["opening"],
            f"第 2 天和第 {max(2, spec['days'] - 1)} 天别排太满，留点休息时间",
            "再多安排一些能亲手体验的非遗项目",
            "预算能不能再省一点，住宿不用太贵",
            "帮我生成攻略，能直接照着走的那种",
        ]
        for index, text in enumerate(turns, 1):
            started = time.time()
            state = _send(page, text, timeout=600.0)
            card = _answer_question_if_any(page)
            reply = (state.get("lastAssistant") or "")
            if "额度已用完" in reply or "执行上限" in reply:
                state = _send(page, "继续", timeout=600.0)
                reply = (state.get("lastAssistant") or "")
            record["turns"].append({
                "turn": index, "user": text,
                "assistant": reply[:900],
                "question_card": bool(card),
                "seconds": round(time.time() - started, 1),
            })
            if thread_id is None:
                thread_id = page.evaluate(
                    "() => (window.__c71Debug?.activeThreadId?.()) || null")
        record["thread_id"] = thread_id
        record["screenshot"] = _shot(page, EVIDENCE, f"matrix-{spec['id']}-final")
        if spec.get("report"):
            record["report"] = _try_report(page, spec["id"])
    finally:
        try:
            context.close()
            browser.close()
            pw.stop()
        finally:
            if thread_id:
                record["db"] = _db_metrics(thread_id)
            _cleanup_user(fixture)
    return record


def _try_report(page, scenario_id: str) -> dict:
    from Agent.tests.acceptance.live_browser_scripts import _shot

    result: dict = {"attempted": True}
    try:
        button = page.query_selector(".c71-report-card button, [data-report-action]")
        if button is None:
            result["skipped"] = "没有报告卡"
            return result
        button.click()
        page.wait_for_function(
            "() => { const t = document.body.innerText;"
            " return t.includes('查看攻略') || t.includes('下载')"
            " || t.includes('未完成保存') || t.includes('额度已用完')"
            " || t.includes('执行上限')"
            " || t.includes('待落实') || t.includes('不足'); }", timeout=900000)
        body = page.inner_text("body")
        # 以**报告卡当前状态**为准：页面正文里可能同时留有历史的"额度已用完"
        # 提示与最新的"攻略已保存"，按文字包含关系判会两边都命中。
        if "攻略已保存" in body or "查看攻略" in body:
            result["state"] = "saved"
        elif "未完成保存" in body:
            result["state"] = "blocked"
        elif "额度已用完" in body or "执行上限" in body:
            result["state"] = "budget_exhausted"
        else:
            result["state"] = "blocked"
        result["text"] = page.inner_text(".c71-report-card")[:400]
    except Exception as error:  # noqa: BLE001
        result["error"] = f"{type(error).__name__}: {error}"
    result["screenshot"] = _shot(page, EVIDENCE, f"matrix-{scenario_id}-report")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="50 轮真实用户测试")
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--only", type=int, default=None)
    parser.add_argument("--base-url", default="http://127.0.0.1")
    args = parser.parse_args(argv)
    scenarios = build_scenarios(args.count)
    if args.only:
        scenarios = scenarios[:args.only]
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    output = []
    for spec in scenarios:
        print(f"=== {spec['id']} {spec['days']}天 {spec['origin']} "
              f"{spec['party']}人 {spec['mode']} 预算{spec['budget']} ===", flush=True)
        try:
            record = run_scenario(spec, base_url=args.base_url)
        except Exception as error:  # noqa: BLE001 — 单会话失败不中断整批
            print(f"  !! 会话失败：{type(error).__name__}: {error}", flush=True)
            record = {**spec, "error": f"{type(error).__name__}: {error}"}
        output.append(record)
        for turn in record.get("turns") or []:
            flag = "【弹卡】" if turn["question_card"] else ""
            print(f"  第{turn['turn']}轮 {turn['seconds']}s {flag} "
                  f"用户：{turn['user'][:40]}", flush=True)
            print(f"        助手：{turn['assistant'][:200]}", flush=True)
        if "report" in record:
            print(f"  报告：{json.dumps(record['report'], ensure_ascii=False)[:240]}",
                  flush=True)
        if "db" in record:
            db = record["db"]
            print(f"  指标：runs={len(db['runs'])} tools={db['tool_calls']} "
                  f"tokens={db['tokens']} 额度耗尽={db['budget_exhausted']} "
                  f"报告={db['saved_report']} mix={db['tool_mix']}", flush=True)
        target = EVIDENCE / "long-session-matrix.json"
        target.write_text(json.dumps(output, ensure_ascii=False, indent=2),
                          encoding="utf-8")
    print(f"\n明细：{EVIDENCE / 'long-session-matrix.json'}")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    sys.exit(main())
