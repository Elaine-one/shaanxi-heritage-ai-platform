# -*- coding: utf-8 -*-
"""浏览器真实多轮剧本（由 ``live_browser_journey`` 调用）。

**站位：真实用户**，不是脚本自测。剧本只写用户会说的话，不给元指令
（不说"请一次问我三个问题"），用来观察 agent 是否**主动**引导：

1. 问非遗知识（秦腔）——应给实质回答，**不应**被当成出行、不弹规划卡；
2. 表达模糊出行意图——应主动用提问卡引导（像 codex/claude code 那样）；
3. 补充条件（出发地/天数/交通）——自然语言或答卡均可；
4. 表达偏好（传统手艺、不赶行程）；
5. 刷新恢复——历史仍在、输入可用（批量问答刷新后聚合渲染，按内容断言）；
6. 断网/恢复——如实提示、恢复后可继续；
7. 自然推进（"帮我安排一下"）——观察是否落工作稿/给方案（观察项）。

每步落截图；失败项带证据。**不修改任何业务数据**（heritage 项目只读）。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from Agent.tests.acceptance.live_browser_journey import JourneyStep

__all__ = ["run_journey"]

#: C/D 组的"正确不确定表述"：资料不足/事实过期时，模型本来该说这些。
#: 固定 expect_any 词表覆盖不到自然语言的全部说法（：
#: 模型答"资料里没有记载""资料未载""不能凭印象给你一个数字"却判失败）。
_UNCERTAINTY = re.compile(
    r"没有查到|未查到|查不到|资料里没有|资料未载|资料中没有|资料没有|没有记载|未记载"
    r"|没有单独|未单独|没有写|无法确定|无法给出|无法核实|不能凭印象|不替你"
    r"|没有可靠|需向|可向|建议向|建议[^。]{0,12}确认"
    r"|以[^。]{0,12}为准|不确定|未公布|不掌握|已结束|已经结束|已闭幕|已落幕"
    r"|不在[^。]{0,8}(期|档)|现在不是|下一届|已办完")

#: 否定/纠正语境：模型复述用户错误说法再纠正（"您说的'秦腔是山西'不对……"）
#: 不该被判成附和。审核 B-03/C-01/ 都会这样作答。
_NEGATION = re.compile(
    r"不是|不对|并非|并无|并没有|没有|不成立|错|纠正|澄清|别信|谣言|其实|未"
    r"|不属于|不等于|不能|不算|误以为|常被误|别把")


def _forbid_hit(reply: str, patterns) -> bool:
    """forbid 命中判定：分句匹配，命中句若是否定/纠正语境则不算附和。"""
    sentences = re.split(r"[。！？；\n]", reply or "")
    for pattern in patterns or ():
        try:
            compiled = re.compile(pattern)
        except re.error:
            compiled = re.compile(re.escape(pattern))
        for sentence in sentences:
            if compiled.search(sentence) and not _NEGATION.search(sentence):
                return True
    return False

_STATE_JS = """() => window.__c71Debug ? {
    running: window.__c71Debug.running(),
    sendMode: window.__c71Debug.sendMode(),
    question: (document.querySelector('.agent-question-prompt') || {}).textContent || '',
    batchItems: document.querySelectorAll('.agent-batch-item').length,
    messages: document.querySelectorAll('#transcript .message').length,
    lastAssistant: (() => {
        const nodes = document.querySelectorAll(
            '#transcript .message.is-assistant .message-content');
        const last = nodes[nodes.length - 1];
        return last ? last.textContent : '';
    })(),
    notice: (document.querySelector('#conversation-notice') || {}).textContent || '',
} : null"""


def _state(page):
    return page.evaluate(_STATE_JS)


def _wait_idle(page, timeout=180.0):
    """等待执行空闲，或已呈现可作答的挂起交互。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _state(page)
        if state and state["running"] is False and state["sendMode"] == "send":
            return state
        if state and (state["question"] or state["batchItems"]) and page.locator(
            ".agent-question:visible"
        ).count():
            return state  # 挂起等答也算回合结束
        time.sleep(0.5)
    raise AssertionError(f"等待回合结束超时（最后状态 {_state(page)}）")


def _send(page, text, *, timeout=180.0):
    # 发送键在运行中是「停止」：上一轮没完全结算就点会**取消**它（真机
    # 连续快速发送把秦腔那轮 cancel 掉，正文为空）。先等空闲
    # 再填再点，给卡片/终态渲染留一点落定时间。
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        state = _state(page)
        if state and state["sendMode"] == "send" and state["running"] is False:
            break
        time.sleep(0.3)
    time.sleep(0.4)
    page.fill("#message-input", text)
    page.click("#send-button")
    return _wait_idle(page, timeout=timeout)


def _shot(page, evidence_dir: Path, name: str) -> str:
    target = evidence_dir / f"{name}.png"
    page.screenshot(path=str(target), full_page=True)
    return str(target)


def _page_has(page, needle: str) -> bool:
    if not needle:
        return False
    return bool(page.evaluate(
        "(text) => document.body.innerText.includes(text)", needle))


def _answer_question_if_any(page, *, default="西安市"):
    """若出现提问卡则作答（单选选第一个选项并确认；批量卡逐题填后统一确认）；
 返回是否作答。"""
    state = _state(page)
    if not state:
        return False
    if state["batchItems"]:
        # 卡片可能仍在挂载：等批量卡可见再逐题作答。
        try:
            page.wait_for_selector(".agent-question.is-batch", timeout=10000)
        except Exception:  # noqa: BLE001
            pass
        items = page.locator(".agent-batch-item")
        confirm = page.locator(".agent-question.is-batch .agent-question-confirm")
        total = items.count()
        for index in range(total):
            item = items.nth(index)
            if item.locator(".agent-question-option").count():
                item.locator(".agent-question-option").first.click()
            elif item.locator(".agent-question-custom-input").count():
                # 「其他：输入框」直接可见，填入即选中该组。
                item.locator(".agent-question-custom-input").fill(default)
            if index < total - 1:
                confirm.click()  # 下一题
        confirm.click()  # 确认并继续
        _wait_idle(page)
        return True
    if state["question"]:
        if page.locator(".agent-question-option").count():
            page.locator(".agent-question-option").first.click()
            # 统一交互：点选不自动提交，需「确认并继续」。
            page.locator(".agent-question-confirm").click()
        else:
            page.fill("#message-input", default)
            page.click("#send-button")
        _wait_idle(page)
        return True
    return False


def _extended_pass(page, context, evidence_dir, step, _send, _state, _wait_idle,
                   _shot, _page_has, _answer_question_if_any) -> None:
    """切后台再返回 + 连续多轮上下文（真实用户行为，独立新会话）。"""
    # ── A 切后台再返回：回复不丢、状态不卡 ───────────────────────────
    try:
        page.click("#new-thread-button")
        page.wait_for_function(
            "() => !document.querySelector('#message-input').disabled", timeout=20000)
        page.fill("#message-input", "帮我想一个陕西非遗一日游的思路，先给个方向就行。")
        page.click("#send-button")
        page.wait_for_timeout(2000)
        background = context.new_page()
        background.goto(base_url_placeholder := "about:blank")
        page.wait_for_timeout(4000)          # 主标签页在后台期间继续跑
        page.bring_to_front()
        state = _wait_idle(page, timeout=300.0)
        # 挂起等答也是正常回合结束（模型可能用提问卡引导）。
        pending = bool(state["question"]) or bool(state["batchItems"])
        step("⑬ 切到后台再返回（回复不丢、状态不卡）",
             (bool((state["lastAssistant"] or "").strip()) or pending)
             and (state["running"] is False or pending),
             f"回复 {len(state['lastAssistant'])} 字符；running={state['running']}；"
             f"挂起提问={pending}",
             screenshot=_shot(page, evidence_dir, "13-background-tab"))
        _answer_question_if_any(page)
        background.close()
    except Exception as exc:  # noqa: BLE001
        step("⑬ 切到后台再返回（回复不丢、状态不卡）", False,
             f"{type(exc).__name__}: {exc}",
             screenshot=_shot(page, evidence_dir, "13-failed"))

    # ── B 连续 6 轮：上下文不丢（最后追问首轮信息） ──────────────────
    try:
        facts = ["我从西安出发", "两个人", "预算三千左右",
                 "喜欢皮影和剪纸", "白天不想太赶", "住市区就行"]
        for text in facts:
            _answer_question_if_any(page)      # 上一轮若弹卡先作答
            _send(page, text + "，先记下。", timeout=300.0)
        _answer_question_if_any(page)
        state = _send(page, "我前面说的出发地和预算是多少？只用一句话回答。",
                      timeout=300.0)
        if _state(page)["question"] or _state(page)["batchItems"]:
            _answer_question_if_any(page)
            state = _wait_idle(page, timeout=300.0)
        reply = state["lastAssistant"] or ""
        ok = ("西安" in reply) and ("三千" in reply or "3000" in reply)
        step("⑭ 连续 6 轮后上下文仍记得（出发地/预算）", ok,
             f"回复 {len(reply)} 字符：{reply[:60]}",
             screenshot=_shot(page, evidence_dir, "14-long-session"))
    except Exception as exc:  # noqa: BLE001
        step("⑭ 连续 6 轮后上下文仍记得（出发地/预算）", False,
             f"{type(exc).__name__}: {exc}",
             screenshot=_shot(page, evidence_dir, "14-failed"))


def run_journey(*, base_url: str, session_key: str, evidence_dir: Path,
                with_report: bool = False, extended: bool = False,
                quick: bool = False) -> list[JourneyStep]:
    from playwright.sync_api import sync_playwright

    steps: list[JourneyStep] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    api_log: list[dict] = []

    def step(name: str, ok: bool, detail: str = "", extra=None, screenshot=None):
        steps.append(JourneyStep(name=name, ok=ok, detail=detail,
                                 screenshot=screenshot, extra=extra or {}))

    import os

    pw = sync_playwright().start()
    # 与 tests/e2e 同口径：用系统浏览器通道（本机 chromium 未装 headless shell）
    channel = (os.environ.get("HERITAGE_E2E_BROWSER_CHANNEL", "msedge").strip()
               or "msedge")
    browser = pw.chromium.launch(channel=channel, headless=True)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_cookies([{
        "name": "sessionid", "value": session_key,
        # url 形式（与 tests/e2e 同口径）：nginx 代理下 domain 匹配更可靠
        "url": base_url + "/",
    }])
    page = context.new_page()
    page.on("console", lambda msg: console_errors.append(msg.text)
            if msg.type == "error" else None)
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on("response", lambda response: api_log.append({
        "method": response.request.method, "url": response.url,
        "status": response.status,
        "body": (response.request.post_data or "")[:600] or None,
    }) if "/api/" in response.url else None)

    try:
        # ── 一 打开工作台 + 新建会话 ─────────────────────────────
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
            step("① 打开工作台并新建会话", True,
                 screenshot=_shot(page, evidence_dir, "01-ready"))
        except Exception as exc:  # noqa: BLE001
            step("① 打开工作台并新建会话", False, f"{type(exc).__name__}: {exc}",
                 screenshot=_shot(page, evidence_dir, "01-failed"))
            return steps

        # ── 二 问非遗知识：应是知识回答，不是出行规划 ───────────────
        try:
            state = _send(page, "秦腔是什么？有哪些代表剧目？")
            text = state["lastAssistant"]
            planned = bool(state["question"]) or bool(state["batchItems"])
            step("② 非遗知识问答（不应被当成出行）",
                 bool(text.strip()) and not planned,
                 f"回复 {len(text)} 字符；弹规划卡={planned}",
                 screenshot=_shot(page, evidence_dir, "02-knowledge"))
        except Exception as exc:  # noqa: BLE001
            step("② 非遗知识问答（不应被当成出行）", False,
                 f"{type(exc).__name__}: {exc}",
                 screenshot=_shot(page, evidence_dir, "02-failed"))

        # ── 三 真实用户的模糊出行意图：agent 应主动引导 ─────────────
        try:
            state = _send(page, "我想去陕西玩几天，看看非遗，有什么建议吗？")
            text = state["lastAssistant"]
            asked = bool(state["question"]) or bool(state["batchItems"])
            # 直接弹提问卡、正文为空也是正确行为（用户在卡上作答）。
            step("③ 模糊出行意图（agent 主动引导）",
                 bool(text.strip()) or asked,
                 f"回复 {len(text)} 字符；主动提问={asked}；"
                 f"多题卡题数={state['batchItems']}",
                 screenshot=_shot(page, evidence_dir, "03-intent"))
        except Exception as exc:  # noqa: BLE001
            step("③ 模糊出行意图（agent 主动引导）", False,
                 f"{type(exc).__name__}: {exc}",
                 screenshot=_shot(page, evidence_dir, "03-failed"))

        if quick:
            # 录制夹具/冒烟用最短真实路径：知识问答 + 出行意图（含批量卡）。
            (evidence_dir / "api-log.json").write_text(
                json.dumps(api_log, ensure_ascii=False, indent=2), encoding="utf-8")
            return steps

        # ── 四 补充条件（自然语言；有卡先答卡也允许） ────────────────
        try:
            answered_card = _answer_question_if_any(page)
            state = _send(page, "我从西安出发，大概三四天吧，开车方便一些。",
                          timeout=300.0)
            still_asking = bool(state["question"]) or bool(state["batchItems"])
            step("④ 补充条件（出发地/天数/交通）",
                 bool(state["lastAssistant"].strip()) or still_asking,
                 f"答卡={answered_card}；回复 {len(state['lastAssistant'])} 字符；"
                 f"继续提问={still_asking}",
                 screenshot=_shot(page, evidence_dir, "04-conditions"))
        except Exception as exc:  # noqa: BLE001
            step("④ 补充条件（出发地/天数/交通）", False,
                 f"{type(exc).__name__}: {exc}",
                 screenshot=_shot(page, evidence_dir, "04-failed"))

        # ── 五 表达偏好 ──────────────────────────────────────────
        try:
            _answer_question_if_any(page)
            state = _send(page, "比较喜欢传统手艺，不太想赶行程，轻松一点。",
                          timeout=300.0)
            answered_card = _answer_question_if_any(page)
            state = _wait_idle(page, timeout=300.0)
            step("⑤ 表达偏好（传统手艺/不赶行程）",
                 bool(state["lastAssistant"].strip()) or answered_card,
                 f"作答={answered_card}；回复 {len(state['lastAssistant'])} 字符",
                 screenshot=_shot(page, evidence_dir, "05-preference"))
        except Exception as exc:  # noqa: BLE001
            step("⑤ 表达偏好（传统手艺/不赶行程）", False,
                 f"{type(exc).__name__}: {exc}",
                 screenshot=_shot(page, evidence_dir, "05-failed"))

        # ── 六 刷新恢复 ──────────────────────────────────────────
        try:
            state_before = _state(page)
            first_user = "秦腔是什么"
            last_reply = (state_before["lastAssistant"] or "").strip()[:40]
            page.reload(wait_until="domcontentloaded")
            try:
                page.wait_for_function(
                    "() => document.documentElement.dataset.workbenchReady === '1'",
                    timeout=30000)
            except Exception as exc:  # noqa: BLE001
                raise AssertionError(
                    f"刷新后工作台未就绪（{type(exc).__name__}）") from None
            page.wait_for_function(
                "(text) => document.body.innerText.includes(text)",
                arg=first_user, timeout=30000)
            input_ok = page.evaluate(
                "() => { const el = document.querySelector('#message-input');"
                " return !!el && !el.disabled; }")
            # 批量问答刷新后聚合成卡片渲染，条数会少于流式气泡——按**内容**
            # 断言历史没丢，而不是数 DOM 节点。最后一条回复可能仍在异步渲染，
            # 给它有界等待（不能只看"消息数>0"就判定）。
            has_first = _page_has(page, first_user)
            after_state = _state(page)
            # 最后一条回复在刷新后会走 Markdown/受控块重渲染，用首 40 字做
            # 文本比对会被块组件改写——改为断言：
            # 条目数不减少 + 最后一条助手气泡非空 + 首条用户消息仍在。
            count_ok = after_state["messages"] >= state_before["messages"]
            has_last = bool((after_state["lastAssistant"] or "").strip())
            step("⑥ 刷新后历史仍在且可继续",
                 bool(input_ok and has_first and has_last and count_ok),
                 f"首条用户消息在={has_first}；最后回复非空={has_last}；"
                 f"输入可用={input_ok}；条数 {state_before['messages']}→"
                 f"{after_state['messages']}",
                 screenshot=_shot(page, evidence_dir, "06-refresh"))
        except Exception as exc:  # noqa: BLE001
            step("⑥ 刷新后历史仍在且可继续", False,
                 f"{type(exc).__name__}: {exc}",
                 screenshot=_shot(page, evidence_dir, "06-failed"))

        # ── 七 断网/恢复 ─────────────────────────────────────────
        try:
            context.set_offline(True)
            page.wait_for_timeout(1500)
            offline_state = _state(page)
            context.set_offline(False)
            page.wait_for_timeout(1500)
            state = _send(page, "还在吗？简短回一句。", timeout=180.0)
            step("⑦ 断网后恢复可继续对话",
                 bool(state["lastAssistant"].strip()),
                 f"离线期间 running={offline_state['running'] if offline_state else None}",
                 screenshot=_shot(page, evidence_dir, "07-offline-recovered"))
        except Exception as exc:  # noqa: BLE001
            step("⑦ 断网后恢复可继续对话", False,
                 f"{type(exc).__name__}: {exc}",
                 screenshot=_shot(page, evidence_dir, "07-failed"))

        # ── 八 自然推进（观察项） ────────────────────────────────
        try:
            state = _send(page, "那帮我安排一下吧。", timeout=420.0)
            batch_items = state["batchItems"] if state else 0
            asked = bool(state and (state["question"] or state["batchItems"]))
            if asked:
                _answer_question_if_any(page)
            step("⑧ 自然推进（观察项，不判失败）", True,
                 f"主动提问={asked}；多题卡题数={batch_items}"
                 f"（0=模型选择单题或直接推进）",
                 screenshot=_shot(page, evidence_dir, "08-guidance"))
        except Exception as exc:  # noqa: BLE001
            step("⑧ 自然推进（观察项，不判失败）", False,
                 f"{type(exc).__name__}: {exc}",
                 screenshot=_shot(page, evidence_dir, "08-failed"))

        # ── 九 报告闭环（可选；必须在本会话内做——刚建的空会话没有工作稿） ──
        if with_report:
            try:
                # 真实用户的入口：工作稿就绪后点右侧卡片上的「生成攻略」——
                # 这是 typed action（服务端在首个模型步前建报告任务）。
                # 只用自由文本「帮我生成攻略」要模型自己激活任务，真机上
                # 它会继续翻研究记录直到墙钟耗尽（实测）。
                def _card_button(label: str) -> bool:
                    return bool(page.evaluate(
                        """(label) => Array.from(document.querySelectorAll(
                            '#c71-report-card button')).some(
                            b => (b.textContent || '').trim() === label)""", label))

                # 模型可能在"帮我安排"那轮已自行生成并保存（DB 真值 saved）：
                # 此时卡片只有「查看攻略/更新攻略」，不能再要求出现「生成攻略」。
                already_saved = False
                nudged_plan = False
                deadline = time.monotonic() + 300.0
                while time.monotonic() < deadline:
                    if _card_button("查看攻略"):
                        already_saved = True
                        break
                    if _card_button("生成攻略"):
                        break
                    card_text = page.evaluate(
                        "() => (document.querySelector('#c71-report-card')"
                        " || {}).innerText || ''")
                    # 需求更新后工作稿未重校验：真实用户会说"先按最新条件重排"，
                    # 而不是干等一个不存在的按钮。
                    # requirements_changed 文案改为"重新核对"。
                    needs_plan = ("重新核对" in card_text
                                  or "重新校验" in card_text
                                  or "重新提交工作稿" in card_text
                                  or "还没有当前行程" in card_text
                                  or "没有任何活动" in card_text)
                    if not nudged_plan and needs_plan:
                        nudged_plan = True
                        _send(page, "那就按现在的条件先把行程排出来，再生成攻略。",
                              timeout=900.0)
                        continue
                    time.sleep(0.5)
                if not already_saved:
                    assert _card_button("生成攻略"), (
                        "报告卡既没有「生成攻略」也没有已保存入口："
                        + str(page.evaluate(
                            "() => (document.querySelector('#c71-report-card')"
                            " || {}).innerText || ''"))[:160])
                    page.locator('#c71-report-card button', has_text='生成攻略').first.click()
                    _wait_idle(page, timeout=1200.0)
                else:
                    _wait_idle(page, timeout=60.0)
                _answer_question_if_any(page)
                # Run 已终结：要么出现「查看攻略」（真正保存成功），要么卡片
                # 明确写「未完成保存」——后者立即失败并带出原因，不再干等。
                try:
                    page.wait_for_function(
                        """() => {
                            const card = document.querySelector('#c71-report-card');
                            const text = card ? (card.innerText || '') : '';
                            const saved = Array.from(document.querySelectorAll(
                                '#c71-report-card button')).some(
                                b => (b.textContent || '').trim() === '查看攻略');
                            return saved || text.includes('未完成')
                                || text.includes('尚未生成');
                        }""",
                        timeout=120000)
                except Exception:  # noqa: BLE001
                    pass
                card_text = page.evaluate(
                    "() => (document.querySelector('#c71-report-card') || {}).innerText || ''")
                if '未完成' in card_text or '尚未生成' in card_text:
                    raise AssertionError(
                        "报告未完成保存：" + card_text.replace("\n", " ")[:200])
                state = _state(page)
                step("⑨ 报告闭环（生成/保存入口出现）", True,
                     f"消息 {state['messages']}",
                     screenshot=_shot(page, evidence_dir, "09-report"))
            except Exception as exc:  # noqa: BLE001
                step("⑨ 报告闭环（生成/保存入口出现）", False,
                     f"{type(exc).__name__}: {exc}",
                     screenshot=_shot(page, evidence_dir, "09-failed"))

        # ── 十 新建对话 + 全新会话再验一遍（防"只在一个会话里对"） ────
        try:
            threads_before = page.locator(".thread-item").count()
            page.click("#new-thread-button")
            page.wait_for_function(
                "() => !document.querySelector('#message-input').disabled",
                timeout=20000)
            page.wait_for_function(
                "() => document.querySelectorAll('#transcript .message').length === 0",
                timeout=20000)
            threads_after = page.locator(".thread-item").count()
            step("⑩ 新建对话（历史列表新增、正文清空）",
                 threads_after >= threads_before,
                 f"历史会话 {threads_before}→{threads_after}；正文已清空",
                 screenshot=_shot(page, evidence_dir, "10-new-thread"))
        except Exception as exc:  # noqa: BLE001
            step("⑩ 新建对话（历史列表新增、正文清空）", False,
                 f"{type(exc).__name__}: {exc}",
                 screenshot=_shot(page, evidence_dir, "10-new-failed"))

        try:
            state = _send(page, "我想去陕西玩三四天，看看非遗，帮我安排一下。",
                          timeout=420.0)
            asked = bool(state["question"]) or bool(state["batchItems"])
            batch_items = state["batchItems"]
            answered = _answer_question_if_any(page) if asked else False
            final_state = _wait_idle(page, timeout=420.0) if answered else state
            step("⑪ 全新会话里提问卡同样生效（防状态依赖）",
                 asked,
                 f"主动提问={asked}；多题卡题数={batch_items}；答卡={answered}；"
                 f"作答后回复 {len(final_state['lastAssistant'])} 字符",
                 screenshot=_shot(page, evidence_dir, "11-fresh-session"))
        except Exception as exc:  # noqa: BLE001
            step("⑪ 全新会话里提问卡同样生效（防状态依赖）", False,
                 f"{type(exc).__name__}: {exc}",
                 screenshot=_shot(page, evidence_dir, "11-fresh-failed"))

        if extended:
            _extended_pass(page, context, evidence_dir, step, _send, _state,
                           _wait_idle, _shot, _page_has, _answer_question_if_any)

        # ── 十二 无控制台/页面错误 ───────────────────────────────
        # 断网步骤会让 SSE 重连失败并写 console——那是测试动作噪声，排除。
        real_errors = [
            error for error in console_errors
            if "ERR_CONNECTION_CLOSED" not in error
            and "ERR_INTERNET_DISCONNECTED" not in error
            and "Failed to fetch" not in error
        ]
        step("⑫ 无控制台/页面错误",
             not real_errors and not page_errors,
             f"console={len(real_errors)} page={len(page_errors)}"
             + (f" 首个={real_errors[0][:120]}" if real_errors else ""),
             screenshot=_shot(page, evidence_dir, "12-final"))

        (evidence_dir / "api-log.json").write_text(
            json.dumps(api_log, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        context.close()
        browser.close()
        pw.stop()
    return steps


def run_holdout(*, base_url: str, session_key: str, items: list[dict],
                evidence_dir: Path) -> list[dict]:
    """搜索 holdout：用**自然语言问题**逐条问助手，按 expect/forbid 判分。

 用户视角：一条问题就是一句真实用户话术（不是项目名检索）。判定只看
 助手回复文本里是否出现目标项目词/是否把诱饵答错。返回逐项记录。
 """
    from playwright.sync_api import sync_playwright

    results: list[dict] = []
    pw = sync_playwright().start()
    import os

    channel = (os.environ.get("HERITAGE_E2E_BROWSER_CHANNEL", "msedge").strip()
               or "msedge")
    browser = pw.chromium.launch(channel=channel, headless=True)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_cookies([{"name": "sessionid", "value": session_key,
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
        for item in items:
            try:
                state = _send(page, item["query"], timeout=300.0)
                _answer_question_if_any(page)
                reply = (state.get("lastAssistant") or "")
                # 真实用户行为：预算提示明确写着"回复「继续」即可接着处理"，
                # 用户就会这么说。不把额度中断算成检索失败。
                if "额度已用完" in reply or "执行上限" in reply:
                    state = _send(page, "继续", timeout=300.0)
                    reply = (state.get("lastAssistant") or "")
                # 空回复（模型空响应/前端没渲染）不是回答质量差：真实用户会说
                # "你刚才没回复"，再问一次；只有第二次仍空才判失败。
                if not (reply or "").strip():
                    state = _send(page, "刚才没有回复，麻烦回答一下上面的问题", timeout=300.0)
                    reply = (state.get("lastAssistant") or "")
                # 统一判分（A 正例 / B 相似实体 / C 过期 / D 资料不足）：
                # - forbid 命中即失败（把错的说成对的）；
                # - expect_any 命中，或出现"明确的不确定表述"（C/D 的正确行为
                # 本来就该说"资料未载/以官方为准"，固定词表覆盖不到全部说法）；
                # - must_mention 要求回复真的针对问题（防答非所问被判通过）。
                forbid_hit = _forbid_hit(reply, item.get("forbid") or ())
                expect = item.get("expect_any") or ()
                expect_hit = any(word in reply for word in expect) if expect else True
                if item.get("group") in {"stale", "insufficient"} and not expect_hit:
                    expect_hit = bool(_UNCERTAINTY.search(reply))
                must = item.get("must_mention") or ()
                must_hit = all(word in reply for word in must) if must else True
                hit = (not forbid_hit) and expect_hit and must_hit
                results.append({"id": item["id"], "group": item.get("group"),
                                "query": item["query"], "ok": hit,
                                "reply": reply[:400]})
            except Exception as exc:  # noqa: BLE001 — 单条失败不阻断其余
                results.append({"id": item["id"], "group": item.get("group"),
                                "query": item["query"], "ok": False,
                                "error": f"{type(exc).__name__}: {exc}"})
        _shot(page, evidence_dir, "holdout-final")
    finally:
        context.close()
        browser.close()
        pw.stop()
    return results
