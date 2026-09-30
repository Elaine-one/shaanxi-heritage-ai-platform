# -*- coding: utf-8 -*-
"""受控浏览器 E2E（C39 对话优先与权威规划状态）。

显式 opt-in：HERITAGE_E2E_BROWSER=1 python -m pytest Agent/tests/e2e -q。
临时 Django sqlite + 授权库唯一合成 owner + fake 模型/旅行能力；
不调用真实模型或地图，不下载浏览器。收尾精准删除本轮 thread 及其子行。

当前覆盖：纯聊天意图建草稿、复合初始条件、收藏快照、显式生成、
未决项确认、接受与最终保存分离、Markdown/XSS、两入口 ask_user、
挂起刷新恢复、主输入自由回答、失败保留输入并重试同一 interaction。
历史固定问卷、前端 proposals 接管与逐字段 PATCH 队列已替代，不再断言。
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest

from Agent.tests.e2e import browser_e2e_support as support

pytestmark = [
    pytest.mark.skipif(
        not support.browser_opt_in(),
        reason="浏览器 E2E 为显式 opt-in：设置 HERITAGE_E2E_BROWSER=1 后运行",
    ),
]

BASE_PATH = "http://127.0.0.1:%d" % support.LIVE_PORT
WORKBENCH_URL = BASE_PATH + "/pages/agent-workbench.html"
_FETCH_DRAFT_JS = """
async () => {
    const r = await fetch('/api/v1/planning/bootstrap', {credentials: 'include'});
    if (!r.ok) return null;
    const p = await r.json();
    const d = (p.drafts || [])[0];
    if (!d) return null;
    const r2 = await fetch('/api/v1/planning/drafts/' + d.draft_id, {credentials: 'include'});
    if (!r2.ok) return null;
    const f = await r2.json();
    return {
        version: f.version,
        status: f.status,
        ready: !!(f.readiness && f.readiness.ready),
        manual: (f.manual_preferences || []).map(x => x.heritage_id),
        favorites: (f.favorite_preferences || []).map(x => x.heritage_id),
        thread_id: f.thread_id || d.thread_id,
        summary: f.readiness ? f.readiness.summary_lines.join('|') : '',
        head_card: ((f.choice_cards || [])[0] || {}).field || null,
    };
}
"""


def fetch_draft(page):
    return page.evaluate(_FETCH_DRAFT_JS)


def wait_draft(page, predicate, timeout=20.0):
    """轮询服务端草稿状态直至满足条件（返回最终状态；超时断言失败）。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = fetch_draft(page)
        if last is not None and predicate(last):
            return last
        time.sleep(0.3)
    raise AssertionError(f"草稿状态等待超时（最后状态={last!r}）")


def _assert_no_residue(comps, user_pk, before_ids):
    """收尾校验：精准清理后测试用户不得残留任何本次新增 thread。"""
    remaining = support.snapshot_user_thread_ids(comps, user_pk) - before_ids
    if remaining:
        raise RuntimeError(f"canonical 侧残留 {len(remaining)} 个本次新增 thread")


def _attach_observers(page, console_errors, page_errors):
    """记录 JS console error 与页面异常。

    口径：排除静态资源加载失败（"Failed to load resource"——CDN/静态
    依赖不可达不属于前端页面缺陷），如实落账。
    """

    def _on_console(message):
        if message.type == "error" and not message.text.startswith(
            "Failed to load resource"
        ):
            console_errors.append(message.text)

    page.on("console", _on_console)
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))


@pytest.fixture(scope="module")
def e2e_env():
    from playwright.sync_api import sync_playwright

    temp_dir = Path(tempfile.mkdtemp(prefix="b07c102-e2e-"))
    db_path = temp_dir / "live.sqlite3"
    log_path = temp_dir / "canonical.log"

    comps = None
    handles = {}
    before_ids = set()
    server = server_thread = proc = log = pw = browser = context = None
    user_pk = None
    try:
        try:
            comps = support.authorized_components()
        except Exception as exc:  # 授权库未配置/不可用 → skip，不失败
            pytest.skip(
                f"canonical 授权库未配置或不可用，跳过浏览器 E2E"
                f"（{type(exc).__name__}）"
            )

        handles = support.setup_django_and_fixtures(db_path)
        user_pk = handles["user_pk"]
        before_ids = support.snapshot_user_thread_ids(comps, user_pk)

        server, server_thread = support.start_django_live_server()
        proc, log = support.spawn_canonical(log_path)
        if not support.wait_canonical(
            proc, "http://127.0.0.1:%d" % support.CANONICAL_PORT
        ):
            try:
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
            except OSError:
                tail = "<启动日志不可读>"
            pytest.fail("canonical dev_server 未在时限内就绪；启动日志尾部：\n" + tail)

        pw = sync_playwright().start()
        channel = os.environ.get(
            "HERITAGE_E2E_BROWSER_CHANNEL", "msedge"
        ).strip() or "msedge"
        try:
            browser = pw.chromium.launch(channel=channel, headless=True)
        except Exception as exc:
            pytest.skip(f"系统浏览器不可用（channel={channel}，{type(exc).__name__}）")

        context = browser.new_context()
        context.add_cookies(
            [{"name": "sessionid", "value": handles["session_key"], "url": BASE_PATH}]
        )
        context.add_init_script(
            "try { localStorage.setItem('user', JSON.stringify("
            "{id: %s, username: '%s'})); } catch (e) {}" % (user_pk, support.TEST_USERNAME)
        )

        api_calls = []
        console_errors = []
        page_errors = []

        def _on_response(response):
            try:
                if "/api/" in urlparse(response.url).path:
                    api_calls.append(
                        (response.request.method, response.url, response.status)
                    )
            except Exception:
                pass

        context.on("response", _on_response)

        yield {
            "context": context,
            "browser": browser,
            "api_calls": api_calls,
            "console_errors": console_errors,
            "page_errors": page_errors,
            "handles": handles,
            "comps": comps,
            "user_pk": user_pk,
            "before_ids": before_ids,
        }
    finally:
        teardown_errors = []
        for name, action in (
            ("context.close", lambda: context.close() if context else None),
            ("browser.close", lambda: browser.close() if browser else None),
            ("pw.stop", lambda: pw.stop() if pw else None),
            (
                "canonical.terminate",
                lambda: (
                    proc.terminate()
                    or proc.wait(timeout=10)
                    if proc and proc.poll() is None
                    else None
                ),
            ),
            ("log.close", lambda: log.close() if log and not log.closed else None),
            ("server.shutdown", lambda: server.shutdown() if server else None),
            (
                "server.server_close",
                lambda: server.server_close() if server else None,
            ),
            (
                "cleanup_user_threads",
                lambda: (
                    support.cleanup_user_threads(comps, user_pk, before_ids)
                    and None
                    if comps and user_pk is not None
                    else None
                ),
            ),
            (
                "verify_cleanup_no_residue",
                lambda: (
                    _assert_no_residue(comps, user_pk, before_ids)
                    if comps and user_pk is not None
                    else None
                ),
            ),
            ("comps.close", lambda: comps.close() if comps else None),
        ):
            try:
                action()
            except Exception as exc:  # noqa: BLE001 — 收集全部清理失败，不吞
                teardown_errors.append(f"{name}: {type(exc).__name__}")
        try:
            from django.db import connections

            connections.close_all()
        except Exception as exc:  # noqa: BLE001
            teardown_errors.append(f"django connections.close_all: {type(exc).__name__}")
        for path in (db_path, log_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            temp_dir.rmdir()
        except OSError:
            pass
        if teardown_errors:
            raise RuntimeError("E2E 收尾清理失败: " + "; ".join(teardown_errors))


def test_browser_planning_full_journey(e2e_env):
    """C38：纯聊天 → 模型创建并更新草稿 → 显式生成入口；无自动生成。"""
    page = e2e_env["context"].new_page()
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    calls = e2e_env["api_calls"]
    try:
        page.goto(WORKBENCH_URL, wait_until="commit")
        page.wait_for_selector("#message-input:not([disabled])", timeout=30000)
        page.click("#new-thread-button")
        assert page.locator("#start-planning-button").count() == 0
        assert page.locator("#planning-cards").count() == 0
        before = len(calls)
        page.fill("#message-input", "我从西安出发，玩三天，自驾，喜欢传统技艺")
        page.click("#send-button")
        page.wait_for_selector("#transcript .message.is-assistant:not(.is-streaming)",
                               timeout=30000)
        draft = wait_draft(page, lambda d: d["ready"], timeout=30)
        assert "西安" in draft["summary"]
        page.wait_for_selector('[data-ph-plan="start"]:not([disabled])',
                               state="visible", timeout=30000)
        requests = calls[before:]
        assert len([c for c in requests if c[0] == "POST"
                    and urlparse(c[1]).path.endswith("/runs")]) == 1
        assert not [c for c in requests if "/proposals" in c[1]]
        assert not [c for c in requests if c[0] == "POST"
                    and urlparse(c[1]).path.endswith("/start")]
        page.reload(wait_until="commit")
        page.wait_for_selector('[data-ph-plan="start"]:not([disabled])',
                               state="visible", timeout=30000)
        assert page.locator(".ph-plan-question").count() == 0
        # 有草稿也必须走正常 Run，不能拦截非遗问答。
        page.fill("#message-input", "皮影戏有哪些艺术特色？")
        page.click("#send-button")
        page.wait_for_function(
            "() => document.querySelectorAll('#transcript .message.is-assistant:not(.is-streaming)').length >= 2",
            timeout=30000)
        assert fetch_draft(page)["version"] == draft["version"]
        # 显式生成与最终保存仍保留，不能因移除问卷缩减生命周期验收。
        page.locator('[data-ph-plan="start"]').click()
        page.get_by_role("button", name="接受候选", exact=True).wait_for(timeout=60000)
        accepted_dialogs = []
        def accept_dialog(dialog):
            accepted_dialogs.append(dialog.message)
            dialog.accept()
        page.on("dialog", accept_dialog)
        page.get_by_role("button", name="接受候选", exact=True).click()
        page.get_by_role("button", name="最终确认保存", exact=True).wait_for(timeout=30000)
        assert wait_draft(page, lambda d: d["status"] == "approved")["status"] == "approved"
        # 首轮无知悉 -> 未决项 422 -> 用户确认后重试，不把 click 事件当 true。
        accepts = [c for c in calls[before:] if c[0] == "POST"
                   and urlparse(c[1]).path.endswith("/candidate/accept")]
        assert [c[2] for c in accepts] == [422, 200]
        assert len(accepted_dialogs) == 1
        page.get_by_role("button", name="最终确认保存", exact=True).click()
        wait_draft(page, lambda d: d["status"] == "confirmed", timeout=30)
        assert len(accepted_dialogs) == 2
        report = page.get_by_role("button", name="查看报告", exact=True)
        report.wait_for(timeout=30000)
        report.click()
        page.frame_locator('#report-panel-frame').locator('body').wait_for(timeout=30000)
        assert not e2e_env["page_errors"]
    finally:
        page.close()



def test_compact_agent_question_free_text_retry_and_refresh(e2e_env):
    """简略入口也在主输入回答；失败保留答案，刷新恢复同一 Run。"""
    page = e2e_env["context"].new_page()
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    calls = e2e_env["api_calls"]
    try:
        page.goto(BASE_PATH + "/pages/profile.html#planning", wait_until="commit")
        page.wait_for_selector("#planning-compact-input", timeout=30000)
        page.click("#planning-compact-rail-new")
        page.fill("#planning-compact-input", "给我一个行程推荐")
        page.click("#planning-compact-send")
        page.wait_for_selector(".agent-question", timeout=30000)
        page.reload(wait_until="commit")
        page.wait_for_selector(".agent-question", timeout=30000)
        before = len(calls)
        page.route("**/resume", lambda route: route.fulfill(
            status=503, content_type="application/json",
            body='{"code":"REQUEST_FAILED","message":"测试重试"}'))
        page.fill("#planning-compact-input", "西安市")
        page.click("#planning-compact-send")
        page.wait_for_selector(".agent-question-error:not(:empty)", timeout=10000)
        assert page.input_value("#planning-compact-input") == "西安市"
        page.unroute("**/resume")
        page.press("#planning-compact-input", "Enter")
        page.wait_for_function(
            "() => !document.querySelector('.agent-question') && "
            "document.querySelector('#planning-compact-messages').textContent.includes('已按西安市')",
            timeout=30000)
        requests = calls[before:]
        resumes = [c for c in requests if c[0] == "POST" and "/resume" in c[1]]
        assert [c[2] for c in resumes] == [503, 200]
        assert resumes[0][1] == resumes[1][1]  # 失败重试仍恢复同一 interaction
        assert not [c for c in requests if c[0] == "POST"
                    and urlparse(c[1]).path.endswith("/runs")]
        assert not e2e_env["page_errors"]
    finally:
        page.close()


def test_browser_rendering_safety(e2e_env):
    """B07-C18 渲染安全：Markdown 元素化 + XSS 载荷零执行（渲染路径未随 C19 改动）。"""
    context = e2e_env["context"]
    console_errors = e2e_env["console_errors"]
    page_errors = e2e_env["page_errors"]

    results = []

    def record(item, name, func):
        try:
            detail = func() or ""
            results.append((item, name, True, detail))
        except Exception as exc:  # noqa: BLE001 — 收集全部失败项后统一断言
            results.append((item, name, False, f"{type(exc).__name__}: {exc}"))

    XSS_PAYLOAD = ('<img src=x onerror="window.__e2eXss=1">'
                   '<script>window.__e2eXss2=1</script>')

    def assert_no_xss_execution(page_obj):
        assert page_obj.evaluate("window.__e2eXss === undefined"), (
            "onerror 内联脚本不得执行（XSS 载荷必须按纯文本呈现）"
        )
        assert page_obj.evaluate("window.__e2eXss2 === undefined"), (
            "<script> 载荷不得执行"
        )

    page = context.new_page()
    _attach_observers(page, console_errors, page_errors)
    try:
        # ── ㉑/㉒ 工作台：新 Thread → XSS 消息往返 ────────────────────
        def check_workbench_markdown_and_xss():
            page.goto(WORKBENCH_URL, wait_until="commit")
            page.wait_for_selector("#message-input:not([disabled])", timeout=30000)
            page.click("#new-thread-button")
            page.wait_for_function(
                "() => !document.querySelector('#message-input').disabled"
                " && document.querySelectorAll('#transcript .message').length === 0",
                timeout=30000,
            )
            page.fill("#message-input", XSS_PAYLOAD)
            page.click("#send-button")
            # 等终态重渲节点（排除流式占位：is-streaming 节点为 textContent
            # 增量态，marked 渲染发生在终态 loadTranscript 全量重渲后）。
            page.wait_for_selector(
                "#transcript .message.is-assistant:not(.is-streaming) .message-content",
                timeout=30000,
            )
            assert_no_xss_execution(page)
            # 用户消息：纯文本呈现（textContent 语义），零 img/script 元素。
            assert page.locator(
                "#transcript .message.is-user img").count() == 0, (
                "用户消息内不得出现 img 元素"
            )
            assert page.locator(
                "#transcript .message.is-user script").count() == 0, (
                "用户消息内不得出现 script 元素"
            )
            # assistant 回复：marked 渲染为元素节点，无 markdown 字面量。
            assert page.locator(
                "#transcript .message.is-assistant .message-content > p"
            ).count() >= 1, (
                "assistant 正文应渲染为 <p> 元素（marked 管线）；实际 transcript="
                + page.evaluate(
                    "() => document.getElementById('transcript').innerHTML"
                    ".slice(0, 500)")
            )
            body = page.locator(
                "#transcript .message.is-assistant .message-content"
            ).first.inner_text()
            assert "##" not in body and "**" not in body, (
                "assistant 正文不应残留 markdown 字面量"
            )
            return "assistant <p> 渲染无字面量；XSS 载荷零执行、零注入元素"

        record("㉑/㉒", "Markdown 安全渲染 + XSS 载荷安全（工作台）",
               check_workbench_markdown_and_xss)

        # ── ㉒b profile 简略入口 XSS（纯对话入口）────────────────────
        def check_profile_xss():
            page.goto(BASE_PATH + "/pages/profile.html#planning", wait_until="commit")
            page.click('li[data-section="planning"] a')
            page.wait_for_selector("#planning-compact-input", timeout=30000)
            page.fill("#planning-compact-input", XSS_PAYLOAD)
            page.click("#planning-compact-send")
            page.wait_for_selector(
                "#planning-compact-messages .planning-compact-message.assistant",
                timeout=30000,
            )
            assert_no_xss_execution(page)
            assert page.locator(
                "#planning-compact-messages .planning-compact-message.user img"
            ).count() == 0, "简略入口用户消息零 img 元素"
            assert page.locator(
                "#planning-compact-messages .planning-compact-message.user script"
            ).count() == 0, "简略入口用户消息零 script 元素"
            return "简略入口 XSS 载荷零执行、零注入元素"

        record("㉒b", "XSS 载荷安全（profile 简略入口）", check_profile_xss)

        # ── console/page 错误为零 ────────────────────────────────────
        def check_console_clean():
            assert console_errors == [], f"console JS 错误：{console_errors}"
            assert page_errors == [], f"page 错误：{page_errors}"
            return "console/page 错误均为 0"

        record("⑫b", "console/page 错误为零（独立旅程）", check_console_clean)
    finally:
        page.close()

    failures = [r for r in results if not r[2]]
    lines = [f"{item} {name}: {'PASS' if ok else 'FAIL ' + detail}"
             for item, name, ok, detail in results]
    print("\n".join(["", "渲染安全 E2E 检查项结果（脱敏摘要）："] + lines))
    assert not failures, (
        f"渲染安全浏览器 E2E 失败 {len(failures)}/{len(results)} 项：\n"
        + "\n".join(f"{item} {name}: {detail}" for item, name, _, detail in failures)
    )


def test_report_csp_allows_own_script_and_blocks_injected(e2e_env):
    """B07-C29 决定性证据：真实 CSP 头下「报告脚本放行、注入脚本被拒」。

    契约层只能证明**哈希取自常量**，证明不了浏览器真的照它执行——CSP
    写错、哈希对不上、头没送到，浏览器都会**静默拒掉**那段脚本：正文照常
    显示、交互全废，哪一层单测都发现不了。故用真实响应头 + 真实浏览器
    两侧各验一次：

    - 正例：报告自带的「收起全部」点得动（说明这段脚本被放行了）；
    - 反例：正文里塞进去的 ``<script>`` 与 ``onerror`` 一个都不执行。

    本例自起一个极小的静态服务器（只发这一个文件），不依赖应用栈，因此
    它验的是 CSP 本身而不是端点接线；端点接线由 api 层断言头值覆盖。
    """
    import http.server
    import threading

    from Agent.api_v1.routes import _report_csp
    from Agent.core.contracts import RevisionStatus
    from Agent.domain.itinerary.travel_planning import (
        CandidateItinerary,
        HeritageProjectProfile,
        InformationStatus,
        ItineraryDay,
        ItineraryRevision,
        ItineraryStop,
        LocationPrecision,
        LocationRef,
        LocationSource,
    )
    from Agent.infrastructure.rendering.html_report_renderer import (
        HtmlReportRenderer,
    )

    def _loc(name, lng, lat, region):
        return LocationRef(
            raw_text=name, name=name, longitude=lng, latitude=lat,
            admin_region=region, precision=LocationPrecision.EXACT,
            source=LocationSource.HERITAGE_DB,
        )

    origin = _loc("西安市", "108.94", "34.34", "陕西省西安市")
    itinerary = CandidateItinerary(
        itinerary_id="itin-csp", draft_id="draft-1", origin=origin,
        days=(
            ItineraryDay(
                day_index=1,
                stops=(
                    ItineraryStop(
                        heritage_id="heritage-1",
                        location=_loc("安塞腰鼓", "109.32", "36.86",
                                      "陕西省延安市"),
                        preference_priority="manual",
                    ),
                    ItineraryStop(
                        heritage_id="heritage-2",
                        location=_loc("临潼皮影戏", "109.21", "34.37",
                                      "陕西省西安市"),
                        preference_priority="manual",
                    ),
                ),
            ),
        ),
        profiles=(
            HeritageProjectProfile(
                heritage_id="heritage-1", name="安塞腰鼓",
                image_paths=("/media/heritage_images/ansaiyaogu/1.jpg",),
            ),
        ),
    )
    report = HtmlReportRenderer().render(ItineraryRevision(
        revision_id="rev-csp", itinerary_id="itin-csp", itinerary=itinerary,
        status=RevisionStatus.COMMITTED,
    )).content
    # 模拟「数据字段被突破」：往正文里塞可执行载荷。
    injected = (
        '<p>marker</p><script>window.__cspPwned = 1;</script>'
        '<img src=x onerror="window.__cspPwned2 = 1">'
    )
    payload = report.replace('<main class="report">',
                             '<main class="report">' + injected).encode("utf-8")
    csp = _report_csp()
    assert "'unsafe-inline'" not in csp.split("script-src")[1], (
        f"script-src 不得退回 unsafe-inline（会连注入一起放行）：{csp}"
    )

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler 约定
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", csp)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    browser = None
    try:
        browser = e2e_env["browser"].new_page()
        page_errors = []
        _attach_observers(browser, [], page_errors)
        browser.goto(
            f"http://127.0.0.1:{server.server_address[1]}/",
            wait_until="load",
        )
        browser.wait_for_timeout(300)
        # 正例：报告自身脚本被放行（折叠交互跑得起来）。
        browser.locator('[data-act="fold"]').click()
        browser.locator('[data-fold="1"].is-folded').first.wait_for(
            timeout=5000)
        # 反例：注入载荷一个都不执行。
        assert browser.evaluate("window.__cspPwned === undefined"), (
            "注入 <script> 竟然执行了——CSP 未按内容哈希放行"
        )
        assert browser.evaluate("window.__cspPwned2 === undefined"), (
            "注入 onerror 竟然执行了——CSP 未按内容哈希放行"
        )
        browser.close()
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001 — 收尾不因清理失败而掩盖主结果
                pass
        server.shutdown()


def test_report_download_is_the_report_not_the_current_view(e2e_env):
    """B07-C29 补充：下载件必须**就是这份报告**，不是用户当时的界面。

    真实踩过的坑：下载直接序列化 ``documentElement.outerHTML``，把运行期
    痕迹（折叠态 ``is-folded``、勾选态 ``is-done``、灯箱 ``is-open`` 与其
    里的无 ``src`` 的 ``<img>``、以及被脚本改写过的「收起全部」按钮文案）
    一并存进文件——下载下来打开，正文是折叠的，**第一眼看到的是空白**。
    「下载 = 拿到报告本身」这条产品语义必须由测试守住。
    """
    import re

    from Agent.core.contracts import RevisionStatus
    from Agent.domain.itinerary.travel_planning import (
        CandidateItinerary,
        HeritageProjectProfile,
        ItineraryDay,
        ItineraryRevision,
        ItineraryStop,
        LocationPrecision,
        LocationRef,
        LocationSource,
    )
    from Agent.infrastructure.rendering.html_report_renderer import (
        HtmlReportRenderer,
    )

    def _loc(name, lng, lat, region):
        return LocationRef(
            raw_text=name, name=name, longitude=lng, latitude=lat,
            admin_region=region, precision=LocationPrecision.EXACT,
            source=LocationSource.HERITAGE_DB,
        )

    itinerary = CandidateItinerary(
        itinerary_id="itin-dl", draft_id="draft-1",
        origin=_loc("西安市", "108.94", "34.34", "陕西省西安市"),
        days=(ItineraryDay(day_index=1, stops=(
            ItineraryStop(
                heritage_id="heritage-1",
                location=_loc("安塞腰鼓", "109.32", "36.86", "陕西省延安市"),
                preference_priority="manual",
            ),
            ItineraryStop(
                heritage_id="heritage-2",
                location=_loc("临潼皮影戏", "109.21", "34.37", "陕西省西安市"),
                preference_priority="manual",
            ),
        )),),
        profiles=(HeritageProjectProfile(
            heritage_id="heritage-1", name="安塞腰鼓",
            image_paths=("/media/heritage_images/ansaiyaogu/1.jpg",),
        ),),
    )
    report = HtmlReportRenderer().render(ItineraryRevision(
        revision_id="rev-dl", itinerary_id="itin-dl", itinerary=itinerary,
        status=RevisionStatus.COMMITTED,
    )).content

    import http.server
    import threading

    payload = report.encode("utf-8")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler 约定
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    browser = None
    try:
        browser = e2e_env["browser"].new_page()
        browser.goto(
            f"http://127.0.0.1:{server.server_address[1]}/", wait_until="load")
        browser.wait_for_timeout(200)
        # 制造运行期状态：折叠全部 → 勾选一条清单项 → 勾一条使返回顶部
        # 显形 → 按钮文案翻转。
        # B07-C37：原先这里开的是灯箱（点图集大图），图集与灯箱已随自包含
        # 方案整体下线，改用「勾选」制造第二类运行态——钩子换掉了，但
        # 本用例要验的东西没变：**下载件不得带上任何运行期痕迹**。
        browser.locator('[data-act="fold"]').click()
        browser.locator('[data-fold="1"].is-folded').first.wait_for(
            timeout=5000)
        browser.locator('[data-check]').first.click()
        browser.locator('[data-check]').first.wait_for(timeout=5000)
        with browser.expect_download() as info:
            browser.locator('[data-act="download"]').click()
        download = info.value
        assert download.suggested_filename.endswith(".html")
        with tempfile.TemporaryDirectory() as tmp:
            saved = Path(tmp) / "report.html"
            download.save_as(str(saved))
            text = saved.read_text(encoding="utf-8")
        # 运行期痕迹一个都不许出现在**元素**上。注意不能整串搜类名：
        # 脚本源码里本来就有 is-done/is-folded 字面量，那是文件该有的内容。
        assert not re.search(r'class="[^"]*\bis-folded\b', text), (
            "下载件带上了折叠态——打开就是空白页"
        )
        assert not re.search(r'class="[^"]*\bis-done\b', text), (
            "下载件带上了勾选态"
        )
        # B07-C37：返回顶部的运行态同理（`.is-on` 只在滚动后才出现）。
        assert not re.search(r'class="[^"]*\bis-on\b', text), (
            "下载件带上了返回顶部的显形态"
        )
        assert not re.search(r'aria-pressed="true"', text), (
            "下载件带上了运行期的勾选 ARIA 状态"
        )
        assert "收起全部" in text, "下载件的折叠按钮文案被停在了运行态"
        # 且报告本体完好：正文、结构、脚本都在。
        assert "逐日行程" in text and "安塞腰鼓" in text
        assert "<style" in text and "<script" in text
        browser.close()
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001 — 收尾不因清理失败而掩盖主结果
                pass
        server.shutdown()


def test_browser_interaction_suspend_resume(e2e_env):
    """B07-C22 二期主链：模型主动问 → 前端交互卡 → 挂起中刷新重建 →
    点选答 → resume 恢复流 → 终态正文。

    覆盖「agent 主动问、用户点选答、现场不丢」三要素（真实模型冒烟另行
    收口草稿实时更新）：fake 模型按输入分流（见 build_fake_model），
    拦截层与挂起/恢复语义由 contract 层固化，此处验证浏览器端到端链路。
    """
    context = e2e_env["context"]
    api_calls = e2e_env["api_calls"]
    call_start = len(api_calls)
    console_errors = e2e_env["console_errors"]
    page_errors = e2e_env["page_errors"]

    results = []

    def record(item, name, func):
        try:
            detail = func() or ""
            results.append((item, name, True, detail))
        except Exception as exc:  # noqa: BLE001 — 收集全部失败项后统一断言
            results.append((item, name, False, f"{type(exc).__name__}: {exc}"))

    def resume_posts():
        return [
            c for c in api_calls[call_start:]
            if c[0] == "POST" and "/resume" in urlparse(c[1]).path
        ]

    page = context.new_page()
    _attach_observers(page, console_errors, page_errors)
    try:
        # ── 一 模型主动问：触发消息 → Run 挂起 → 交互卡渲染 ──────────
        def check_model_asks():
            page.goto(WORKBENCH_URL, wait_until="commit")
            page.wait_for_selector(
                "#message-input:not([disabled])", timeout=30000)
            page.click("#new-thread-button")
            page.wait_for_function(
                "() => !document.querySelector('#message-input').disabled"
                " && document.querySelectorAll('#transcript .message').length === 0",
                timeout=30000,
            )
            page.fill("#message-input", "给我一个行程推荐")
            page.click("#send-button")
            page.wait_for_selector(".agent-question", timeout=30000)
            prompt = (
                page.locator(".agent-question-prompt").text_content() or ""
            )
            assert "哪个城市" in prompt, f"交互卡问题不符（实际 {prompt!r}）"
            options = page.locator(".agent-question-option")
            assert options.count() == 2, (
                f"应渲染 2 个点选项（实际 {options.count()}）"
            )
            assert options.nth(0).text_content().strip() == "西安市"
            assert options.nth(1).text_content().strip() == "宝鸡市"
            # 挂起即收起流式气泡：不残留半截回复节点
            assert page.locator(
                "#transcript .message.is-streaming").count() == 0
            return "Run 挂起；交互卡问题与 2 个选项渲染正确；流式气泡已收起"

        record("㉓", "模型主动问：交互卡点选渲染（C22 二期）", check_model_asks)

        # ── 二 挂起中刷新：runs/active 重建交互卡（现场不丢）─────────
        def check_refresh_rebuilds_card():
            page.reload(wait_until="commit")
            page.wait_for_selector(
                "#message-input:not([disabled])", timeout=30000)
            page.wait_for_selector(".agent-question", timeout=30000)
            prompt = (
                page.locator(".agent-question-prompt").text_content() or ""
            )
            assert "哪个城市" in prompt, (
                f"刷新后交互卡未重建（实际 {prompt!r}）"
            )
            assert page.locator(".agent-question-option").count() == 2
            return "刷新后经 runs/active pending_interaction 重建交互卡"

        record("㉔", "挂起中刷新：交互卡重建、现场不丢（C22 二期）",
               check_refresh_rebuilds_card)

        # ── 三 点选答：resume 提交 → 恢复流 → 终态正文 ───────────────
        def check_click_answer_resumes():
            page.locator(".agent-question-option").first.click()
            page.wait_for_function(
                """() => {
                    const msgs = document.querySelectorAll(
                        '#transcript .message.is-assistant .message-content');
                    const last = msgs[msgs.length - 1];
                    return last && last.textContent.includes('西安市');
                }""",
                timeout=30000,
            )
            assert len(resume_posts()) == 1, (
                f"点选答应恰好 1 次 resume 提交（实际 {len(resume_posts())}）"
            )
            # 终态收尾：交互卡随 done 清除（点选后先呈已答态、终态后收起，
            # 已答历史由 Transcript 承载——此为前端设计语义）。
            assert page.locator(".agent-question").count() == 0, (
                "终态后交互卡应收尾清除"
            )
            assert page.locator(
                "#transcript .message.is-streaming").count() == 0, (
                "终态后不应残留流式节点"
            )
            return "点选即答 1 次 resume；恢复流终态正文回显选项；卡片随终态收起"

        record("㉕", "用户点选答：resume 恢复流到终态（C22 二期）",
               check_click_answer_resumes)

        # ── 四 console/page 错误为零 ─────────────────────────────────
        def check_console_clean():
            assert console_errors == [], f"console JS 错误：{console_errors}"
            assert page_errors == [], f"page 错误：{page_errors}"
            return "console/page 错误均为 0"

        record("⑫c", "console/page 错误为零（交互旅程）", check_console_clean)
    finally:
        page.close()

    failures = [r for r in results if not r[2]]
    lines = [f"{item} {name}: {'PASS' if ok else 'FAIL ' + detail}"
             for item, name, ok, detail in results]
    print("\n".join(["", "交互 E2E 检查项结果（脱敏摘要）："] + lines))
    assert not failures, (
        f"交互浏览器 E2E 失败 {len(failures)}/{len(results)} 项：\n"
        + "\n".join(f"{item} {name}: {detail}" for item, name, _, detail in failures)
    )
