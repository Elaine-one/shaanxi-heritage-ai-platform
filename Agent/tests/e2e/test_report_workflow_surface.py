"""C71 真浏览器表面验证：旧"预览+一次最终保存"链 retired，生成/更新走自动保存。

隔离 fetch/回调，零服务与数据写入。实跑需 `HERITAGE_E2E_BROWSER=1`
（REG-03 门）；本文件断言前端不再出现最终保存按钮、不再 POST /report/save，
制作请求文字不带"不要保存"流程指令。
"""
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("HERITAGE_E2E_BROWSER") != "1",
    reason="浏览器测试显式 opt-in；不安装包或下载浏览器")

ROOT = Path(__file__).resolve().parents[3]


def test_report_generation_auto_saves_without_manual_save_flow():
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
                window.testPosts = []; window.testOpens = []; window.testCalls = 0;
                window.WorkbenchReportPanel = {open:(url) => {testOpens.push(url);return true;}};
                window.fetch = async (url, options={}) => {
                    let data;
                    if (options.method === 'POST') {
                        testPosts.push({url, body:JSON.parse(options.body)});
                    } else if (url.endsWith('/bootstrap')) data = {drafts:[testDraft]};
                    else if (url.endsWith('/candidate')) data = testCandidate;
                    else data = testDraft;
                    return new Response(JSON.stringify(data), {status:200,headers:{'Content-Type':'application/json'}});
                };
            }''')
            page.add_script_tag(path=str(ROOT / "frontend/js/pages/planning-draft.js"))
            page.evaluate('''async () => {
                HeritagePlanningDraft.onReportRequest(async ({text}) => {
                    testCalls++;
                    window.testRequestText = String(text || '');
                    await new Promise(resolve => window.testRelease = resolve);
                    testCandidate.revision_id = '55555555-5555-4555-8555-555555555555';
                    testCandidate.narration = {overview:'已完善攻略'}; testDraft.version++;
                });
                HeritagePlanningDraft.init([document.getElementById('panel')], {autoLoad:false});
                await HeritagePlanningDraft.sync(testDraft.thread_id);
            }''')
            start = page.locator('[data-ph-plan="start"]')
            start.wait_for(state="visible")
            assert start.inner_text() == "生成攻略"
            start.click()
            page.wait_for_function("window.testRelease !== undefined")
            assert start.is_disabled() and start.inner_text() == "正在整理攻略…"
            # 制作请求不再携带"不要保存"类流程指令（保存是服务端行为）
            assert "不要保存" not in page.evaluate("window.testRequestText")
            page.evaluate("testRelease()")
            page.wait_for_function("testCalls === 1")
            # C71：没有"预览/最终保存"按钮，也没有任何 /report/save POST
            assert not page.get_by_role("button", name="最终保存攻略", exact=True).count()
            assert not page.get_by_role("button", name="预览 HTML 攻略", exact=True).count()
            assert page.evaluate("testPosts.length") == 0
            assert page.evaluate("testPosts.filter(p => p.url.endsWith('/report/save')).length") == 0
            assert not errors, errors
        finally:
            browser.close()
