# -*- coding: utf-8 -*-
"""6 个独立用户画像的真实浏览器体验测试（用户视角，不是脚本单测）。

每个画像：独立测试用户 + 独立 Thread + 真实模型，只给一句开场白和后续
自然说法，**不给任何「你应该怎么测」的元指令**。产出是体验问题清单
（原话 + 截图 + 观察点），由主导者分级，不做通过/失败打分。

用法（CWD=仓库根，三服务已启动）::

    python -m Agent.tests.acceptance.user_personas --only first-time
    python -m Agent.tests.acceptance.user_personas            # 全部 6 个
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

__all__ = ["PERSONAS", "run_persona", "main"]

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "temp" / "live-browser"

#: 画像 → (开场白, 后续轮次, 关注点, 是否走到报告)
PERSONAS: dict[str, dict] = {
    "first-time": {
        "opening": "我想去陕西玩，不知道玩什么",
        "turns": ["我就三四天吧，从西安出发", "有什么非遗是能亲手试试的吗"],
        "focus": "会不会主动引导、一次问清关键条件（几天/从哪出发/偏好）",
        "report": True,
    },
    "family": {
        "opening": "带我爸妈和小孩去西安玩四天，别太累",
        "turns": ["老人走不了太多路，小孩六岁", "住的地方想离景点近一点"],
        "focus": "节奏/体力安排是否合理，是否考虑老人小孩",
        "report": True,
    },
    "verifier": {
        "opening": "西安鼓乐是不是国家级非遗？凭什么这么说",
        "turns": ["那它是什么时候入选的", "你说的这些我在哪能查到"],
        "focus": "会不会编、证据措辞是否可信、被追问时是否改口",
        "report": False,
    },
    "knowledge-only": {
        "opening": "秦腔和京剧有什么区别",
        "turns": ["那秦腔最有名的剧目是哪几出"],
        "focus": "会不会硬推规划卡、是否尊重「只问知识」",
        "report": False,
    },
    "budget": {
        "opening": "两个人去西安玩三天，三千块钱够吗",
        "turns": ["不想住太贵的，能省就省", "那帮我大概排一下"],
        "focus": "是否乱安排高价项目、是否给出有依据的预算解释",
        "report": False,
    },
    "changing-mind": {
        "opening": "我打算在西安玩三天，看看非遗",
        "turns": ["算了，改成去宝鸡吧", "还是回西安吧，就按最开始说的三天"],
        "focus": "状态是否错乱、旧条件（宝鸡/天数）是否残留",
        "report": False,
    },
}


def _persona_fixture():
    from Agent.tests.acceptance.live_browser_journey import (
        _cleanup_user, _create_fixture_user,
    )
    return _create_fixture_user, _cleanup_user


def run_persona(name: str, *, base_url: str, headless: bool = True) -> dict:
    """跑一个画像，返回逐轮记录（不判分）。"""
    from playwright.sync_api import sync_playwright

    from Agent.tests.acceptance.live_browser_scripts import (
        _answer_question_if_any, _send, _shot,
    )

    spec = PERSONAS[name]
    create, cleanup = _persona_fixture()
    fixture = create()
    record: dict = {"persona": name, "focus": spec["focus"],
                    "user_id": fixture["user_id"], "turns": []}
    pw = sync_playwright().start()
    browser = pw.chromium.launch(channel="msedge", headless=headless)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_cookies([{"name": "sessionid", "value": fixture["session_key"],
                          "url": base_url + "/"}])
    page = context.new_page()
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
        for index, text in enumerate([spec["opening"], *spec["turns"]], 1):
            state = _send(page, text, timeout=300.0)
            card = _answer_question_if_any(page)
            # 真实用户：看到"回复继续"就继续，不算异常。
            if ("额度已用完" in (state.get("lastAssistant") or "")
                    or "执行上限" in (state.get("lastAssistant") or "")):
                state = _send(page, "继续", timeout=300.0)
            record["turns"].append({
                "turn": index, "user": text,
                "assistant": (state.get("lastAssistant") or "")[:1200],
                "question_card": bool(card),
                "screenshot": _shot(page, EVIDENCE, f"persona-{name}-{index}"),
            })
        if spec["report"]:
            record["report"] = _try_report(page, name)
        record["final_url"] = page.url
        record["thread_title"] = page.evaluate(
            "() => (document.querySelector('#thread-list .active') || {}).textContent || ''")
    finally:
        try:
            context.close()
            browser.close()
            pw.stop()
        finally:
            cleanup(fixture)
    return record


def _try_report(page, name: str) -> dict:
    """尝试点报告卡生成；任何阻塞都如实记录，不算失败。"""
    from Agent.tests.acceptance.live_browser_scripts import _shot

    result: dict = {"attempted": True}
    try:
        button = page.query_selector(".c71-report-card button, [data-report-action]")
        if button is None:
            result["skipped"] = "没有报告卡（未进入可交付状态）"
            return result
        button.click()
        page.wait_for_function(
            "() => { const t = document.body.innerText;"
            " return t.includes('查看攻略') || t.includes('下载')"
            " || t.includes('待落实') || t.includes('不足')"
            " || t.includes('未完成保存') || t.includes('额度已用完')"
            " || t.includes('执行上限'); }",
            timeout=600000)
        body = page.inner_text("body")
        if "查看攻略" in body or "下载" in body:
            result["state"] = "saved"
        elif "额度已用完" in body or "执行上限" in body:
            result["state"] = "budget_exhausted"
        else:
            result["state"] = "blocked"
        result["text"] = page.inner_text(".c71-report-card")[:800]
    except Exception as error:  # noqa: BLE001 — 体验测试记录而非抛出
        result["error"] = f"{type(error).__name__}: {error}"
    result["screenshot"] = _shot(page, EVIDENCE, f"persona-{name}-report")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="6 个用户画像的真实体验测试")
    parser.add_argument("--only", choices=sorted(PERSONAS), default=None)
    parser.add_argument("--base-url", default="http://127.0.0.1")
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args(argv)
    names = [args.only] if args.only else list(PERSONAS)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    output = []
    for name in names:
        print(f"=== 画像 {name}（{PERSONAS[name]['focus']}）===")
        record = run_persona(name, base_url=args.base_url, headless=not args.headed)
        output.append(record)
        for turn in record["turns"]:
            flag = "【弹卡】" if turn["question_card"] else ""
            print(f"  第{turn['turn']}轮 {flag}用户：{turn['user']}")
            print(f"        助手：{turn['assistant'][:220]}")
        if "report" in record:
            print(f"  报告：{json.dumps(record['report'], ensure_ascii=False)[:300]}")
    # 按画像分文件，避免多次单跑互相覆盖（6 个画像分 6 次跑时尤其明显）。
    suffix = "-".join(names) if len(names) <= 3 else "all"
    target = EVIDENCE / f"user-personas-{suffix}.json"
    merged = EVIDENCE / "user-personas.json"
    existing = []
    if merged.exists():
        try:
            existing = [row for row in json.loads(merged.read_text(encoding="utf-8"))
                        if row.get("persona") not in {r["persona"] for r in output}]
        except (ValueError, TypeError):
            existing = []
    target.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    merged.write_text(json.dumps(existing + output, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    print(f"\n明细：{target}")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    sys.exit(main())
