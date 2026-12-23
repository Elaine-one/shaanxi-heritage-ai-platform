"""隔离浏览器回归：会话订阅归属、成果操作与规划信息层级，不调用真实模型。"""

import os
from pathlib import Path
from urllib.parse import urlsplit, quote

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("HERITAGE_E2E_BROWSER") != "1", reason="浏览器测试显式 opt-in",
)
FRONTEND = Path(__file__).resolve().parents[3] / "frontend"
ORIGIN = "http://workbench.test"
THREAD = "11111111-1111-4111-8111-111111111111"
NEW = "22222222-2222-4222-8222-222222222222"
TITLE = "关中非遗体验路线"
DOWNLOAD_NAME = "2026-12-05_12-00-00_关中非遗体验路线.html"
RUN = "fixture-run"
QUESTIONS = {
    "interaction_id": "fixture-ask", "prompt": "还有几件事想和你确认",
    "questions": [
        {"id": "origin", "prompt": "你从哪儿出发？", "options": ["西安市", "咸阳市"], "allow_free_text": True},
        {"id": "themes", "prompt": "想体验哪些非遗？", "options": ["现场演出", "手工技艺体验"], "multi_select": True, "allow_free_text": True},
    ],
}


@pytest.fixture
def workbench():
    playwright = pytest.importorskip("playwright.sync_api")
    state = {"run": None, "planning": False, "requests": [], "errors": [], "hold_run": False, "pending": [], "messages": []}
    threads = [{"thread_id": THREAD, "title": TITLE, "updated_at": "2026-12-05T12:00:00+08:00"}]
    readiness = {"ready": True, "missing_labels": [], "summary_lines": [
        "出发地：咸阳市", "行程天数：3", "全程总预算范围：5000–8000 元",
        "主题偏好：演艺演出、手作工艺、美食", "出发日期：2026-12-06（暂按默认安排，可随时调整）",
    ]}
    working = {"working_revision_id": "revision-1", "draft_id": "draft-1", "requirements_version": 1, "days": [
        {"day_index": i, "theme": theme, "items": [
            {"start_time": "09:30", "title": title, "kind": "heritage", "place": {"name": place}},
            {"start_time": "13:00", "title": "午餐与休息", "kind": "rest"},
        ]} for i, theme, title, place in [
            (1, "走近传统表演", "皮影表演与雕刻体验", "华州皮影传习所"),
            (2, "手作与乡土艺术", "农民画体验", "户县农民画博物馆"),
            (3, "古城漫步与返程", "古城参观", "韩城古城"),
        ]
    ], "findings": [
        {"code": "route_unmeasured", "category": "verification", "day_index": 1,
         "message": "第 1 天「咸阳到西安」尚无有效路线测量依据"},
        {"code": "opening_unverified", "category": "verification", "day_index": 2,
         "message": "第 2 天「农民画体验」场馆是否开放尚未核实"},
    ], "delivery": {
        "can_generate_report": True, "state_label": "行程已保存",
        "report_readiness": "complete",
        "issue_counts": {"pending_count": 0, "route_unmeasured_count": 1,
                         "verification_count": 1},
        "advisories": [{"label": "1 段交通路线未测量"}],
    }}

    def respond(route):
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != "workbench.test":
            route.abort()
            return
        state["requests"].append((request.method, url.path, request.post_data_json if request.method == "POST" else None))
        body = None
        if url.path == "/api/auth/csrf/":
            route.fulfill(json={}, headers={"Set-Cookie": "csrftoken=fixture; Path=/; SameSite=Lax"})
            return
        if url.path == "/api/v1/threads":
            if request.method == "POST":
                threads.append({"thread_id": NEW, "title": "新对话"})
                body = threads[-1]
            else:
                body = {"threads": threads}
        elif url.path.endswith("/transcript"):
            body = {"messages": state["messages"] if THREAD in url.path else [], "next_after": None}
        elif url.path.endswith("/runs/active"):
            body = {"run": state["run"] if THREAD in url.path else None}
        elif url.path.endswith("/runs") and request.method == "POST":
            if state.pop("advance_report_source", False):
                working["working_revision_id"] = "revision-2"
                route.fulfill(status=409, json={
                    "code": "PLAN_REVISION_CONFLICT",
                    "message": "行程或出行条件已更新，请刷新规划后再生成攻略。",
                })
                return
            state["run"] = {"run_id": RUN, "run_kind": "conversation", "status": "running"}
            body = state["run"]
        elif url.path == f"/api/v1/runs/{RUN}":
            if state["hold_run"]:
                state["pending"].append(route)
                return
            body = state["run"]
        elif url.path == f"/api/v1/runs/{RUN}/cancel":
            state["run"].update(status="cancelled", pending_interaction=None)
            body = state["run"]
        elif url.path == "/api/v1/planning/bootstrap":
            body = {"drafts": [{"draft_id": "draft-1", "thread_id": THREAD}] if state["planning"] else []}
        elif url.path == "/api/v1/planning/drafts/draft-1":
            body = {"draft_id": "draft-1", "thread_id": THREAD, "version": 1, "status": "ready", "readiness": readiness}
        elif url.path.endswith("/working-plan"):
            body = working
        elif url.path.endswith("/report-operations/latest") and state["planning"]:
            body = state.get("report_operation") or {
                    "operation_id": "fixture-operation", "status": "saved", "report_version": 2,
                    "artifact_id": "artifact-1", "source_revision_id": "revision-1",
                    "content_url": "/api/v1/artifacts/artifact-1/content", "assessment": "ready"}
        elif url.path == "/api/v1/plans":
            body = {"reports": [{"plan_id": "plan-1", "artifact_id": "artifact-1", "summary_available": True,
                "origin_name": "咸阳市", "day_count": 3, "stop_count": 6, "pending_count": 1,
                "created_at": "2026-12-05T12:00:00+08:00", "heritage_names": ["华州皮影", "农民画体验", "韩城古城"],
                "content_url": "/api/v1/artifacts/artifact-1/content"}], "next_cursor": None}
        elif url.path == "/api/v1/artifacts/artifact-1/content":
            headers = {"Content-Disposition": "attachment; filename=\"travel-report.html\"; filename*=UTF-8''" + quote(DOWNLOAD_NAME)} if url.query else {}
            state["download_headers"] = headers
            route.fulfill(content_type="text/html", headers=headers, body="<!doctype html><html lang=zh><title>攻略</title><h1>非遗旅行攻略</h1></html>")
            return
        if body is not None:
            route.fulfill(json=body)
        elif url.path.startswith("/api/"):
            route.fulfill(status=404, json={})
        else:
            asset = FRONTEND / url.path.lstrip("/")
            route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)

    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel=os.environ.get("HERITAGE_E2E_BROWSER_CHANNEL", "msedge"), headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on("pageerror", lambda error: state["errors"].append(str(error)))
        # 附件下载也属于 context 请求，不能只拦截页面导航/子资源。
        page.context.route("**/*", respond)
        page.add_init_script("""
            window.testStreams = [];
            window.EventSource = class {
                static CLOSED = 2;
                constructor(url) {
                    this.url = url; this.readyState = 1; this.listeners = {}; this.seq = 0;
                    testStreams.push(this); setTimeout(() => this.onopen?.(), 0);
                }
                addEventListener(name, handler) { (this.listeners[name] ||= []).push(handler); }
                close() { this.readyState = 2; }
                emit(name, payload) {
                    const event = {data: JSON.stringify(payload), lastEventId: String(++this.seq)};
                    (this.listeners[name] || []).forEach(handler => handler(event));
                }
            };
        """)
        try:
            yield page, state, playwright
            assert not state["errors"]
        finally:
            browser.close()


def test_switching_detaches_stream_and_restores_waiting_state(workbench, tmp_path):
    page, state, api = workbench
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    api.expect(page.locator("#conversation-title")).to_have_text(TITLE)
    page.get_by_role("button", name=f"{TITLE}的更多操作").click()
    page.get_by_role("button", name="重命名", exact=True).click()
    page.get_by_label("对话标题", exact=True).fill("我的非遗周末")
    page.get_by_label("对话标题", exact=True).press("Enter")
    api.expect(page.locator("#conversation-title")).to_have_text("我的非遗周末")
    api.expect(page.locator(f'.thread-item[data-thread-id="{THREAD}"]')).to_contain_text("我的非遗周末")
    page.locator("#message-input").fill("想做一份非遗旅行规划")
    page.locator("#send-button").click()
    page.wait_for_function("testStreams.length === 1")
    page.evaluate("payload => testStreams[0].emit('interaction_request', payload)", QUESTIONS)
    state["run"].update(status="waiting_for_user", pending_interaction=QUESTIONS)
    status = page.locator(f'.thread-item[data-thread-id="{THREAD}"] .thread-item-status')
    api.expect(status).to_have_text("待回答")
    page.screenshot(path=tmp_path / "questions-desktop.png")
    page.locator("#new-thread-button").click()
    api.expect(page.locator("#conversation-title")).to_have_text("新对话")
    assert page.evaluate("testStreams[0].readyState") == 2
    # 即使关闭后收到已入队的旧帧，也不能写到新会话。
    page.evaluate("testStreams[0].emit('content_delta', {text: '迟到的旧会话内容'})")
    api.expect(page.locator("#transcript")).not_to_contain_text("迟到的旧会话内容")
    api.expect(status).to_have_text("待回答")
    page.locator(f'.thread-item[data-thread-id="{THREAD}"]').click()
    api.expect(page.locator(".agent-question")).to_be_visible()
    api.expect(page.locator("#conversation-title")).to_have_text("我的非遗周末")
    assert "正在恢复" not in page.locator("#conversation-notice").inner_text()
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator(".agent-question").screenshot(path=tmp_path / "questions-mobile.png")
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    # 单选互斥，多选并存；批量卡逐题展示，样式调整不得损坏选择语义。
    rows = page.locator(".agent-batch-item")
    rows.nth(0).get_by_role("button", name="西安市", exact=True).click()
    rows.nth(0).get_by_role("button", name="咸阳市", exact=True).click()
    api.expect(rows.nth(0).locator('[aria-pressed="true"]')).to_have_count(1)
    page.locator(".agent-question-confirm").click()
    api.expect(rows.nth(1)).to_be_visible()
    rows.nth(1).get_by_role("checkbox", name="现场演出", exact=True).click()
    rows.nth(1).get_by_role("checkbox", name="手工技艺体验", exact=True).click()
    api.expect(rows.nth(1).locator('[aria-checked="true"]')).to_have_count(2)


def test_cancelling_question_uses_terminal_response_without_sse(workbench):
    page, state, api = workbench
    state["run"] = {"run_id": RUN, "run_kind": "conversation",
                    "status": "waiting_for_user", "pending_interaction": QUESTIONS}
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    api.expect(page.locator(".agent-question")).to_be_visible()
    page.locator(".agent-question-cancel").click()
    api.expect(page.locator(".agent-question")).to_have_count(0)
    page.wait_for_function("!__c71Debug.running() && __c71Debug.sendMode() === 'send'")
    api.expect(page.locator("#message-input")).to_be_enabled()
    assert state["run"]["status"] == "cancelled"


def test_running_spinner_and_no_recovery_banner(workbench):
    page, state, api = workbench
    state["run"] = {"run_id": RUN, "run_kind": "conversation", "status": "running"}
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    page.wait_for_function("testStreams.length === 1")
    page.locator("#new-thread-button").click()
    api.expect(page.locator("#conversation-title")).to_have_text("新对话")
    status = page.locator(f'.thread-item[data-thread-id="{THREAD}"] .thread-item-status')
    api.expect(status).to_have_class("thread-item-status is-running")
    api.expect(status.locator(".sr-only")).to_have_text("处理中")
    page.locator(f'.thread-item[data-thread-id="{THREAD}"]').click()
    page.wait_for_function("testStreams.length === 2")
    api.expect(page.locator("#streaming-message")).to_be_visible()
    api.expect(page.locator("#conversation-notice")).to_be_hidden()
    page.locator("#new-thread-button").click()
    state["run"]["status"] = "completed"
    api.expect(status).to_have_count(0, timeout=8000)


def test_process_groups_repeated_tool_phases_live(workbench):
    page, state, api = workbench
    state["run"] = {"run_id": RUN, "run_kind": "conversation", "status": "running"}
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    page.wait_for_function("testStreams.length === 1")

    def emit(name, payload):
        page.evaluate("([name, payload]) => testStreams[0].emit(name, payload)", [name, payload])

    emit("tool_call", {"tool_call_id": "route-1", "name": "lookup_travel_route"})
    emit("tool_call", {"tool_call_id": "route-2", "name": "lookup_travel_route"})
    lines = page.locator("#streaming-message .agent-process-tool")
    api.expect(lines).to_have_count(1)
    api.expect(lines.first).to_contain_text("正在核查交通衔接… ×2")
    emit("tool_result", {"tool_call_id": "route-1", "name": "lookup_travel_route", "ok": True})
    emit("tool_result", {"tool_call_id": "route-2", "name": "lookup_travel_route", "ok": True})
    api.expect(lines.first).to_have_text("核查交通衔接 ×2")
    emit("tool_call", {"tool_call_id": "graph-1", "name": "query_heritage_graph"})
    emit("tool_call", {"tool_call_id": "graph-2", "name": "query_heritage_graph"})
    emit("tool_call", {"tool_call_id": "graph-3", "name": "query_heritage_graph"})
    api.expect(lines).to_have_count(2)
    api.expect(lines.nth(1)).to_contain_text("正在筛选非遗体验… ×3")
    emit("tool_call", {"tool_call_id": "edit-1", "name": "update_activity"})
    api.expect(lines).to_have_count(3)
    api.expect(lines.nth(2)).to_contain_text("正在完善行程安排…")


def test_tool_progress_reuses_the_same_status_line_without_layout_drift(workbench):
    page, state, api = workbench
    state["run"] = {"run_id": RUN, "run_kind": "conversation", "status": "running"}
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    page.wait_for_function("testStreams.length === 1")
    hint = page.locator("#streaming-message .streaming-hint")
    api.expect(hint).to_be_visible()
    before = hint.bounding_box()
    hint.evaluate("element => element.dataset.testIdentity = 'same-node'")
    for event, payload in [
        ("tool_call", {"tool_call_id": "weather", "name": "lookup_travel_weather"}),
        ("tool_call", {"tool_call_id": "route", "name": "lookup_travel_route"}),
        ("tool_result", {"tool_call_id": "route", "name": "lookup_travel_route", "ok": True}),
        ("tool_result", {"tool_call_id": "weather", "name": "lookup_travel_weather", "ok": True}),
    ]:
        page.evaluate("([event, payload]) => testStreams[0].emit(event, payload)", [event, payload])
        api.expect(hint).to_have_attribute("data-test-identity", "same-node")
        bounds = hint.bounding_box()
        assert abs(before["x"] - bounds["x"]) < 1
        assert abs(before["y"] - bounds["y"]) < 1
    api.expect(page.locator("#streaming-message .activity-row")).to_have_count(0)
    api.expect(hint).to_contain_text("正在整理回复…")


def test_markdown_headings_render_during_stream_and_history_reload(workbench, tmp_path):
    page, state, api = workbench
    state["run"] = {"run_id": RUN, "run_kind": "conversation", "status": "running"}
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    page.wait_for_function("testStreams.length === 1")
    chunks = ["## 非遗知识介绍\n\n### ### ", "历史渊源\n\n1. **文献记载**：资料说明。\n\n",
              "### ### 艺术特色\n\n- 雕刻与表演\n\n~~~markdown\n### ### 代码示例\n~~~"]
    for chunk in chunks:
        page.evaluate("text => testStreams[0].emit('content_delta', {text})", chunk)
    content = page.locator("#streaming-message .streaming-text")
    api.expect(content.locator("h3")).to_have_text(["历史渊源", "艺术特色"])
    api.expect(content.locator("ol li strong")).to_have_text("文献记载")
    api.expect(content.locator("pre code")).to_have_text("### ### 代码示例\n")
    answer = "".join(chunks)
    state["messages"] = [{"message_id": "markdown-answer", "thread_id": THREAD, "sequence": 1,
        "role": "assistant", "content": answer, "created_at": "2026-12-05T12:00:00+08:00", "run_id": RUN,
        "provenance": {"kind": "visible_output", "output_end": len(answer), "run_status": "completed"}}]
    state["run"] = None
    page.evaluate("testStreams[0].emit('done', {})")
    content = page.locator("#transcript .message-content")
    api.expect(content.locator("h3")).to_have_text(["历史渊源", "艺术特色"])
    page.reload()
    api.expect(content.locator("h3")).to_have_text(["历史渊源", "艺术特色"])
    api.expect(content.locator("pre code")).to_have_text("### ### 代码示例\n")
    page.screenshot(path=tmp_path / "markdown-headings-restored.png")


def test_process_is_live_expandable_then_collapsed_after_answer_and_reload(workbench, tmp_path):
    page, state, api = workbench
    state["run"] = {"run_id": RUN, "run_kind": "conversation", "status": "running"}
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    page.wait_for_function("testStreams.length === 1")
    preface = "先核对游览地点与天气，确认这条线路适合出行。\n\n"
    answer = "## 非遗旅行安排\n\n最终建议：保留皮影体验，雨天选择室内场馆。"
    thought = "这是用于验证折叠交互的合成思考文本。"
    def emit(name, payload):
        page.evaluate("([name, payload]) => testStreams[0].emit(name, payload)", [name, payload])
    emit("thinking_delta", {"text": thought})
    emit("content_delta", {"text": preface})
    emit("tool_call", {"tool_call_id": "weather", "name": "lookup_travel_weather"})
    process = page.locator("#streaming-message .agent-process")
    api.expect(process).to_have_attribute("open", "")
    # 开启思考展示时运行期思考行实时可见：首帧自动展开、正文实时更新，
    # 与工具活动行相互独立（同一个过程块内的两条独立行）。
    thinking_row = process.locator(".thinking-row")
    api.expect(thinking_row).to_have_count(1)
    api.expect(thinking_row).to_have_attribute("open", "")
    api.expect(thinking_row.locator(".thinking-text")).to_have_text(thought)
    # 用户收起后继续增量不强制展开（实时更新仍持续）。
    thinking_row.locator("summary").click()
    emit("thinking_delta", {"text": thought})
    api.expect(thinking_row).not_to_have_attribute("open", "")
    api.expect(thinking_row.locator(".thinking-text")).to_have_text(thought + thought)
    api.expect(process).to_contain_text(preface.strip())
    api.expect(page.locator("#streaming-message .streaming-text")).not_to_contain_text(preface.strip())
    process.locator(":scope > summary").click()
    emit("tool_result", {"tool_call_id": "weather", "name": "lookup_travel_weather", "ok": True})
    api.expect(process).not_to_have_attribute("open", "")
    process.locator(":scope > summary").click()
    emit("content_delta", {"text": answer})
    api.expect(page.locator("#streaming-message .streaming-text")).to_contain_text("最终建议")
    page.screenshot(path=tmp_path / "process-running-expanded.png")
    state["messages"] = [{"message_id": "answer-1", "thread_id": THREAD, "sequence": 1,
        "role": "assistant", "content": preface + answer, "created_at": "2026-12-05T12:00:00+08:00", "run_id": RUN,
        "provenance": {"kind": "visible_output", "output_end": len(preface + answer), "run_status": "completed",
            "presentation": {"version": 1, "commentary": [{"start": 0, "end": len(preface)}],
                "tools": [{"id": "weather", "name": "lookup_travel_weather", "status": "completed"}],
                "thinking": thought, "thinking_duration_ms": 183000,
                "status": "completed", "elapsed_ms": 543000}}}]
    state["run"] = None
    emit("done", {})
    process = page.locator("#transcript .agent-process")
    api.expect(process).to_have_count(1)
    api.expect(process).not_to_have_attribute("open", "")
    api.expect(process.locator(":scope > summary")).to_contain_text("处理完成")
    api.expect(page.locator("#transcript .message-content")).to_contain_text("最终建议")
    api.expect(page.locator("#transcript .message-content")).not_to_contain_text(preface.strip())
    page.screenshot(path=tmp_path / "process-completed-collapsed.png")
    process.locator(":scope > summary").click()
    api.expect(process.locator(".thinking-row")).not_to_have_attribute("open", "")
    process.locator(".thinking-row > summary").click()
    # 终态归档用流式期间累计的完整思考文本（两次增量合并）。
    api.expect(process.locator(".thinking-text")).to_have_text(thought + thought)
    page.screenshot(path=tmp_path / "process-completed-expanded.png")
    page.reload()
    api.expect(process).not_to_have_attribute("open", "")
    api.expect(process.locator(":scope > summary")).to_contain_text("9 分 3 秒")
    process.locator(":scope > summary").click()
    api.expect(process).to_contain_text(preface.strip())
    # 刷新恢复的思考行与实时归档同口径：净活跃时长（presentation 提供）。
    api.expect(process.locator(".thinking-row > summary")).to_contain_text("3 分 3 秒 · 查看思考过程")
    api.expect(page.locator("#transcript .message-content")).to_contain_text("最终建议")
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=tmp_path / "process-mobile.png")
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")


def test_delayed_reconnect_check_cannot_reopen_the_previous_conversation(workbench):
    page, state, api = workbench
    state["run"] = {"run_id": RUN, "run_kind": "conversation", "status": "running"}
    state["hold_run"] = True
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    page.wait_for_function("testStreams.length === 1")
    page.evaluate("testStreams[0].readyState = 2; testStreams[0].onerror({})")
    page.wait_for_timeout(50)
    assert state["pending"]
    page.locator("#new-thread-button").click()
    api.expect(page.locator("#conversation-title")).to_have_text("新对话")
    state["hold_run"] = False
    for route in state["pending"]:
        route.fulfill(json=state["run"])
    page.wait_for_timeout(150)
    assert page.evaluate("testStreams.length") == 1
    api.expect(page.locator("#streaming-message")).to_have_count(0)


def test_report_actions_and_readable_snapshot(workbench, tmp_path):
    page, state, api = workbench
    state["planning"] = True
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    card = page.locator("#c71-report-card")
    api.expect(card).to_be_visible()
    api.expect(card.get_by_role("link", name="下载 HTML")).to_have_attribute("href", "/api/v1/artifacts/artifact-1/content?download=1")
    api.expect(card.get_by_role("button", name="生成新版本")).to_be_visible()
    api.expect(card).to_contain_text("原版本保留")
    with page.expect_download() as download:
        card.get_by_role("link", name="下载 HTML").click()
    assert download.value.suggested_filename == DOWNLOAD_NAME, state.get("download_headers")
    snapshot = page.locator("#report-panel-snapshot")
    api.expect(snapshot).to_be_visible()
    api.expect(snapshot.locator(".ph-plan-snapshot-title")).to_have_text("咸阳市出发 · 3日行程")
    api.expect(snapshot.locator(".ph-plan-snapshot-meta")).to_contain_text("咸阳市")
    api.expect(snapshot.locator(".ph-plan-snapshot-status-line")).to_contain_text("3 天行程已安排")
    api.expect(snapshot.locator(".ph-plan-snapshot-status-line")).to_contain_text("2 项信息待核实")
    api.expect(snapshot.locator(".ph-plan-working-day-index")).to_have_text(["01", "02", "03"])
    api.expect(snapshot.locator(".ph-plan-day-risk")).to_have_count(2)
    risk = snapshot.locator(".ph-plan-snapshot-risk")
    api.expect(risk).not_to_have_attribute("open", "")
    api.expect(risk.locator(".ph-plan-snapshot-risk-total")).to_have_text("2 项")
    risk.locator("summary").click()
    api.expect(risk.locator(".ph-plan-risk-group")).to_have_count(2)
    api.expect(risk).to_contain_text("未测量交通 · 1 项")
    api.expect(risk).to_contain_text("待核实 · 1 项")
    api.expect(snapshot.locator(".ph-plan-snapshot-report-state")).to_contain_text("攻略已保存")
    api.expect(snapshot.locator(".ph-plan-snapshot-generate").nth(0)).to_have_text("查看攻略")
    api.expect(snapshot.locator(".ph-plan-snapshot-generate").nth(1)).to_have_text("生成新版本")
    api.expect(snapshot.locator(".ph-plan-working-day[open]")).to_have_count(1)
    conditions = snapshot.locator(".ph-plan-conditions")
    api.expect(conditions).not_to_have_attribute("open", "")
    conditions.locator("summary").click()
    api.expect(conditions).to_contain_text("2026-12-06（暂按默认安排，可随时调整）")
    day2 = snapshot.locator(".ph-plan-working-day").nth(1)
    day2.locator("summary").click()
    page.screenshot(path=tmp_path / "planning-and-report-desktop.png")
    api.expect(day2.locator(".ph-plan-working-place")).to_have_text("户县农民画博物馆")
    card.get_by_role("button", name="查看攻略", exact=True).click()
    api.expect(page.locator("#report-panel-frame")).to_have_attribute("src", "/api/v1/artifacts/artifact-1/content")
    assert not [r for r in state["requests"] if r[0] == "POST"]
    with page.expect_download() as viewer_download:
        page.get_by_role("button", name="下载已保存 HTML", exact=True).click()
    assert viewer_download.value.suggested_filename == DOWNLOAD_NAME
    page.locator("#report-panel-back").click()
    # 从快照进入的报告，返回按来源回到快照；再显式进入跨 Thread 的规划列表。
    api.expect(page.locator("#report-panel-snapshot")).to_be_visible()
    page.locator("#report-panel-list-link").click()
    report = page.locator(".ph-reports-item").first
    api.expect(report.locator(".ph-reports-item-title")).to_have_text("咸阳市出发 · 3日行程")
    api.expect(report.locator(".ph-reports-summary")).not_to_have_attribute("open", "")
    report.locator("summary").click()
    api.expect(report.locator(".ph-reports-item-heritages li")).to_have_count(3)
    api.expect(report.get_by_role("link", name="下载 HTML")).to_be_visible()
    with page.expect_download() as list_download:
        report.get_by_role("link", name="下载 HTML").click()
    assert list_download.value.suggested_filename == DOWNLOAD_NAME
    page.screenshot(path=tmp_path / "report-list-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=tmp_path / "report-list-mobile.png")
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    page.set_viewport_size({"width": 1440, "height": 900})
    card.get_by_role("button", name="生成新版本").click()
    page.wait_for_function("testStreams.length > 0")
    runs = [r for r in state["requests"] if r[0] == "POST" and r[1].endswith("/runs")]
    assert len(runs) == 1
    assert runs[0][2]["report_action"] == {
        "purpose": "draft", "expected_revision_id": "revision-1",
        "expected_draft_version": 1, "style": None,
    }


def test_report_conflict_refreshes_the_source_before_another_click(workbench):
    page, state, api = workbench
    state.update(planning=True, advance_report_source=True)
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    card = page.locator("#c71-report-card")
    page.locator("#message-input").fill("正在编辑下一条消息")
    card.get_by_role("button", name="生成新版本").click()
    api.expect(page.get_by_text("行程或出行条件已更新，请刷新规划后再生成攻略。")).to_be_visible()
    api.expect(card.get_by_text("行程或出行条件", exact=False)).to_be_visible()
    api.expect(card.get_by_role("button", name="查看攻略")).to_be_visible()
    api.expect(page.locator("#message-input")).to_have_value("正在编辑下一条消息")
    assert page.evaluate("testStreams.length") == 0

    card.get_by_role("button", name="更新攻略").click()
    page.wait_for_function("testStreams.length === 1")
    actions = [body["report_action"] for method, path, body in state["requests"]
               if method == "POST" and path.endswith("/runs")]
    assert [action["expected_revision_id"] for action in actions] == ["revision-1", "revision-2"]


def test_recovered_run_refreshes_report_status_without_a_save_receipt(workbench):
    page, state, api = workbench
    state.update(
        planning=True, run={"run_id": RUN, "run_kind": "conversation", "status": "running"},
        report_operation={"operation_id": "op-update", "status": "open", "run": {"status": "running"}},
    )
    page.goto(f"{ORIGIN}/pages/agent-workbench.html?thread={THREAD}")
    card = page.locator("#c71-report-card")
    api.expect(card.get_by_text("正在生成攻略…")).to_be_visible()
    page.wait_for_function("testStreams.length === 1")

    state.update(run=None, report_operation={
        "operation_id": "op-update", "status": "incomplete",
        "last_saved": {"report_version": 2, "source_revision_id": "revision-1",
                       "content_url": "/api/v1/artifacts/artifact-1/content"},
    })
    page.evaluate("testStreams[0].emit('done', {status: 'completed'})")
    api.expect(card.get_by_role("button", name="查看上一份攻略")).to_be_visible()
    api.expect(card.get_by_role("button", name="重新生成攻略")).to_be_enabled()


@pytest.mark.parametrize("style", ["professional", "magazine"])
def test_practical_information_renders_sources_as_readable_small_notes(workbench, tmp_path, style):
    from Agent.orchestration.report.simplified_report import ReportSections
    from Agent.orchestration.report.professional_report import render_professional_report_html
    from Agent.orchestration.report.magazine_report import render_magazine_report_html
    page, _, api = workbench
    sections = ReportSections(overview="隔离测试样例", day_notes={}, practical=(
        "场馆接待规则与预约方式来自已读取的公开页面。\n\n"
        "> 来源：[测试公告](https://example.org/notice)；查询：2026-12-05；临时调整以公告为准。"))
    renderer = render_professional_report_html if style == "professional" else render_magazine_report_html
    page.set_content(renderer([], sections, title="排版测试", meta="合成数据", assessment="partial"))
    evidence = page.locator(".practical-evidence")
    evidence.scroll_into_view_if_needed()
    api.expect(evidence.get_by_role("link", name="测试公告")).to_be_visible()
    note = evidence.locator("blockquote p")
    assert note.evaluate("element => getComputedStyle(element).fontSize") == "12px"
    evidence.screenshot(path=tmp_path / f"{style}-practical-notes.png")
    page.set_viewport_size({"width": 390, "height": 844})
    evidence.screenshot(path=tmp_path / f"{style}-practical-notes-mobile.png")
    assert evidence.evaluate("element => element.scrollWidth <= element.clientWidth")
