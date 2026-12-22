"""工作台历史列表的浏览器回归。使用静态页面和隔离的历史响应。"""

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest


pytestmark = pytest.mark.skipif(
    os.environ.get("HERITAGE_E2E_BROWSER") != "1",
    reason="浏览器测试显式 opt-in",
)
FRONTEND = Path(__file__).resolve().parents[3] / "frontend"
ORIGIN = "http://workbench.test"
RECENT = "11111111-1111-4111-8111-111111111111"
PINNED = "22222222-2222-4222-8222-222222222222"
TITLE = "陕西皮影戏的历史与流派以及可以现场了解的地方"
SAVED_TITLE = "关中非遗周末路线"


def test_history_actions_keep_rows_readable_and_restore_preferences(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    threads = [
        {"thread_id": RECENT, "title": TITLE, "updated_at": "2026-11-21T14:26:00+08:00"},
        {"thread_id": PINNED, "title": None, "updated_at": "2026-11-21T14:12:00+08:00"},
        {
            "thread_id": "33333333-3333-4333-8333-333333333333",
            "title": "兴平出发七日非遗自驾", "updated_at": "2026-11-19T09:10:00+08:00",
        },
        {
            "thread_id": "44444444-4444-4444-8444-444444444444",
            "title": "韩城古城与行鼓演出", "updated_at": "2026-11-18T10:15:00+08:00",
        },
    ]
    errors = []

    def respond(route):
        url = urlsplit(route.request.url)
        if url.netloc != "workbench.test":
            route.abort()
        elif url.path == "/api/auth/csrf/":
            route.fulfill(json={}, headers={"Set-Cookie": "csrftoken=fixture; Path=/; SameSite=Lax"})
        elif url.path == "/api/v1/threads":
            route.fulfill(json={"threads": threads})
        elif url.path.endswith("/transcript"):
            route.fulfill(json={"messages": [], "next_after": None})
        elif url.path.startswith("/api/"):
            route.fulfill(status=404, json={})
        else:
            asset = FRONTEND / url.path.lstrip("/")
            if asset.is_file():
                route.fulfill(path=asset)
            else:
                route.fulfill(status=404)

    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(
            channel=os.environ.get("HERITAGE_E2E_BROWSER_CHANNEL", "msedge"),
            headless=True,
        )
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900}, has_touch=True)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", respond)
            page.goto(f"{ORIGIN}/pages/agent-workbench.html")
            history = page.locator("#thread-list")
            button = history.locator(f'.thread-item[data-thread-id="{RECENT}"]')
            trigger = history.get_by_role("button", name=f"{TITLE}的更多操作")
            actions = page.get_by_role("group", name="对话操作")
            playwright.expect(button).to_be_visible()
            assert "undefined" not in history.inner_text()
            assert not history.locator("button button").count()
            assert button.get_by_text(TITLE, exact=True).bounding_box()["width"] > 0
            assert button.bounding_box()["x"] + button.bounding_box()["width"] <= trigger.bounding_box()["x"]

            trigger.focus()
            page.keyboard.press("Enter")
            playwright.expect(actions).to_be_visible()
            playwright.expect(actions.get_by_role("button", name="重命名")).to_be_focused()
            page.screenshot(path=tmp_path / "history-actions-desktop.png")
            page.keyboard.press("Escape")
            playwright.expect(actions).to_be_hidden()
            playwright.expect(trigger).to_have_attribute("aria-expanded", "false")
            playwright.expect(trigger).to_be_focused()

            trigger.click()
            actions.get_by_role("button", name="重命名").click()
            rename = page.get_by_role("dialog", name="重命名对话")
            field = rename.get_by_label("对话标题")
            playwright.expect(field).to_have_value(TITLE)
            page.screenshot(path=tmp_path / "history-rename-desktop.png")
            field.fill("   ")
            field.press("Enter")
            playwright.expect(rename.get_by_role("alert")).to_be_visible()
            field.fill(SAVED_TITLE)
            field.press("Enter")
            playwright.expect(rename).to_be_hidden()
            trigger = history.get_by_role("button", name=f"{SAVED_TITLE}的更多操作")
            playwright.expect(trigger).to_be_focused()
            playwright.expect(button).not_to_have_attribute("aria-current", "true")

            other = history.get_by_role("button", name="非遗对话的更多操作")
            other.click()
            actions.get_by_role("button", name="置顶", exact=True).click()
            playwright.expect(history.locator(".thread-row").first).to_have_attribute("data-thread-id", PINNED)
            page.reload()
            playwright.expect(history.locator(".thread-row").first).to_have_attribute("data-thread-id", PINNED)
            playwright.expect(trigger).to_be_visible()

            pinned = history.locator(f'.thread-item[data-thread-id="{PINNED}"]')
            pinned.click()
            playwright.expect(pinned).to_have_attribute("aria-current", "true")
            back = page.get_by_role("link", name="返回个人中心")
            playwright.expect(page.locator(".workbench-sidebar").get_by_role("link", name="返回个人中心")).to_be_visible()
            assert back.bounding_box()["y"] > page.locator("#reports-entry").bounding_box()["y"]
            assert back.get_attribute("href").endswith(f"profile.html?thread={PINNED}#planning")
            page.locator("#sidebar-toggle").click()
            playwright.expect(back).to_be_visible()
            playwright.expect(back.locator(".conversation-back-label")).to_be_hidden()
            page.locator("#sidebar-toggle").click()
            page.locator(".workbench-sidebar").screenshot(path=tmp_path / "history-sidebar-desktop.png")
            other.click()
            actions.get_by_role("button", name="取消置顶").click()
            playwright.expect(history.locator(".thread-row").first).to_have_attribute("data-thread-id", RECENT)

            page.set_viewport_size({"width": 390, "height": 844})
            playwright.expect(trigger).to_be_visible()
            trigger.tap()
            playwright.expect(actions).to_be_visible()
            bounds = actions.bounding_box()
            assert 0 <= bounds["x"] < bounds["x"] + bounds["width"] <= 390
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            page.screenshot(path=tmp_path / "history-actions-mobile.png")
            actions.get_by_role("button", name="重命名").tap()
            field.fill("保留原标题")
            rename.get_by_role("button", name="取消").tap()
            playwright.expect(trigger).to_be_visible()

            page.evaluate("""() => {
                const questions = [
                    ['departure', '你从哪儿出发？', ['西安市', '渭南市']],
                    ['days', '打算玩几天？', ['3 天', '5 天']],
                    ['mode', '怎么走？', ['自驾', '公共交通']],
                    ['people', '几个人一起？', ['2 人', '3 人']]
                ].map(([id, prompt, options]) => ({id, prompt, options}));
                AgentInteraction.mount({
                    container: document.querySelector('#interaction-card-box'),
                    payload: {questions},
                    onSubmit: (_answer, {answers}) => { window.acceptedAnswers = answers; },
                    onCancel: () => { window.stopped = true; }
                });
            }""")
            card = page.locator(".agent-question")
            footer = card.locator(".agent-question-actions")
            confirm = footer.locator(".agent-question-confirm")
            stop = footer.get_by_role("button", name="停止本次处理")
            progress = footer.locator(".agent-question-progress")
            playwright.expect(progress).to_have_text("已填写 0/4 · 还有 4 题未答")
            playwright.expect(confirm).to_have_text("下一题")
            playwright.expect(confirm).to_be_enabled()
            playwright.expect(card.locator(".agent-question-tab")).to_have_count(4)
            for index, choice in enumerate(("渭南市", "5 天", "自驾", "3 人")):
                card.get_by_role("button", name=choice, exact=True).tap()
                if index < 3:
                    confirm.tap()
            playwright.expect(confirm).to_have_text("确认并继续")
            playwright.expect(progress).to_have_text("已填写 4/4")
            playwright.expect(confirm).to_be_enabled()
            assert abs(confirm.bounding_box()["y"] - stop.bounding_box()["y"]) < 2
            footer.screenshot(path=tmp_path / "ask-footer-mobile.png")
            page.set_viewport_size({"width": 1440, "height": 900})
            card.screenshot(path=tmp_path / "ask-footer-desktop.png")
            stop.click()
            assert page.evaluate("window.stopped")
            confirm.click()
            assert [item["answer"] for item in page.evaluate("window.acceptedAnswers")] == [
                "渭南市", "5 天", "自驾", "3 人",
            ]
            assert not errors
        finally:
            browser.close()
