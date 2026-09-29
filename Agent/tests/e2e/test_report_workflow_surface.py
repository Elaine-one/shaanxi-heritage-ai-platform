"""C50 真浏览器操作报告面板（隔离 fetch/聊天回调，零服务和数据写入）。"""
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("HERITAGE_E2E_BROWSER") != "1",
    reason="浏览器测试显式 opt-in；不安装包或下载浏览器")

ROOT = Path(__file__).resolve().parents[3]


def test_report_button_busy_preview_and_one_explicit_save():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel=os.environ.get("HERITAGE_E2E_BROWSER_CHANNEL", "msedge"), headless=True)
        try:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_content('''<div id="panel">
                <p data-ph-plan="status"></p><div data-ph-plan="action-bar">
                <button data-ph-plan="start"></button><p data-ph-plan="start-note"></p>
                <button data-ph-plan="cancel-run" hidden></button>
                <div data-ph-plan="candidate-actions"></div></div></div>''')
            page.evaluate('''() => {
                window.getCsrfToken = () => 'isolated-test-token';
                const tid = '11111111-1111-4111-8111-111111111111';
                const did = '22222222-2222-4222-8222-222222222222';
                const rid = '33333333-3333-4333-8333-333333333333';
                window.testDraft = {thread_id:tid, draft_id:did, status:'candidate_ready', version:1,
                    readiness:{ready:true, summary_lines:[], missing_fields:[]}, choice_cards:[]};
                window.testCandidate = {draft_status:'candidate_ready', revision_id:rid, days:[{day_index:1, stops:[],blocks:[]}],
                    narration:null, blocking_items:[], pending_items:[],tradeoffs:[]};
                window.testPosts = []; window.testOpens = []; window.testCalls = 0; window.testConsent = false;
                window.confirm = () => window.testConsent;
                window.WorkbenchReportPanel = {open:(url) => {testOpens.push(url);return true;}};
                window.fetch = async (url, options={}) => {
                    let data;
                    if (options.method === 'POST') {
                        testPosts.push({url, body:JSON.parse(options.body)});
                        testDraft.status = 'confirmed'; testDraft.version++;
                        testCandidate.draft_status = 'confirmed';
                        testCandidate.artifact = {artifact_id:'44444444-4444-4444-8444-444444444444'};
                        data = {artifact:testCandidate.artifact};
                    } else if (url.endsWith('/bootstrap')) data = {drafts:[testDraft]};
                    else if (url.endsWith('/candidate')) data = testCandidate;
                    else data = testDraft;
                    return new Response(JSON.stringify(data), {status:200,headers:{'Content-Type':'application/json'}});
                };
            }''')
            page.add_script_tag(path=str(ROOT / "frontend/js/pages/planning-draft.js"))
            page.evaluate('''async () => {
                HeritagePlanningDraft.onReportRequest(async () => {
                    testCalls++;
                    await new Promise(resolve => window.testRelease = resolve);
                    testCandidate.revision_id = '55555555-5555-4555-8555-555555555555';
                    testCandidate.narration = {overview:'已完善攻略'}; testDraft.version++;
                });
                HeritagePlanningDraft.init([document.getElementById('panel')], {autoLoad:false});
                await HeritagePlanningDraft.sync(testDraft.thread_id);
            }''')
            start = page.locator('[data-ph-plan="start"]')
            start.wait_for(state="visible")
            assert start.inner_text() == "生成 HTML 攻略"
            start.click()
            page.wait_for_function("window.testRelease !== undefined")
            assert start.is_disabled() and start.inner_text() == "正在制作攻略…"
            page.evaluate("testRelease()")
            preview = page.get_by_role("button", name="预览 HTML 攻略", exact=True)
            preview.wait_for(state="visible")
            page.wait_for_function("testOpens.length === 1")
            assert page.evaluate("testCalls") == 1
            assert page.evaluate("testPosts.length") == 0
            assert "expected_version=2&revision_id=55555555" in page.evaluate("testOpens[0]")
            save = page.get_by_role("button", name="最终保存攻略", exact=True)
            save.click()
            assert page.evaluate("testPosts.length") == 0
            page.evaluate("testConsent = true")
            save.click()
            page.wait_for_function("testPosts.length === 1 && testDraft.status === 'confirmed'")
            payload = page.evaluate("testPosts[0]")
            assert payload["url"].endswith("/report/save")
            assert payload["body"]["expected_version"] == 2
            assert payload["body"]["revision_id"].startswith("55555555")
            assert payload["body"]["acknowledge_open_items"] is True
            assert not page.get_by_role("button", name="接受候选", exact=True).count()
            assert not errors, errors
        finally:
            browser.close()
