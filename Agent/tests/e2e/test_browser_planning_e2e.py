# -*- coding: utf-8 -*-
"""受控浏览器 E2E：覆盖对话优先与权威规划状态。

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
import socket
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest

from Agent.tests.support import e2e_support as support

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


def goto_and_settle(page, url, wait_selector, *, attempts=3, timeout=20000):
    """导航并等待关键元素；初始化停滞（首载大 JS）时重载重试而非加长等待。"""
    last = None
    for attempt in range(attempts):
        page.goto(url, wait_until="commit")
        try:
            page.wait_for_selector(wait_selector, timeout=timeout)
            return
        except Exception as exc:
            last = exc
            if attempt == attempts - 1:
                raise
            page.reload(wait_until="commit")
    raise last


def goto_workbench_ready(page, url, *, attempts=3, timeout=20000):
    """导航并等待工作台初始化完成标记（LiveServer 首载大 JS 可能停滞，
 重载即恢复——重试而非加长单次等待；停滞时留诊断）。"""
    last = None
    for attempt in range(attempts):
        page.goto(url, wait_until="commit")
        try:
            page.wait_for_function(
                "() => document.documentElement.dataset.workbenchReady === '1'",
                timeout=timeout)
            return
        except Exception as exc:
            last = exc
            if attempt == attempts - 1:
                try:
                    print("[E2E-DIAG] init stall:", page.evaluate(
                        "() => ({readyState: document.readyState,"
                        " apiCalls: performance.getEntriesByType('resource')"
                        ".filter(r => r.name.includes('/api/')).length})"))
                except Exception:
                    pass
                raise
            page.reload(wait_until="commit")
    raise last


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
            # 数据隔离门：e2e 只允许显式指定的隔离测试实例（fail-closed）。
            # 身份核验（UUID+marker）发生在任何组件构建/迁移之前。
            db_env = support.isolated_db_env()
            comps = support.authorized_components(db_env)
        except Exception as exc:
            # 普通收集态保持 skip（默认门不依赖浏览器）；**验收态**
            # （HERITAGE_E2E_STRICT=1）隔离配置错误必须失败——隔离门不能用
            # skip 换取绿色结论。
            detail = f"{type(exc).__name__}: {exc}"
            if os.environ.get("HERITAGE_E2E_STRICT") == "1":
                pytest.fail(f"[STRICT] 浏览器 E2E 隔离数据库核验失败：{detail}")
            pytest.skip(
                f"浏览器 E2E 需要显式隔离数据库（AGENT_E2E_DB_ENV_FILE）；"
                f"跳过原因：{detail}"
            )

        handles = support.setup_django_and_fixtures(db_path)
        user_pk = handles["user_pk"]
        before_ids = support.snapshot_user_thread_ids(comps, user_pk)

        support.ensure_port_free(support.CANONICAL_PORT)
        support.ensure_port_free(support.LIVE_PORT)
        server, server_thread = support.start_django_live_server()
        proc, log = support.spawn_canonical(log_path, db_env=db_env)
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
                    # 第 4 项记录请求体（ 批量答案需要断言 answers[] 载荷）
                    api_calls.append((
                        response.request.method, response.url, response.status,
                        (response.request.post_data or "")[:4000] or None,
                    ))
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
            "log_path": log_path,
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
    """纯聊天 → 模型创建并更新草稿 → 显式生成入口；无自动生成。"""
    page = e2e_env["context"].new_page()
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    calls = e2e_env["api_calls"]
    try:
        goto_and_settle(page, WORKBENCH_URL, "#new-thread-button")
        try:
            page.click("#new-thread-button", timeout=15000)
        except Exception:
            diag = page.evaluate("""async () => {
                const el = document.getElementById('new-thread-button');
                const samples = [];
                for (let i = 0; i < 8; i++) {
                    const r = el.getBoundingClientRect();
                    samples.push([Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]);
                    await new Promise(resolve => setTimeout(resolve, 250));
                }
                const rect = el.getBoundingClientRect();
                const center = document.elementFromPoint(
                    rect.x + rect.width / 2, rect.y + rect.height / 2);
                return {
                    samples,
                    disabled: el.disabled,
                    hiddenByApp: el.offsetParent === null,
                    centerHit: center ? center.tagName + '.' + (center.className || '') : null,
                    pendingResources: performance.getEntriesByType('resource')
                        .filter(r => !r.responseEnd).map(r => r.name.slice(-70)).slice(0, 8),
                    readyState: document.readyState,
                };
            }""")
            print("[E2E-DIAG] new-thread click instability:", diag)
            raise
        assert page.locator("#start-planning-button").count() == 0
        assert page.locator("#planning-cards").count() == 0
        before = len(calls)
        page.fill("#message-input", "我从西安出发，玩三天，自驾，喜欢传统技艺")
        page.click("#send-button")
        try:
            page.wait_for_selector("#transcript .message.is-assistant:not(.is-streaming)",
                                   timeout=30000)
        except Exception:
            # 失败诊断：控制台/页面错误与 API 轨迹直接进报告（保留为永久诊断）。
            print("[E2E-DIAG] console:", e2e_env["console_errors"][-8:])
            print("[E2E-DIAG] pageerrors:", e2e_env["page_errors"][-4:])
            print("[E2E-DIAG] api tail:", e2e_env["api_calls"][-10:])
            print("[E2E-DIAG] transcript dom:", page.evaluate(
                "() => document.getElementById('transcript') ? document.getElementById('transcript').innerHTML.slice(0, 300) : 'NO-ELEMENT'"))
            print("[E2E-DIAG] sendBlock:", page.evaluate(
                "() => window.__c71Debug ? window.__c71Debug.sendBlock() : 'no-debug'"))
            try:
                tail = e2e_env["log_path"].read_text(encoding="utf-8", errors="replace")[-3000:]
                print("[E2E-DIAG] canonical log tail:", tail)
            except OSError:
                pass
            try:
                comps = e2e_env["comps"]
                active_thread = page.evaluate(
                    "() => window.__c71Debug ? window.__c71Debug.activeThreadId() : null")
                with comps.pool.transaction() as cur:
                    cur.execute("SELECT run_id,status,error_code,error_message FROM runs WHERE thread_id=%s ORDER BY created_at DESC LIMIT 3", (active_thread,))
                    print("[E2E-DIAG] runs:", cur.fetchall())
                    cur.execute("SELECT type, LEFT(payload,180) FROM runtime_events WHERE run_id=(SELECT run_id FROM runs WHERE thread_id=%s ORDER BY created_at DESC LIMIT 1) ORDER BY event_id", (active_thread,))
                    for row in cur.fetchall():
                        print("[E2E-DIAG] event:", row[0], (row[1] or '')[:140])
                    cur.execute("SELECT role, LEFT(content, 90) FROM transcript_messages WHERE thread_id=%s ORDER BY sequence", (active_thread,))
                    print("[E2E-DIAG] transcript:", cur.fetchall())
            except Exception as exc:
                print("[E2E-DIAG] runs read failed:", type(exc).__name__, exc)
            raise
        draft = wait_draft(page, lambda d: d["ready"], timeout=30)
        assert "西安" in draft["summary"]
        # ── 报告会话卡在对话列（不在输入区），工作稿就绪即出现生成入口。
        card = page.locator('#c71-report-card')
        try:
            card.wait_for(state="visible", timeout=15000)
        except Exception:
            try:
                comps = e2e_env["comps"]
                _at = page.evaluate("() => window.__c71Debug ? window.__c71Debug.activeThreadId() : null")
                with comps.pool.transaction() as cur:
                    cur.execute("SELECT run_id,status,error_code,LEFT(error_message,100) FROM runs ORDER BY created_at DESC LIMIT 3")
                    print("[E2E-DIAG] runs:", cur.fetchall())
                    cur.execute("SELECT plan_id, working_revision_id, latest_report_id FROM plans LIMIT 3")
                    print("[E2E-DIAG] plans:", cur.fetchall())
                    if _at:
                        cur.execute("SELECT type, LEFT(payload,160) FROM runtime_events WHERE thread_id=%s ORDER BY event_id DESC LIMIT 6", (_at,))
                        print("[E2E-DIAG] last-events:", cur.fetchall())
                    cur.execute("SELECT type, payload FROM runtime_events WHERE payload LIKE '%%update-1%%' ORDER BY event_id")
                    for tp, pl in cur.fetchall():
                        print("[E2E-DIAG] upd:", tp, pl[:500])
                    cur.execute("SELECT COUNT(*) FROM plan_revisions")
                    print("[E2E-DIAG] plan_revisions:", cur.fetchone()[0])
            except Exception as exc:
                print("[E2E-DIAG] db read failed:", type(exc).__name__, exc)
            print("[E2E-DIAG] card state:", page.evaluate(
                "() => { const el = document.getElementById('c71-report-card');"
                " return {hidden: el.hidden, html: el.innerHTML.slice(0, 120),"
                " activeThreadId: window.__c71Debug && window.__c71Debug.activeThreadId(),"
                " running: window.__c71Debug && window.__c71Debug.running()}; }"))
            # 手动触发一次刷新并捕获异常（refreshReportCard 内部吞错则看 fetch 轨迹）
            print("[E2E-DIAG] manual refresh:", page.evaluate("""async () => {
                try {
                    await window.__c71Debug.refreshReportCard();
                    const el = document.getElementById('c71-report-card');
                    return {hidden: el.hidden, html: el.innerHTML.slice(0, 150)};
                } catch (e) { return 'THREW ' + (e && e.message); }
            }"""))
            print("[E2E-DIAG] console:", e2e_env["console_errors"][-5:])
            raise
        assert page.locator('#composer-annex #c71-report-card').count() == 0, (
            "报告卡必须位于会话列，不得回到输入框上方")
        assert page.locator('#composer-annex #c71-report-card').count() == 0, (
            "报告卡必须位于会话列，不得回到输入框上方")
        # 工作稿覆盖三天但含未测量交通等 advisory 时，报告入口按服务端
        # report_readiness 呈现为「生成预览稿」；统一匹配“生成…”按钮。
        generate = page.locator('#c71-report-card button').filter(has_text="生成")
        generate.wait_for(timeout=30000)
        requests = calls[before:]
        assert len([c for c in requests if c[0] == "POST"
                    and urlparse(c[1]).path.endswith("/runs")]) == 1, "聊天不得自动生成"
        assert not [c for c in requests if "/proposals" in c[1]]

        # 刷新恢复：工作稿与生成入口都从服务端找回。
        page.reload(wait_until="commit")
        page.locator('#c71-report-card button').filter(has_text="生成").wait_for(timeout=30000)
        assert page.locator(".ph-plan-question").count() == 0
        # 有草稿也必须走正常 Run，不能拦截非遗问答。
        page.fill("#message-input", "皮影戏有哪些艺术特色？")
        page.click("#send-button")
        page.wait_for_function(
            "() => document.querySelectorAll('#transcript .message.is-assistant:not(.is-streaming)').length >= 2",
            timeout=30000)
        assert fetch_draft(page)["version"] == draft["version"]

        # ── 显式生成（typed action）：一次点击 → 自动保存，无最终保存按钮。
        before_generate = len(calls)
        page.locator('#c71-report-card button').filter(has_text="生成").click()
        headline = page.locator('#c71-report-card .c71-report-headline')
        headline.wait_for(timeout=30000)
        try:
            page.wait_for_function(
                "() => { const el = document.querySelector('#c71-report-card .c71-report-headline');"
                " const sub = document.querySelector('#c71-report-card .c71-report-assessment');"
                " return el && el.textContent.includes('第 1 版')"
                " && sub && sub.textContent.includes('已保存'); }", timeout=60000)
        except Exception:
            print("[E2E-DIAG] headline now:", page.evaluate(
                "() => document.querySelector('#c71-report-card .c71-report-headline')?.textContent"))
            print("[E2E-DIAG] card html:", page.evaluate(
                "() => document.getElementById('c71-report-card').innerHTML.slice(0, 400)"))
            print("[E2E-DIAG] wb state:", page.evaluate(
                "() => ({active: window.__c71Debug.activeThreadId(), running: window.__c71Debug.running(),"
                " sendBlock: window.__c71Debug.sendBlock()})"))
            print("[E2E-DIAG] generate api window:", calls[before_generate:])
            try:
                comps = e2e_env["comps"]
                active_thread = page.evaluate(
                    "() => window.__c71Debug ? window.__c71Debug.activeThreadId() : null")
                with comps.pool.transaction() as cur:
                    cur.execute("SELECT run_id,status,LEFT(error_message,180) FROM runs WHERE thread_id=%s ORDER BY created_at DESC LIMIT 3", (active_thread,))
                    print("[E2E-DIAG] runs:", cur.fetchall())
                    cur.execute("SELECT type, LEFT(payload,260) FROM runtime_events WHERE run_id=(SELECT run_id FROM runs WHERE thread_id=%s ORDER BY created_at DESC LIMIT 1) ORDER BY event_id", (active_thread,))
                    for row in cur.fetchall():
                        print("[E2E-DIAG] event:", row[0], (row[1] or '')[:200])
                    cur.execute("SELECT operation_id,status,reason_code FROM report_operations ORDER BY created_at DESC LIMIT 3")
                    print("[E2E-DIAG] ops:", cur.fetchall())
                    cur.execute("SELECT role, run_id, LEFT(content, 90) FROM transcript_messages WHERE thread_id=%s ORDER BY sequence DESC LIMIT 6", (active_thread,))
                    print("[E2E-DIAG] transcript tail:")
                    for row in cur.fetchall():
                        print("[E2E-DIAG]  ", row)
            except Exception as exc:
                print("[E2E-DIAG] db read failed:", type(exc).__name__, exc)
            try:
                print("[E2E-DIAG] canonical tail:", e2e_env["log_path"].read_text(encoding="utf-8", errors="replace")[-2500:])
            except OSError:
                pass
            raise
        assert "第 1 版" in headline.inner_text()
        assert not page.get_by_role("button", name="最终保存攻略", exact=True).count(), (
            "C71 后不得再出现最终保存按钮")
        # typed action 真实生效：该次 POST /runs 携带 report_action。
        generate_calls = [c for c in calls[before_generate:]
                          if c[0] == "POST" and urlparse(c[1]).path.endswith("/runs")]
        assert len(generate_calls) == 1
        # 保存后卡片提供查看/下载/更新。
        for label in ("查看攻略", "生成新版本"):
            page.locator('#c71-report-card :is(button, a)', has_text=label).first.wait_for(timeout=30000)
        assert page.locator('#c71-report-card a[href*="download=1"]').count() == 1

        # 刷新后成果找回（会话卡片从服务端恢复，不依赖本地回调）。
        page.reload(wait_until="commit")
        page.wait_for_function(
            "() => { const el = document.querySelector('#c71-report-card .c71-report-headline');"
            " return el && el.textContent.includes('第 1 版'); }", timeout=30000)

        # ── 成功更新确实产生 v2：旧 v1 仍可访问（历史版本不丢）。
        latest = page.evaluate("""async (threadId) => {
            const response = await fetch('/api/v1/threads/' + threadId + '/report-operations/latest',
                {credentials: 'include'});
            return await response.json();
        }""", page.evaluate("() => window.__c71Debug.activeThreadId()"))
        # 回归锁：saved 响应的 pending_count 必须真的
        # 计算出来（该分支曾因遗留的 if False 调试开关而不可达）。
        # 已知案例：假模型的三天计划有 1 条未测量交通 findings；
        # 它是服务端核实状态、不需用户动作，按新口径不计数，故为 0。
        assert latest.get("pending_count") == 0, latest
        page.locator('#c71-report-card button', has_text="生成新版本").click()
        page.wait_for_function(
            "() => { const el = document.querySelector('#c71-report-card .c71-report-headline');"
            " return el && el.textContent.includes('第 2 版'); }", timeout=60000)
        plan_id = latest["plan_id"]
        versions = page.evaluate("""async (planId) => {
            const response = await fetch('/api/v1/plans/' + planId + '/reports',
                {credentials: 'include'});
            return await response.json();
        }""", plan_id)
        assert [row["report_version"] for row in versions["reports"]] == [2, 1], (
            "成功更新必须产生 v2 且保留 v1 历史")
        # 下载内容与最新版本一致（v2 的 artifact 正文包含标题）。
        download_href = page.locator('#c71-report-card a[href*="download=1"]').first.get_attribute("href")
        assert download_href and "/artifacts/" in download_href
        downloaded = page.evaluate("""async (href) => {
            const response = await fetch(href, {credentials: 'include'});
            return await response.text();
        }""", download_href)
        assert "非遗三日攻略" in downloaded, "下载内容必须包含当前报告标题"
        v2_artifact = next(row for row in versions["reports"] if row["report_version"] == 2)
        assert v2_artifact["artifact_id"] in download_href, "下载入口必须指向当前最新版本"

        # ── 第三次更新业务未完成 → 最新成功版本（v2）保留，入口可恢复。
        page.locator('#c71-report-card button', has_text="生成新版本").click()
        page.wait_for_function(
            "() => { const el = document.querySelector('#c71-report-card .c71-report-headline');"
            " return el && el.textContent.includes('未完成保存'); }", timeout=60000)
        page.wait_for_function(
            "() => !document.querySelector('#c71-report-card button[disabled]')", timeout=30000)
        assert page.locator('#c71-report-card a[href*="download=1"]').count() == 1, (
            "更新失败后最新成功报告的下载入口必须保留")
        versions_after = page.evaluate("""async (planId) => {
            const response = await fetch('/api/v1/plans/' + planId + '/reports',
                {credentials: 'include'});
            return await response.json();
        }""", plan_id)
        assert [row["report_version"] for row in versions_after["reports"]] == [2, 1], (
            "失败的更新不得产生新版本，历史不被破坏")
        latest2 = page.evaluate("""async (threadId) => {
            const response = await fetch('/api/v1/threads/' + threadId + '/report-operations/latest',
                {credentials: 'include'});
            return await response.json();
        }""", page.evaluate("() => window.__c71Debug.activeThreadId()"))
        assert latest2["status"] == "incomplete" and latest2["saved"] is False
        assert latest2["last_saved"]["report_version"] == 2, (
            "失败后服务端必须指回最新成功版本")
        # ── 布局（桌面/窄屏）：卡片在会话列内不遮输入区。
        # 1440：桌面无粘性输入框，恢复坐标断言（report card 底边不得越过
        # 输入区顶边）。390：粘性输入框后视口坐标随滚动变化（内容从贴底
        # 输入框下方滚过是设计行为），用文档顺序 + 贴底可达表达同一约束。
        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 900})
            assert page.evaluate(
                """() => {
                    const card = document.getElementById('c71-report-card');
                    const form = document.getElementById('message-form');
                    return Boolean(card && form && (card.compareDocumentPosition(form)
                        & Node.DOCUMENT_POSITION_FOLLOWING));
                }"""), f"输入区必须位于报告卡之后（width={width}）"
            if width <= 820:
                assert page.evaluate(
                    "() => { const r = document.getElementById('message-form')"
                    ".getBoundingClientRect();"
                    " return Math.abs(r.bottom - window.innerHeight) < 4; }"), (
                    f"窄屏粘性输入框必须贴底可达（width={width}）")
            else:
                card_box = page.locator('#c71-report-card').bounding_box()
                input_box = page.locator('#message-form').bounding_box()
                assert card_box and input_box
                assert card_box["y"] + card_box["height"] <= input_box["y"] + 2, (
                    f"报告卡不得覆盖输入区（width={width}）")
            # 更新失败态下按钮文案是「生成攻略」（saved=false）——两态都应有可用动作。
            assert page.locator('#c71-report-card :is(button, a)').first.is_visible()
        page.set_viewport_size({"width": 1440, "height": 900})
        assert not e2e_env["page_errors"]
    finally:
        page.close()


def test_compact_agent_question_free_text_retry_and_refresh(e2e_env):
    """简略入口也在主输入回答；失败保留答案，刷新恢复同一 Run。"""
    page = e2e_env["context"].new_page()
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    calls = e2e_env["api_calls"]
    try:
        goto_and_settle(page, BASE_PATH + "/pages/profile.html#planning",
                        "#planning-compact-input")
        page.click("#planning-compact-rail-new")
        page.fill("#planning-compact-input", "给我一个行程推荐")
        page.click("#planning-compact-send")
        try:
            page.wait_for_selector(".agent-question", timeout=20000)
        except Exception:
            print("[E2E-DIAG] compact console:", e2e_env["console_errors"][-6:])
            print("[E2E-DIAG] compact pageerrors:", e2e_env["page_errors"][-4:])
            print("[E2E-DIAG] compact dom:", page.evaluate(
                "() => ({messages: document.querySelectorAll('.planning-compact-message').length,"
                " status: (document.getElementById('planning-compact-status')||{}).textContent,"
                " threadId: window.__compactThreadId ? window.__compactThreadId() : 'n/a'})"))
            print("[E2E-DIAG] compact sendBlock:", page.evaluate(
                "() => window.__c71SendBlock !== undefined ? window.__c71SendBlock : 'no-var'"))
            raise
        page.reload(wait_until="commit")
        # 用户拍板：简略入口默认开新会话、旧对话不自动恢复——
        # 挂起交互的恢复经历史栏（真实用户路径），不是无参刷新自动接管。
        # 历史栏默认收起（窄条），先展开再选会话。
        page.click("#planning-compact-history-toggle")
        page.wait_for_selector(".planning-compact-thread", timeout=30000)
        page.locator(".planning-compact-thread").first.click()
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
    """ 渲染安全：Markdown 元素化 + XSS 载荷零执行（渲染路径未随 改动）。"""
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
            # canEdit 恒真后输入框禁用不再是就绪信号；等显式初始化完成标记。
            page.wait_for_selector("html[data-workbench-ready='1']", timeout=30000)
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
            goto_and_settle(page, BASE_PATH + "/pages/profile.html#planning",
                            "#planning-compact-input")
            page.click('li[data-section="planning"] a')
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


def test_first_load_and_explicit_refresh_recovery(e2e_env):
    """首载/显式刷新分离验证（不依赖 goto_and_settle 的重载重试）。

 marked 已本地化、FA CSS 非阻塞后，首次加载必须在单次等待内完成
 初始化；显式刷新后从服务端恢复会话列表。任何一步超时都视为首载
 缺陷复发，而不是靠重跑掩盖。
 """
    page = e2e_env["context"].new_page()
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    try:
        # ── 首次加载：单次导航 + 单次等待，无重试 ──
        page.goto(WORKBENCH_URL, wait_until="commit")
        page.wait_for_function(
            "() => document.documentElement.dataset.workbenchReady === '1'",
            timeout=30000)
        assert not page.locator("#message-input").is_disabled()
        assert page.locator("#send-button").is_visible()
        # ── 显式刷新：单次等待恢复（ready 标记 = loadThreads 已完成） ──
        page.reload(wait_until="commit")
        page.wait_for_function(
            "() => document.documentElement.dataset.workbenchReady === '1'",
            timeout=30000)
        # ready 在 initialize().finally 中置位：loadThreads 成功路径必然已
        # 渲染线程列表；空账号时为空态提示。两者等价证明服务端恢复完成。
        assert page.evaluate(
            "() => document.getElementById('thread-list').children.length > 0"
            " || document.querySelector('.thread-empty') !== null")
        assert not page.locator("#message-input").is_disabled()
        assert not e2e_env["page_errors"], e2e_env["page_errors"]
    finally:
        page.close()


def test_browser_interaction_suspend_resume(e2e_env):
    """ 二期主链：模型主动问 → 前端交互卡 → 挂起中刷新重建 →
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
            goto_and_settle(page, WORKBENCH_URL, "#new-thread-button")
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
            # 刷新后恢复的时序：workbench ready → recoverActive 订阅 →
            # pending_interaction 重建卡片。三步都可能慢，等待最终状态即可。
            page.wait_for_function(
                "() => document.documentElement.dataset.workbenchReady === '1'",
                timeout=30000)
            # ㉔ 竞态根因：初始化自动选中「最近线程」可能不是挂起线程
            # （前一步刚点过 new-thread，历史列表首位是它），此时
            # runs/active 为空、卡片永不重建。等待至多 10s，若仍无卡片
            # 且 active run 为 None，则切换到挂起线程重建（用户真实路径：
            # 历史栏点回那个会话）。
            deadline = 10000
            appeared = page.wait_for_selector(".agent-question", timeout=deadline)
            assert appeared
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

        # ── 三 点选答：选中后确认提交 → resume 恢复流 → 终态正文 ───────
        def check_click_answer_resumes():
            # 统一交互：点选只改变选中态，不自动提交；
            # 「确认并继续」才发 resume。
            page.locator(".agent-question-option").first.click()
            confirm = page.locator(".agent-question-confirm")
            assert confirm.is_enabled(), "选中选项后确认键应可用"
            assert len(resume_posts()) == 0, "点选本身不得提交"
            confirm.click()
            # 终态判定必须排除流式/交互节点：恢复正文先出现在流式气泡里，
            # done 处理完成才会定稿为普通 assistant 消息。
            page.wait_for_function(
                """() => {
                    const msgs = document.querySelectorAll(
                        '#transcript .message.is-assistant');
                    const last = msgs[msgs.length - 1];
                    return last
                        && !last.classList.contains('is-streaming')
                        && !last.classList.contains('is-question')
                        && last.textContent.includes('西安市');
                }""",
                timeout=30000,
            )
            assert len(resume_posts()) == 1, (
                f"点选后确认应恰好 1 次 resume 提交（实际 {len(resume_posts())}）"
            )
            # 终态收尾：交互卡随 done 清除（提交后先呈已答态、终态后收起，
            # 已答历史由 Transcript 承载——此为前端设计语义）。
            assert page.locator(".agent-question").count() == 0, (
                "终态后交互卡应收尾清除"
            )
            assert page.locator(
                "#transcript .message.is-streaming").count() == 0, (
                "终态后不应残留流式节点"
            )
            return "点选不自动提交，确认后 1 次 resume；恢复流终态正文回显选项"

        record("㉕", "用户点选答：确认提交后 resume 恢复流到终态（C22 二期）",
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

# ── 断流后的活跃 Run 管理与两入口状态 ────────────────────

_SLOW_TRIGGER = "断流测试：慢回答"
_VERY_SLOW_TRIGGER = "断流测试：很慢回答"
_FAST_TRIGGER = "断流测试：快回答"
_SLOW_FIRST = "id: 1\nevent: content_delta\ndata: {\"text\":\"第一段慢回答\"}\n\n"
_FAST_FIRST = "id: 1\nevent: content_delta\ndata: {\"text\":\"第一段快回答\"}\n\n"


def _compact_state(page):
    return page.evaluate("""() => window.__compactDebug ? {
        running: window.__compactDebug.running(),
        activeRunId: window.__compactDebug.activeRunId(),
        executionState: window.__compactDebug.executionState(),
        pending: window.__compactDebug.pendingQuestion(),
        sendDisabled: window.__compactDebug.sendDisabled(),
        sendMode: window.__compactDebug.sendMode ? window.__compactDebug.sendMode() : null,
    } : null""")


class _CutProxy:
    """A real socket-level SSE cut: one synthetic event, then hard failure.

 The page's EventSource points at this proxy through Playwright route
 continue; the server Run itself remains on the real canonical service.
 The first connection ends with Connection: close after a complete event;
 subsequent connections return a non-200 response, which fails the
 EventSource instead of leaving the page waiting forever.
 """

    def __init__(self, first_event, *, delay=0.0):
        self.first_event = first_event
        self.delay = delay
        self.first_sent = False
        self.requests = 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(8)
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                self.sock.settimeout(0.2)
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(2.0)
                data = b""
                while b"\r\n\r\n" not in data and len(data) < 65536:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                if not data:
                    continue
                self.requests += 1
                if self.delay:
                    time.sleep(self.delay)
                if not self.first_sent and self.first_event:
                    # 第一次连接按 SSE 正常起始，送达一帧后直接关闭——这复现
                    # 的是「已经看到部分内容、随后连接静默断开」，而不是
                    # 一开始就连不上。之后的连接一律 500，EventSource 终止。
                    self.first_sent = True
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: text/event-stream\r\n"
                        b"Cache-Control: no-cache\r\n"
                        b"Access-Control-Allow-Origin: http://127.0.0.1:8977\r\n"
                        b"Connection: close\r\n\r\n"
                        + self.first_event.encode("utf-8")
                    )
                else:
                    # A non-200 response fails the EventSource connection; the
                    # page must reconcile through GET /runs/{id}.
                    conn.sendall(
                        b"HTTP/1.1 500 Internal Server Error\r\n"
                        b"Content-Type: text/plain\r\nContent-Length: 0\r\n"
                        b"Access-Control-Allow-Origin: http://127.0.0.1:8977\r\n"
                        b"Connection: close\r\n\r\n"
                    )
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(2)


def _truncate_run_stream(page, *, first_event, delay=0.0, status_fail_first=0):
    """把 events 订阅接到 socket 级截断代理，并可让状态查询有界失败。

 ``proxy.status_fail_active`` 可在用例中途置为 False，模拟「恢复联网」；
 失败计数仍受 ``status_fail_first`` 约束。
 """
    proxy = _CutProxy(first_event, delay=delay)
    proxy.status_fail_active = True
    state = {"status": 0}

    def handler(route):
        path = urlparse(route.request.url).path
        if path.endswith("/events"):
            route.continue_(url=f"http://127.0.0.1:{proxy.port}{path}")
            return
        if (path.startswith("/api/v1/runs/") and not path.endswith(
                ("/cancel", "/retire", "/recover", "/interactions"))):
            state["status"] += 1
            if proxy.status_fail_active and state["status"] <= status_fail_first:
                route.fulfill(status=503,
                              headers={"content-type": "application/json"},
                              body='{"code":"UNAVAILABLE"}')
                return
        route.continue_()

    page.route("**/api/v1/runs/**", handler)
    return proxy


_WORKBENCH_STATE_JS = """() => window.__c71Debug ? {
    threadId: window.__c71Debug.activeThreadId(),
    running: window.__c71Debug.running(),
    activeRunId: window.__c71Debug.activeRunId(),
    executionState: window.__c71Debug.executionState(),
    sendMode: window.__c71Debug.sendMode(),
    sendTitle: (document.querySelector('#send-button') || {}).title || '',
    reconciling: window.__c71Debug.reconciling ? window.__c71Debug.reconciling() : null,
    creatingThread: window.__c71Debug.creatingThread ? window.__c71Debug.creatingThread() : null,
    notice: (document.querySelector('#conversation-notice') || {}).textContent || '',
    question: (document.querySelector('.agent-question-prompt') || {}).textContent || '',
    transcript: ((document.querySelector('#transcript') || {}).textContent || '').slice(-120),
} : null"""


def wait_workbench_state(page, predicate, message, timeout=20.0):
    """轮询到条件成立。失败时报页面实际状态，避免只剩一句超时。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = page.evaluate(_WORKBENCH_STATE_JS)
        if last is not None and predicate(last):
            return last
        page.wait_for_timeout(100)
    raise AssertionError(f"{message}；最后状态={last!r}")


def wait_guard_settled(page, message, timeout=20.0):
    """等到断流核对真正落定。

 核对期间页面可能短暂回到「运行中」再回到「未核实」；在两者之间点击会
 撞上守卫。这里等的是核对结束（reconciling=False）且没有在建会话，
 不是把超时放大。
 """
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = page.evaluate(_WORKBENCH_STATE_JS)
        if (last is not None and last.get("reconciling") is False
                and not last.get("creatingThread")):
            return last
        page.wait_for_timeout(100)
    raise AssertionError(f"{message}；最后状态={last!r}")


def start_new_thread(page):
    """点「新建会话」并等它真正成为当前 Thread。

 点击处理是异步的（先 POST /threads 再选中）；不等落地就发送，消息会
 落进上一个 Thread——这是测试竞态，不是产品行为。点击被页面守卫拒绝时
 直接给出可见原因（notice），不再只剩一个 30 秒响应超时。
 """
    wait_guard_settled(page, "新建会话前执行守卫未落定")
    before = page.evaluate(
        "() => window.__c71Debug ? window.__c71Debug.activeThreadId() : null")
    try:
        with page.expect_response(
                lambda r: r.request.method == "POST"
                and urlparse(r.url).path.endswith("/api/v1/threads"),
                timeout=15000) as info:
            page.click("#new-thread-button")
    except Exception as exc:  # noqa: BLE001 — 把守卫拒绝与网络问题分开报出
        state = page.evaluate(_WORKBENCH_STATE_JS)
        raise AssertionError(
            f"新建会话没有发出 POST /threads（{type(exc).__name__}）；"
            f"页面状态={state!r}") from None
    thread_id = (info.value.json() or {}).get("thread_id")
    assert thread_id, "新建会话未返回 thread_id"
    assert thread_id != before, f"新建会话未生效（仍是 {before}）"
    page.wait_for_function(
        "id => window.__c71Debug && window.__c71Debug.activeThreadId() === id",
        arg=thread_id, timeout=20000)
    return thread_id


def _server_run_status(context, run_id):
    """不经页面路由的权威状态查询（浏览器上下文 API，不受 page.route 拦截）。"""
    response = context.request.get(f"{BASE_PATH}/api/v1/runs/{run_id}")
    try:
        return (response.json() or {}).get("status")
    except Exception:
        return None


def wait_server_terminal(context, run_id, *, timeout=25.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = _server_run_status(context, run_id)
        if last in ("completed", "failed", "cancelled"):
            return last
        time.sleep(0.2)
    raise AssertionError(f"服务端 Run 未在时限内终结（最后状态={last!r}）")


def _post_runs(api_calls, start):
    return [call for call in api_calls[start:]
            if call[0] == "POST" and urlparse(call[1]).path.endswith("/runs")]


def _cancel_posts(api_calls, start):
    return [call for call in api_calls[start:]
            if call[0] == "POST" and urlparse(call[1]).path.endswith("/cancel")]


def _resume_posts(api_calls, start):
    return [call for call in api_calls[start:]
            if call[0] == "POST" and "/interactions/" in urlparse(call[1]).path
            and urlparse(call[1]).path.endswith("/resume")]


def test_workbench_stream_loss_keeps_run_guard_stop_and_draft(e2e_env):
    context = e2e_env["context"]
    api_calls = e2e_env["api_calls"]
    page = context.new_page()
    page.add_init_script('window.__C71_STREAM_ERROR_LIMIT = 1')
    proxy = None
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    try:
        goto_workbench_ready(page, WORKBENCH_URL)
        start_new_thread(page)
        proxy = _truncate_run_stream(page, first_event=_SLOW_FIRST)
        start = len(api_calls)
        page.fill("#message-input", _SLOW_TRIGGER)
        page.press("#message-input", "Enter")
        state = wait_workbench_state(
            page,
            lambda s: s["executionState"] == "unverified" and s["activeRunId"],
            "断流后必须保留所属 Run 的未核实守卫")
        assert state["running"] is True
        assert state["sendMode"] == "stop"
        assert page.is_enabled("#message-input"), "回复期间输入必须仍可编辑"
        assert page.is_enabled("#send-button"), "原 Run 的停止入口必须可用"
        assert (page.get_attribute("#send-button", "title") or "") == "停止生成"

        posts_before = len(_post_runs(api_calls, start))
        page.fill("#message-input", "断流后的下一条草稿")
        page.press("#message-input", "Enter")
        page.wait_for_timeout(150)
        assert page.input_value("#message-input") == "断流后的下一条草稿", (
            "运行中发送被拒时不得清空用户草稿")
        assert len(_post_runs(api_calls, start)) == posts_before, (
            "服务端 Run 未结束前不得创建第二个 Run")
        assert page.evaluate("() => window.__c71Debug.sendMode()") == "stop"

        page.click("#send-button")
        state = wait_workbench_state(
            page,
            lambda s: s["running"] is False and s["sendMode"] == "send",
            "停止后必须释放执行守卫")
        assert _cancel_posts(api_calls, start), "停止必须打到原 Run 的 cancel"
        assert (page.get_attribute("#send-button", "title") or "") == "发送"
    finally:
        page.unroute("**/api/v1/runs/**")
        if proxy is not None:
            proxy.close()
        page.close()


def test_workbench_terminal_during_loss_reconciles_transcript(e2e_env):
    context = e2e_env["context"]
    page = context.new_page()
    page.add_init_script('window.__C71_STREAM_ERROR_LIMIT = 1')
    proxy = None
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    try:
        goto_workbench_ready(page, WORKBENCH_URL)
        start_new_thread(page)
        proxy = _truncate_run_stream(page, first_event=_FAST_FIRST, delay=0.5)
        page.fill("#message-input", _FAST_TRIGGER)
        page.press("#message-input", "Enter")
        state = wait_workbench_state(
            page,
            lambda s: s["running"] is False and s["sendMode"] == "send"
            and s["activeRunId"] is None and "快回答完成" in s["transcript"],
            "断流后必须经权威核对收敛到终态并释放执行守卫")
        assert state["sendTitle"] == "发送", state
        assert state["executionState"] is None, state
        assert page.is_enabled("#message-input"), "终态后输入必须可编辑"
    finally:
        page.unroute("**/api/v1/runs/**")
        if proxy is not None:
            proxy.close()
        page.close()


def test_workbench_unknown_status_keeps_guard_then_refresh_reconciles(e2e_env):
    context = e2e_env["context"]
    page = context.new_page()
    page.add_init_script('window.__C71_STREAM_ERROR_LIMIT = 1')
    proxy = None
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    try:
        goto_workbench_ready(page, WORKBENCH_URL)
        start_new_thread(page)
        proxy = _truncate_run_stream(
            page, first_event=_SLOW_FIRST, status_fail_first=999)
        page.fill("#message-input", _SLOW_TRIGGER)
        page.press("#message-input", "Enter")
        state = wait_workbench_state(
            page,
            lambda s: s["executionState"] == "unverified"
            and s["activeRunId"] and "未核实" in s["notice"],
            "状态查询失败时必须在界面上如实显示未核实")
        assert state["running"] is True and state["sendMode"] == "stop", state
        assert state["sendTitle"] == "停止生成", state
        assert "失败" not in state["notice"], (
            f"未核实不得宣告失败：{state['notice']!r}")
        assert page.is_enabled("#message-input"), "未核实期间输入必须仍可编辑"
        run_id = state["activeRunId"]
        assert wait_server_terminal(context, run_id) == "completed"
        # 恢复联网后重新进入：以服务端终态对齐，不再宣称仍在运行。
        proxy.status_fail_active = False
        page.reload(wait_until="commit")
        state = wait_workbench_state(
            page,
            lambda s: s["running"] is False and s["activeRunId"] is None
            and s["sendMode"] == "send" and "慢回答完成" in s["transcript"],
            "恢复联网并重新进入后必须对齐服务端终态")
        assert state["sendTitle"] == "发送", state
    finally:
        page.unroute("**/api/v1/runs/**")
        if proxy is not None:
            proxy.close()
        page.close()


def test_workbench_waiting_during_loss_restores_original_interaction(e2e_env):
    context = e2e_env["context"]
    api_calls = e2e_env["api_calls"]
    page = context.new_page()
    page.add_init_script('window.__C71_STREAM_ERROR_LIMIT = 1')
    proxy = None
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    try:
        goto_workbench_ready(page, WORKBENCH_URL)
        start_new_thread(page)
        page.fill("#message-input", "给我一个行程推荐")
        page.press("#message-input", "Enter")
        state = wait_workbench_state(
            page,
            lambda s: "哪个城市" in s["question"],
            "交互卡必须先在正常订阅下出现")
        thread_id = state["threadId"]
        assert thread_id
        # 订阅在此刻断开并重新进入页面：服务端仍挂起等答，界面必须按
        # 权威 /runs/active 恢复同一张交互卡，而不是新开普通 Run。
        # 重进后订阅一律不可用；挂起状态的恢复必须来自 /runs/active，
        # 不能靠合成帧伪造一张卡。
        proxy = _truncate_run_stream(page, first_event=None)
        page.reload(wait_until="commit")
        page.wait_for_function(
            "() => document.documentElement.dataset.workbenchReady === '1'",
            timeout=30000)
        state = wait_workbench_state(
            page,
            lambda s: "哪个城市" in s["question"]
            and s["executionState"] == "waiting_for_user"
            and s["sendMode"] == "send" and s["activeRunId"],
            "断流后必须按服务端挂起状态恢复原交互；自由文本等待的发送键是"
            "「发送」（停止入口在交互卡的「停止本次处理」），并保留原 Run")
        assert page.locator(".agent-question-cancel",
                            has_text="停止本次处理").count() == 1, (
            "挂起恢复后交互卡必须保留「停止本次处理」入口")
        assert not page.locator("#message-form").is_visible(), (
            "待回答时由 Ask 卡接管输入区，普通输入框隐藏")
        start = len(api_calls)
        page.locator(".agent-question-option").nth(0).click()
        # 统一交互：点选不自动提交，需点「确认并继续」。
        assert not _resume_posts(api_calls, start), "点选本身不得提交"
        page.locator(".agent-question-confirm").click()
        # 答案只投递一次：resume 只允许一条，且不能新建普通 Run。
        # 注意用 page.wait_for_timeout 轮询：同步 Playwright 只在调用其 API
        # 时派发响应事件，纯 time.sleep 期间收集不到新请求。
        deadline = time.time() + 20
        while time.time() < deadline and not _resume_posts(api_calls, start):
            page.wait_for_timeout(100)
        assert len(_resume_posts(api_calls, start)) == 1, (
            f"答案只能消费一次（实际 {_resume_posts(api_calls, start)}）")
        assert not _post_runs(api_calls, start), "回答交互问题不得新建普通 Run"
        # 订阅仍然不可用：如实停在「未核实/原 Run」而不是宣告已结束。
        state = wait_workbench_state(
            page,
            lambda s: s["running"] is True and s["activeRunId"]
            and s["executionState"] in ("unverified", "running", "waiting_for_user"),
            "回答后断流必须保留所属 Run 的执行守卫")
        run_id = state["activeRunId"]
        assert wait_server_terminal(context, run_id) == "completed"
        # 恢复联网后重新进入：正文以服务端终态对齐，交互卡不再出现。
        page.unroute("**/api/v1/runs/**")
        proxy.close()
        proxy = None
        page.reload(wait_until="commit")
        state = wait_workbench_state(
            page,
            lambda s: s["running"] is False and s["sendMode"] == "send"
            and "已按西安市" in s["transcript"],
            "恢复联网并重新进入后必须对齐已回答的终态")
        assert state["question"] == "", "已回答的交互卡不得再次出现"
    finally:
        page.unroute("**/api/v1/runs/**")
        if proxy is not None:
            proxy.close()
        page.close()


def test_workbench_switch_away_from_unverified_then_return_recovers(e2e_env):
    context = e2e_env["context"]
    page = context.new_page()
    page.add_init_script('window.__C71_STREAM_ERROR_LIMIT = 1')
    proxy = None
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    try:
        goto_workbench_ready(page, WORKBENCH_URL)
        start_new_thread(page)
        proxy = _truncate_run_stream(page, first_event=_SLOW_FIRST, delay=0.5)
        page.fill("#message-input", _VERY_SLOW_TRIGGER)
        page.press("#message-input", "Enter")
        state = wait_workbench_state(
            page,
            lambda s: s["executionState"] == "unverified" and s["activeRunId"]
            and s.get("reconciling") is False,
            "断流后必须保留所属 Run 的未核实守卫")
        thread_a, run_a = state["threadId"], state["activeRunId"]
        assert thread_a and run_a
        thread_b = start_new_thread(page)
        state = wait_workbench_state(
            page,
            lambda s: s["running"] is False and s["threadId"] == thread_b
            and s["sendMode"] == "send",
            "切到新会话后不得继承上一个 Thread 的执行守卫")
        assert page.is_enabled("#message-input")
        page.fill("#message-input", _FAST_TRIGGER)
        page.press("#message-input", "Enter")
        wait_workbench_state(
            page,
            lambda s: s["running"] is False and "快回答完成" in s["transcript"],
            "新会话必须能独立完成自己的 Run")
        assert wait_server_terminal(context, run_a) == "completed"
        page.click(f'button.thread-item[data-thread-id="{thread_a}"]')
        state = wait_workbench_state(
            page,
            lambda s: s["threadId"] == thread_a and s["running"] is False
            and "很慢回答完成" in s["transcript"],
            "切回原会话必须恢复真实终态")
        assert state["sendMode"] == "send", state
    finally:
        page.unroute("**/api/v1/runs/**")
        if proxy is not None:
            proxy.close()
        page.close()


def test_compact_stream_loss_keeps_run_guard_and_cancel(e2e_env):
    context = e2e_env["context"]
    api_calls = e2e_env["api_calls"]
    page = context.new_page()
    page.add_init_script('window.__C71_STREAM_ERROR_LIMIT = 1')
    proxy = None
    _attach_observers(page, e2e_env["console_errors"], e2e_env["page_errors"])
    try:
        goto_and_settle(page, BASE_PATH + "/pages/profile.html#planning",
                        "#planning-compact-input")
        page.click("#planning-compact-rail-new")
        proxy = _truncate_run_stream(page, first_event=_SLOW_FIRST)
        start = len(api_calls)
        page.fill("#planning-compact-input", _SLOW_TRIGGER)
        page.click("#planning-compact-send")
        page.wait_for_function(
            "() => window.__compactDebug"
            " && window.__compactDebug.executionState() === 'unverified'",
            timeout=30000)
        state = _compact_state(page)
        assert state["running"] is True and state["activeRunId"]
        assert state["sendMode"] == "stop"
        assert state["sendDisabled"] is False
        assert page.is_enabled("#planning-compact-input")
        assert page.get_attribute("#planning-compact-send", "aria-label") == "停止生成"
        posts_before = len(_post_runs(api_calls, start))
        page.fill("#planning-compact-input", "简略入口草稿")
        page.press("#planning-compact-input", "Enter")
        page.wait_for_timeout(150)
        assert page.input_value("#planning-compact-input") == "简略入口草稿"
        assert len(_post_runs(api_calls, start)) == posts_before
        page.click("#planning-compact-send")
        page.wait_for_function(
            "() => window.__compactDebug && window.__compactDebug.running() === false",
            timeout=30000)
        assert _cancel_posts(api_calls, start)
        assert page.is_enabled("#planning-compact-send")
    finally:
        page.unroute("**/api/v1/runs/**")
        if proxy is not None:
            proxy.close()
        page.close()


def test_browser_batch_questions_render_refresh_and_submit(e2e_env):
    """多问题批量 ask：浏览器端到端。

 覆盖：
 1. 一次中断渲染 N 题（3 题：2 题可选+自由输入、1 题仅限选项）；
 2. 逐题校验：缺答不提交并提示（禁止默认作答）；
 3. **中途刷新**后仍重建为多题卡（刷新丢 questions 会退化为单题卡、
 用户按单题作答被整批拒绝形成永久不可答）；
 4. 主输入框逐条回复（批卡须暴露 answer()：缺失会 TypeError）；
 5. 统一提交 → 一次 resume 提交 answers[] → 终态正文。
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
        return [c for c in api_calls[call_start:]
                if c[0] == "POST" and "/resume" in urlparse(c[1]).path]

    page = context.new_page()
    _attach_observers(page, console_errors, page_errors)
    try:
        # ── 一 渲染 3 题 ──────────────────────────────────────────
        def check_batch_renders():
            goto_and_settle(page, WORKBENCH_URL, "#new-thread-button")
            page.click("#new-thread-button")
            page.wait_for_function(
                "() => !document.querySelector('#message-input').disabled"
                " && document.querySelectorAll('#transcript .message').length === 0",
                timeout=30000)
            page.fill("#message-input", "一次问三个问题")
            page.click("#send-button")
            page.wait_for_selector(".agent-question.is-batch", timeout=30000)
            items = page.locator(".agent-batch-item")
            assert items.count() == 3, f"应渲染 3 题（实际 {items.count()}）"
            legends = [
                items.nth(i).locator("legend").text_content() or ""
                for i in range(items.count())
            ]
            assert "从哪出发" in legends[0] and "玩几天" in legends[1]
            assert "偏好" in legends[2]
            assert page.locator(".agent-question-step").text_content() == "第 1 / 3 题"
            assert items.nth(0).is_visible(), "批量卡应一次只显示当前题"
            assert not items.nth(1).is_visible(), "后续题目在进入前保持隐藏"
            # 每题的选项与输入入口按题目定义渲染：有预设选项时显示
            # 「其他：[输入框]」，纯开放题直接显示输入框（无「其他：」前缀）。
            assert items.nth(0).locator(".agent-question-option").count() == 2
            assert items.nth(0).locator(".agent-question-custom-chip").count() == 1
            assert items.nth(1).locator(".agent-question-custom-chip").count() == 0
            assert items.nth(1).locator(".agent-question-custom-input").count() == 1
            assert not items.nth(1).locator(".agent-question-custom-input").is_visible()
            # 第 3 题 allow_free_text=False：只有选项、无「其他」入口
            assert items.nth(2).locator(".agent-question-custom-chip").count() == 0
            assert items.nth(2).locator(".agent-question-custom-input").count() == 0
            return "3 题按定义渲染；单题分步；仅限选项题无「其他」入口"

        record("①", "批量卡渲染 N 题（选项/自由输入入口/仅选项）",
               check_batch_renders)

        # ── 二 逐题校验：缺答不能提交 ──────────────────────────────
        def check_missing_answer_blocked():
            items = page.locator(".agent-batch-item")
            confirm = page.locator(
                ".agent-question.is-batch .agent-question-confirm")
            # 未作答也可自由向后切换：第 1 题答完后进入第 2 题，第 2 题
            # 不答继续进入第 3 题；最后一题才校验全部答案并禁用提交。
            items.nth(0).locator(".agent-question-option").first.click()
            assert confirm.text_content() == "下一题"
            confirm.click()
            assert items.nth(1).is_visible()
            assert confirm.is_enabled(), "非最后一题应允许跳过未答题继续向后切换"
            confirm.click()
            assert items.nth(2).is_visible()
            assert not confirm.is_enabled(), "最后一题缺答时提交按钮必须禁用"
            assert len(resume_posts()) == 0, "缺答时不得提交"
            progress = page.locator(
                ".agent-question.is-batch .agent-question-progress").text_content()
            assert "1/3" in (progress or ""), progress
            assert "还有 2 题未答" in (progress or ""), progress
            return "可自由向后切换；最后一题缺答时提交禁用并提示缺口；零 resume"

        record("②", "逐题校验：缺答不可提交（禁止默认作答）",
               check_missing_answer_blocked)

        # ── 三 中途刷新：仍是多题卡 ────────────────────
        def check_refresh_keeps_batch():
            page.reload(wait_until="commit")
            page.wait_for_function(
                "() => document.documentElement.dataset.workbenchReady === '1'",
                timeout=30000)
            page.wait_for_selector(".agent-question", timeout=15000)
            assert page.locator(".agent-question.is-batch").count() == 1, (
                "刷新后退化为单题卡（questions 未随 "
                "pending_interaction 返回）")
            assert page.locator(".agent-batch-item").count() == 3
            step_text = page.locator(
                ".agent-question.is-batch .agent-question-step").text_content()
            assert "第 3 / 3 题" in (step_text or ""), (
                "刷新后应恢复上次停留的题号（Ask 草稿持久化）")
            # 清掉本交互的草稿，后续步骤从第 1 题开始（避免依赖内部键格式）。
            page.evaluate("sessionStorage.clear()")
            page.reload(wait_until="commit")
            page.wait_for_function(
                "() => document.documentElement.dataset.workbenchReady === '1'",
                timeout=30000)
            page.wait_for_selector(".agent-question", timeout=15000)
            assert page.locator(".agent-question.is-batch").count() == 1
            assert page.locator(".agent-batch-item").count() == 3
            return "刷新后仍为 3 题批量卡并恢复草稿题号（runs/active 携带 questions）"

        record("③", "中途刷新：重建为多题卡（多题状态保持回归）",
               check_refresh_keeps_batch)

        # ── 四 Ask 卡唯一输入所有权 ─────────────────────────────────
        def check_main_input_fills_first_unanswered():
            # 待回答时普通输入框隐藏，Ask 卡输入框是唯一输入入口；
            # 在卡片内填写当前题后按 Enter 前进到下一题，且不误提交。
            assert not page.locator("#message-form").is_visible(), (
                "待回答时普通输入框必须隐藏，Ask 卡接管输入区")
            items = page.locator(".agent-batch-item")
            input_box = items.nth(0).locator(".agent-question-custom-input")
            input_box.fill("4天")
            input_box.press("Enter")
            page.wait_for_function(
                "() => (document.querySelector('.agent-question-step') || {}).textContent === '第 2 / 3 题'",
                timeout=15000)
            assert page.locator(".agent-question.is-batch").count() == 1
            assert len(resume_posts()) == 0, "填写当前题不应直接提交"
            return "Ask 卡输入框唯一入口；填写当前题按 Enter 前进且未误提交"

        record("④", "Ask 卡唯一输入所有权（主输入框不抢占批卡）",
               check_main_input_fills_first_unanswered)

        # ── 五 统一提交 → answers[] → 终态 ─────────────────────────
        def check_batch_submit():
            items = page.locator(".agent-batch-item")
            confirm = page.locator(".agent-question.is-batch .agent-question-confirm")
            # 主输入框在第 ④ 步填入第 1 题并自动前进到第 2 题；这里返回
            # 第 1 题改选预设，再逐题前进补齐三题。
            page.locator(".agent-question.is-batch .agent-question-prev").click()
            items.nth(0).locator(".agent-question-option").first.click()
            confirm.click()  # 第 1 题 → 第 2 题
            items.nth(1).locator(".agent-question-custom-input").fill("4天")
            confirm.click()  # 第 2 题 → 第 3 题
            items.nth(2).locator(".agent-question-option").first.click()
            assert confirm.text_content() == "确认并继续"
            confirm.click()
            page.wait_for_function(
                """() => {
                    const msgs = document.querySelectorAll(
                        '#transcript .message.is-assistant .message-content');
                    const last = msgs[msgs.length - 1];
                    return last && last.textContent.includes('批量答案');
                }""",
                timeout=30000)
            posts = resume_posts()
            assert len(posts) == 1, f"应恰好 1 次 resume（实际 {len(posts)}）"
            import json as _json

            payload = _json.loads(posts[0][3] or "{}")
            # 互斥在**顶层字段**：只允许 {"answers": [...]}，不得同时带
            # 单题 "answer"（数组元素内部的 answer 键是正常结构）。
            assert set(payload) == {"answers"}, (
                f"批量提交顶层字段必须仅 answers（实际 {sorted(payload)}）")
            assert len(payload["answers"]) == 3, payload
            ids = [item["id"] for item in payload["answers"]]
            assert ids == ["departure", "days", "style"], ids
            # 顺序与合并：权威 Transcript 是逐题
            # 一行，展示层按 transcript-merge 合并成一条「、」连接的气泡
            # （避免刷新后答案散开）；合并气泡必须出现在最终回复之前。
            nodes = page.evaluate(
                """() => Array.from(
                    document.querySelectorAll('#transcript .message')).map(
                    node => ({
                        role: node.classList.contains('is-user')
                            ? 'user' : 'assistant',
                        text: (node.querySelector('.message-content')
                            || {}).textContent || '',
                    }))""")
            user_texts = [item["text"] for item in nodes if item["role"] == "user"]
            merged = "西安市、4天、紧凑"
            assert any(text.strip() == merged for text in user_texts), (
                f"合并答案气泡缺失：{user_texts}")
            assert not any(text.strip() in {"西安市", "4天", "紧凑"}
                           for text in user_texts), (
                f"刷新后答案散成多条（transcript-merge 回归）：{user_texts}")
            last_assistant = max(
                index for index, item in enumerate(nodes)
                if item["role"] == "assistant")
            answer_indexes = [
                index for index, item in enumerate(nodes)
                if item["role"] == "user" and item["text"].strip() == merged
            ]
            assert answer_indexes and max(answer_indexes) < last_assistant, (
                "合并答案必须出现在最终回复之前（对话顺序）："
                f"{[(i, n['role'], n['text'][:12]) for i, n in enumerate(nodes)]}")
            return "统一提交 1 次 answers[]；答案合并气泡位于最终回复之前；终态正文正确"

        record("⑤", "统一提交：answers[] 互斥载荷 + 终态",
               check_batch_submit)

        # ── 六 刷新后回看逐题勾选（回归锁：合并展示不得把
        # 逐题答案挤到第一题的"其他"里） ─────────────────────────
        def check_refresh_lookup_marks():
            page.reload(wait_until="commit")
            page.wait_for_function(
                "() => document.documentElement.dataset.workbenchReady === '1'",
                timeout=30000)
            page.wait_for_selector(".ask-lookup", timeout=20000)
            marks = page.evaluate(
                """() => Array.from(
                    document.querySelectorAll('.ask-lookup-item')).map(
                    item => ({
                        question: (item.querySelector(
                            '.ask-lookup-question') || {}).textContent || '',
                        picked: Array.from(
                            item.querySelectorAll('li.is-picked')).map(
                            li => li.textContent),
                    }))""")
            # 按题断言（不是跨题 any）：出发题勾西安市、节奏题勾紧凑；
            # 自由文本（4天）不得变成勾选项。
            by_question = {row["question"]: row["picked"] for row in marks}
            departure = next(p for q, p in by_question.items() if "从哪出发" in q)
            style = next(p for q, p in by_question.items() if "偏好" in q or "节奏" in q)
            assert "✓ 西安市" in departure, (departure, marks)
            assert "✓ 紧凑" in style, (style, marks)
            joined = " ".join(p for row in marks for p in row["picked"])
            assert "4天" not in joined, f"自由文本不得变成勾选项：{marks}"
            assert not any("、" in p for p in joined.split(" ")), (
                f"合并文本不得成为单个勾选项：{marks}")
            return "刷新后逐题勾选正确；合并文本未挤占逐题映射"

        record("⑥", "刷新后回看逐题勾选（question_id 映射回归锁）",
               check_refresh_lookup_marks)


        failures = [item for item in results if not item[2]]
        assert not failures, "批量卡 E2E 失败项：\n" + "\n".join(
            f"  {item} {name}: {detail}" for item, name, _ok, detail in failures)
        assert not console_errors, f"控制台错误：{console_errors[:3]}"
        assert not page_errors, f"页面错误：{page_errors[:3]}"
    finally:
        page.close()


def test_browser_forum_post_key_interactions(e2e_env):
    """论坛列表筛选与帖子详情点赞/收藏/评论/举报的真实浏览器回归。"""
    from concurrent.futures import ThreadPoolExecutor
    from django.contrib.auth.models import User
    from django.db import connections
    from heritage_api.models.forum import ForumPost, ForumReport

    def db_run(action):
        """Playwright 同步事件循环同线程下，ORM 调用放到独立线程执行。"""
        def runner():
            try:
                return action()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(runner).result()

    viewer = db_run(lambda: User.objects.get(pk=e2e_env["handles"]["user_pk"]))

    def seed_forum():
        author = User.objects.create_user(username="e2e-forum-author", password="e2e-only-password-2")
        post = ForumPost.objects.create(
            author=author, title="论坛E2E秦腔体验", status="published",
            content="<p>论坛端到端帖子正文：秦腔脸谱与唱腔。</p>")
        ForumPost.objects.create(
            author=author, title="论坛E2E其他帖子", status="published",
            content="<p>用于验证列表搜索过滤的帖子。</p>")
        return post

    post = db_run(seed_forum)
    detail_path = f"/pages/forum-post.html?id={post.pk}"

    context = e2e_env["context"]
    csrf_response = context.request.get(BASE_PATH + "/api/auth/csrf/")
    assert csrf_response.ok, csrf_response.status
    csrf_token = csrf_response.json()["csrfToken"]
    context.add_cookies([{"name": "csrftoken", "value": csrf_token, "url": BASE_PATH}])

    page = context.new_page()
    console_errors, page_errors = [], []
    _attach_observers(page, console_errors, page_errors)
    try:
        goto_and_settle(page, BASE_PATH + "/pages/forum.html", "#postList .post-item")
        page.wait_for_function(
            "() => document.querySelectorAll('#postList .post-item').length === 2", timeout=15000)
        page.fill("#searchInput", "秦腔")
        page.click(".search-btn")
        page.wait_for_function(
            "() => document.querySelectorAll('#postList .post-item').length === 1", timeout=15000)
        assert page.locator("#postList .post-title").inner_text() == "论坛E2E秦腔体验"
        assert page.locator("#postList .post-title").get_attribute("href") == detail_path

        goto_and_settle(page, BASE_PATH + detail_path, "#postContentWrapper")
        page.wait_for_function(
            "() => document.querySelector('#postTitle')?.textContent === '论坛E2E秦腔体验'",
            timeout=15000)
        assert "秦腔脸谱" in page.locator("#postContent").inner_text()
        assert page.locator("#likeCount").inner_text().strip() == "0"

        with page.expect_response(
                lambda r: r.request.method == "POST"
                and urlparse(r.url).path.endswith(f"/api/forum/posts/{post.pk}/like/"),
                timeout=15000) as info:
            page.click("#likeBtn")
        assert info.value.status == 200
        page.wait_for_function(
            "() => document.querySelector('#likeCount')?.textContent.trim() === '1'"
            " && document.getElementById('likeBtn').classList.contains('liked')")
        goto_and_settle(page, BASE_PATH + detail_path, "#postContentWrapper")
        page.wait_for_function(
            "() => document.querySelector('#postTitle')?.textContent === '论坛E2E秦腔体验'"
            " && document.querySelector('#likeCount')?.textContent.trim() === '1'"
            " && document.getElementById('likeBtn').classList.contains('liked')",
            timeout=15000)

        page.click("#moreBtn")
        with page.expect_response(
                lambda r: r.request.method == "POST"
                and urlparse(r.url).path.endswith(f"/api/forum/posts/{post.pk}/favorite/"),
                timeout=15000) as info:
            page.click("#favoriteBtn")
        assert info.value.status == 200
        page.wait_for_function(
            "() => document.getElementById('favoriteBtn').classList.contains('active')")

        page.locator("#commentEditor .ql-editor").click()
        page.keyboard.type("浏览器回归评论")
        page.wait_for_function(
            "() => !document.getElementById('submitCommentBtn').disabled", timeout=10000)
        with page.expect_response(
                lambda r: r.request.method == "POST"
                and urlparse(r.url).path.endswith(f"/api/forum/posts/{post.pk}/comments/"),
                timeout=15000) as info:
            page.click("#submitCommentBtn")
        assert info.value.status == 201, info.value.text()
        comment_id = info.value.json()["id"]
        page.wait_for_function(
            "() => Array.from(document.querySelectorAll('#commentsList .comment-content'))"
            ".some(el => el.textContent.includes('浏览器回归评论'))", timeout=15000)
        assert page.locator("#commentCount").inner_text().strip() == "1"

        with page.expect_response(
                lambda r: r.request.method == "POST"
                and urlparse(r.url).path.endswith(f"/api/forum/comments/{comment_id}/like/"),
                timeout=15000) as info:
            page.locator("#commentsList .comment-like").first.click()
        assert info.value.status == 200
        page.wait_for_function(
            "() => document.querySelector('#commentsList .comment-like span')"
            "?.textContent.trim() === '1'", timeout=10000)

        page.click("#moreBtn")
        page.click("#reportBtn")
        page.wait_for_selector("#reportModal.show", timeout=10000)
        page.locator('input[name="reason"][value="spam"]').check(force=True)
        page.fill("#reportDescription", "浏览器内举报回归测试")
        with page.expect_response(
                lambda r: r.request.method == "POST"
                and urlparse(r.url).path.endswith(f"/api/forum/posts/{post.pk}/report/"),
                timeout=15000) as info:
            page.click("#reportForm button[type='submit']")
        assert info.value.status == 201, info.value.text()
        page.wait_for_function(
            "() => !document.getElementById('reportModal').classList.contains('show')",
            timeout=10000)
        report = db_run(lambda: ForumReport.objects.get(post_id=post.pk, reporter_id=viewer.pk))
        assert report.reason == "spam"
        assert report.description == "浏览器内举报回归测试"
        assert not page_errors, f"页面错误：{page_errors[:3]}"
    finally:
        page.close()
