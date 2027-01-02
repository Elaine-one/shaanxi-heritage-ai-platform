"""在站点首页验证嵌入式问答的桌面及移动端交互。"""

import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest


pytestmark = pytest.mark.skipif(
    os.environ.get("HERITAGE_E2E_BROWSER") != "1", reason="浏览器测试显式 opt-in",
)
ROOT = Path(__file__).resolve().parents[3]
FRONTEND = ROOT / "frontend"
ORIGIN = "http://knowledge-widget.test"


@pytest.fixture
def widget():
    playwright = pytest.importorskip("playwright.sync_api")
    state = {"requests": [], "status": 200}

    def respond(route):
        url = urlsplit(route.request.url)
        if url.netloc != "knowledge-widget.test":
            route.abort()
        elif url.path == "/api/v1/knowledge/answer":
            state["requests"].append(route.request)
            if state["status"] != 200:
                route.fulfill(status=state["status"], json={})
            else:
                answer = state.get("answer", "### 表演\n\n- **影人**由艺人操纵。<img src=unsafe> [1]")
                result = {
                    "status": state.get("answer_status", "answered"), "answer": answer,
                    "sources": state.get("sources", [{
                        "number": 1, "title": "华州皮影", "project_id": "12",
                        "excerpt": "由艺人在幕布后操纵影人。" * 15,
                    }]),
                }
                assert route.request.headers["accept"] == "text/event-stream"
                terminal = (f"event: error\ndata: {json.dumps(state['error'])}\n\n" if "error" in state
                            else f"event: done\ndata: {json.dumps(result)}\n\n")
                route.fulfill(content_type="text/event-stream", body=(
                    f"event: content_delta\ndata: {json.dumps({'delta': answer})}\n\n"
                    + terminal
                ))
        elif url.path == "/api/items/12/":
            route.fulfill(json={"name": "华州皮影", "main_image_url": "/static/common/knowledge-assistant-avatar.webp"})
        elif url.path.startswith("/api/"):
            route.fulfill(json={})
        elif url.path == "/static/common/knowledge-assistant-avatar.webp":
            route.fulfill(path=ROOT / "backend" / url.path.lstrip("/"))
        else:
            asset = FRONTEND / url.path.lstrip("/")
            route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)

    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(
            channel=os.environ.get("HERITAGE_E2E_BROWSER_CHANNEL", "msedge"), headless=True,
        )
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.route("**/*", respond)
        try:
            yield page, state, playwright.expect
        finally:
            browser.close()


def test_widget_answers_with_a_source_and_keeps_the_result_when_closed(widget):
    page, state, expect = widget
    page.context.add_cookies([{"name": "sessionid", "value": "fixture", "url": ORIGIN}])
    page.goto(f"{ORIGIN}/index.html")
    launcher = page.get_by_role("button", name="非遗问答", exact=True)
    launcher.click()
    field = page.get_by_label("你的问题")
    expect(page.get_by_role("region", name="非遗小助手")).to_be_focused()
    page.get_by_role("button", name="陕西皮影戏有什么特色？").click()
    expect(page.locator("knowledge-assistant .answer")).to_contain_text("<img src=unsafe>")
    expect(page.locator("knowledge-assistant .answer img")).to_have_count(0)
    expect(page.locator("knowledge-assistant .answer h3")).to_have_text("表演")
    expect(page.locator("knowledge-assistant .answer li strong")).to_have_text("影人")
    expect(page.locator("knowledge-assistant .project-image img")).to_be_visible()
    page.get_by_role("button", name="查看出处 1", exact=True).click()
    expect(page.locator("knowledge-assistant .sources li")).to_be_focused()
    expect(page.locator("knowledge-assistant .sources").get_by_role("link", name="华州皮影")).to_have_attribute(
        "href", "/pages/heritage-detail.html?id=12",
    )
    expect(page.locator("knowledge-assistant .sources li p")).to_have_text(re.compile("…$"))
    page.get_by_role("button", name="展开摘录").click()
    expect(page.locator("knowledge-assistant .sources li p")).to_have_text("由艺人在幕布后操纵影人。" * 15)
    assert state["requests"][0].post_data_json == {"question": "陕西皮影戏有什么特色？", "previous_turns": []}
    headers = state["requests"][0].all_headers()
    assert "cookie" not in headers
    assert "x-csrftoken" not in headers
    page.get_by_role("button", name="收起非遗问答").click()
    expect(launcher).to_be_focused()
    launcher.click()
    expect(page.get_by_text("查看出处（1）")).to_be_visible()
    assert len(state["requests"]) == 1
    field.fill("它是怎么演的？")
    page.get_by_role("button", name="提问", exact=True).click()
    expect(page.locator("knowledge-assistant .result")).to_have_count(2)
    expect(page.get_by_role("button", name="新建对话")).to_be_enabled()
    assert state["requests"][1].post_data_json["previous_turns"][0]["question"] == "陕西皮影戏有什么特色？"
    page.get_by_role("button", name="新建对话").click()
    expect(field).to_be_focused()
    expect(page.get_by_role("button", name="陕西皮影戏有什么特色？")).to_be_visible()


@pytest.mark.parametrize("article_type", ["policy", "news"])
def test_widget_preserves_original_source_number_and_article_link(widget, article_type):
    page, state, expect = widget
    state["sources"] = [{
        "number": 2, "title": "原文", "article_type": article_type,
        "article_id": "32", "excerpt": "活动的详细介绍。",
    }]
    state["answer"] = "活动介绍。[2] 具体安排。[2]"
    page.goto(f"{ORIGIN}/index.html")
    page.get_by_role("button", name="非遗问答", exact=True).click()
    page.get_by_role("button", name="陕西皮影戏有什么特色？").click()
    citations = page.get_by_role("button", name="查看出处 2", exact=True)
    expect(citations).to_have_count(2)
    citations.last.click()
    row = page.locator("knowledge-assistant .sources li")
    expect(row).to_be_focused()
    expect(row).to_have_attribute("value", "2")
    expect(row.get_by_role("link")).to_have_attribute("href", f"/pages/{article_type}.html?id=32")
    expect(page.locator("knowledge-assistant .project-image")).to_have_count(0)


@pytest.mark.parametrize("terminal_error", [True, False])
def test_widget_retracts_invalid_preview_and_keeps_it_out_of_history(widget, terminal_error):
    page, state, expect = widget
    if terminal_error:
        state["error"] = {"code": "MODEL_PROVIDER_REJECTED", "details": {"reason": "invalid_citation"}}
    state["answer"] = "未经确认的预览。" if terminal_error else "错误编号。[2]"
    page.goto(f"{ORIGIN}/index.html")
    page.get_by_role("button", name="非遗问答", exact=True).click()
    page.get_by_role("button", name="陕西皮影戏有什么特色？").click()
    expect(page.locator("knowledge-assistant .answer-status")).to_contain_text("引用与出处不一致")
    expect(page.locator("knowledge-assistant .answer")).to_be_empty()
    expect(page.locator("knowledge-assistant .sources")).to_be_hidden()
    expect(page.get_by_label("你的问题")).to_have_value("陕西皮影戏有什么特色？")
    state.pop("error", None)
    state["answer"] = "艺人操纵影人。[1]"
    page.get_by_role("button", name="提问", exact=True).click()
    expect(page.get_by_role("button", name="查看出处 1", exact=True)).to_be_visible()
    assert state["requests"][1].post_data_json["previous_turns"] == []


def test_widget_clarification_keeps_citation_without_promoting_a_project(widget):
    page, state, expect = widget
    state.update(answer_status="not_found", answer="资料只提到影人的操纵方式。[1] 你指哪场演出？")
    page.goto(f"{ORIGIN}/index.html")
    page.get_by_role("button", name="非遗问答", exact=True).click()
    page.get_by_role("button", name="陕西皮影戏有什么特色？").click()
    page.get_by_role("button", name="查看出处 1", exact=True).click()
    expect(page.locator("knowledge-assistant .sources li")).to_be_focused()
    expect(page.locator("knowledge-assistant .project-image")).to_have_count(0)
    page.get_by_label("你的问题").fill("另一项活动")
    page.get_by_role("button", name="提问", exact=True).click()
    expect(page.get_by_role("button", name="查看出处 1", exact=True)).to_have_count(2)
    assert state["requests"][1].post_data_json["previous_turns"] == []


def test_general_explanation_has_no_sources_and_supports_followup(widget):
    page, state, expect = widget
    state.update(answer_status="general", answer="一般以口头方式传授。", sources=[])
    page.goto(f"{ORIGIN}/index.html")
    page.get_by_role("button", name="非遗问答", exact=True).click()
    page.get_by_label("你的问题").fill("什么叫口传？")
    page.get_by_role("button", name="提问", exact=True).click()
    expect(page.locator("knowledge-assistant .answer-status")).to_contain_text("未引用平台资料")
    expect(page.locator("knowledge-assistant .sources")).to_be_hidden()
    page.get_by_label("你的问题").fill("能举例吗？")
    page.get_by_role("button", name="提问", exact=True).click()
    expect(page.locator("knowledge-assistant .answer-status.complete")).to_have_count(2)
    assert state["requests"][1].post_data_json["previous_turns"] == [
        {"question": "什么叫口传？", "answer": state["answer"]}]


def test_guest_can_ask_a_question_on_mobile(widget):
    page, state, expect = widget
    page.set_viewport_size({"width": 375, "height": 667})
    page.goto(f"{ORIGIN}/index.html")
    page.get_by_role("button", name="非遗问答", exact=True).click()
    panel_box = page.get_by_role("region", name="非遗小助手").bounding_box()
    assert panel_box and panel_box["x"] >= 0 and panel_box["x"] + panel_box["width"] <= 375
    assert panel_box["y"] >= 0 and panel_box["y"] + panel_box["height"] <= 667
    field = page.get_by_label("你的问题")
    expect(page.get_by_role("button", name="提问", exact=True)).to_be_disabled()
    field.fill("华阴老腔如何表演？")
    expect(page.get_by_role("button", name="提问", exact=True)).to_be_enabled()
    page.get_by_role("button", name="提问", exact=True).click()
    expect(page.get_by_text("查看出处（1）")).to_be_visible()
    assert state["requests"][0].post_data_json == {"question": "华阴老腔如何表演？", "previous_turns": []}


def test_long_reply_keeps_panel_size_and_allows_jumping_to_latest(widget):
    page, state, expect = widget
    page.emulate_media(reduced_motion="reduce")
    state["answer"] = "从表演形式说起。\n\n" + "\n\n".join(
        f"### 第 {number} 节\n\n" + "影人由艺人操纵，伴奏与舞台配合完成表演。" * 4
        for number in range(1, 22)
    ) + "[1]"
    page.goto(f"{ORIGIN}/index.html")
    page.get_by_role("button", name="非遗问答", exact=True).click()
    panel = page.get_by_role("region", name="非遗小助手")
    initial = panel.bounding_box()
    page.get_by_role("button", name="陕西皮影戏有什么特色？").click()
    expect(panel.get_by_role("status")).to_have_text("回答已完成")
    assert panel.bounding_box() == initial
    expect(panel.get_by_text("从表演形式说起。")).to_be_in_viewport()
    jump = panel.get_by_role("button", name="跳到最新")
    expect(jump).to_be_visible()
    expect(panel.get_by_role("button", name="放大阅读区", include_hidden=True)).to_have_count(0)
    jump.click()
    expect(panel.get_by_role("heading", name="第 21 节")).to_be_in_viewport()
    expect(jump).to_be_hidden()
    assert panel.bounding_box() == initial
    assert len(state["requests"]) == 1


def test_widget_preserves_the_question_when_rate_limited(widget):
    page, state, expect = widget
    page.goto(f"{ORIGIN}/index.html")
    page.get_by_role("button", name="非遗问答", exact=True).click()
    state["status"] = 429
    field = page.get_by_label("你的问题")
    field.fill("华州皮影")
    page.get_by_role("button", name="提问", exact=True).click()
    expect(page.get_by_text("现在提问的人较多，请稍后再试。")).to_be_visible()
    expect(field).to_have_value("华州皮影")
    expect(page.get_by_role("button", name="提问", exact=True)).to_be_enabled()
    assert len(state["requests"]) == 1


def test_character_motion_respects_pointer_and_reduced_motion(widget):
    page, _, _ = widget
    page.goto(f"{ORIGIN}/index.html")
    page.get_by_role("button", name="非遗问答", exact=True).click()
    actor = page.locator("knowledge-assistant .greeting .character-art")
    stage = page.locator("knowledge-assistant .greeting .character")
    page.mouse.move(0, 0)
    initial = actor.evaluate("element => getComputedStyle(element).animationName")
    assert initial == "character-hover"
    stage.hover(position={"x": 6, "y": 15})
    assert stage.evaluate("element => element.style.getPropertyValue('--turn')") != ""
    page.emulate_media(reduced_motion="reduce")
    assert actor.evaluate("element => getComputedStyle(element).animationName") == "none"


def test_launcher_greetings_dismiss_and_stop_after_opening(widget):
    page, state, expect = widget
    page.clock.install()
    page.goto(f"{ORIGIN}/index.html")
    launcher = page.get_by_role("button", name="非遗问答", exact=True)
    hint = page.locator("knowledge-assistant .launcher-hint")
    host = page.locator("knowledge-assistant")
    expect(launcher).to_be_visible()
    page.clock.fast_forward(11000)
    expect(host).to_have_attribute("data-dock", "peek")
    expect(hint).to_be_hidden()
    launcher.hover()
    page.clock.fast_forward(350)
    expect(host).not_to_have_attribute("data-dock", "peek")
    page.clock.fast_forward(1200)
    expect(hint).to_be_visible()
    first_greeting = hint.inner_text()
    expect(launcher).to_have_attribute("aria-expanded", "false")
    page.clock.fast_forward(4500)
    expect(hint).to_be_hidden()
    page.mouse.move(0, 0)
    page.clock.fast_forward(40000)
    expect(host).to_have_attribute("data-dock", "peek")
    expect(hint).to_be_hidden()
    launcher.hover()
    page.clock.fast_forward(350)
    page.clock.fast_forward(1200)
    expect(hint).to_be_visible()
    assert hint.inner_text() != first_greeting
    launcher.click()
    expect(hint).to_be_hidden()
    page.get_by_role("button", name="收起非遗问答").click()
    launcher.hover()
    page.clock.fast_forward(350)
    page.clock.fast_forward(1200)
    expect(hint).to_be_hidden()
    page.clock.fast_forward(60000)
    expect(hint).to_be_hidden()
    assert state["requests"] == []


def test_launcher_remembers_hiding_and_preserves_draft_on_wake(widget):
    page, state, expect = widget
    page.goto(f"{ORIGIN}/index.html")
    launcher = page.get_by_role("button", name="非遗问答", exact=True)
    wake = page.get_by_role("button", name="唤醒小老虎")
    launcher.hover()
    page.get_by_role("button", name="隐藏小老虎").click()
    expect(wake).to_be_visible()
    page.reload()
    expect(wake).to_be_visible()
    wake.hover()
    expect(page.locator("knowledge-assistant .panel")).to_be_hidden()
    wake.press("Enter")
    expect(launcher).to_be_focused()
    launcher.press("Enter")
    field = page.get_by_label("你的问题")
    field.fill("凤翔泥塑")
    page.get_by_role("button", name="隐藏", exact=True).click()
    wake.click()
    launcher.click()
    expect(field).to_have_value("凤翔泥塑")
    page.reload()
    expect(page.locator("knowledge-assistant")).to_have_attribute("data-dock", "peek")
    assert state["requests"] == []
