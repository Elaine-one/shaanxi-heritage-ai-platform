"""真浏览器表面验证：规划快照与报告入口不再出现旧“预览 + 最终保存”链。

隔离 fetch/回调，零服务与数据写入。实跑需 `HERITAGE_E2E_BROWSER=1`
（REG-03 门）；本文件断言规划快照按服务端状态渲染、前端不再出现最终保存按钮、
不再 POST /report/save。报告生成/自动保存由 test_browser_planning_e2e 的真实
工作台旅程覆盖。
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
                <p data-ph-plan="status"></p></div><div id="snapshot"></div>''')
            page.evaluate('''() => {
                window.getCsrfToken = () => 'isolated-test-token';
                const tid = '11111111-1111-4111-8111-111111111111';
                const did = '22222222-2222-4222-8222-222222222222';
                window.testDraft = {
                    thread_id: tid, draft_id: did, status: 'ready', version: 1,
                    readiness: {
                        ready: true, missing_labels: [],
                        summary_lines: ['出发地：西安', '行程天数：3'],
                    },
                };
                window.testWorking = {
                    draft_id: did, requirements_version: 1,
                    working_revision_id: null, days: [],
                    delivery: {
                        can_generate_report: false, state_label: '待形成行程',
                        blockers: [{code: 'working_revision_missing', message: '还没有当前行程'}],
                        advisories: [],
                    },
                };
                window.testPosts = [];
                window.fetch = async (url, options={}) => {
                    let data = {};
                    if (options.method === 'POST') {
                        testPosts.push({url, body: JSON.parse(options.body)});
                    } else if (url.endsWith('/bootstrap')) {
                        data = {drafts: [testDraft]};
                    } else if (url.endsWith('/working-plan')) {
                        data = testWorking;
                    } else if (url.includes('/planning/drafts/')) {
                        data = testDraft;
                    }
                    return new Response(JSON.stringify(data), {
                        status: 200, headers: {'Content-Type': 'application/json'},
                    });
                };
            }''')
            page.add_script_tag(path=str(ROOT / "frontend/js/pages/planning-draft.js"))
            page.evaluate('''async () => {
                HeritagePlanningDraft.init([document.getElementById('panel')], {autoLoad: false});
                HeritagePlanningDraft.bindSnapshot(document.getElementById('snapshot'));
                HeritagePlanningDraft.setSnapshotActive(true);
                await HeritagePlanningDraft.sync('11111111-1111-4111-8111-111111111111');
            }''')
            snapshot = page.locator("#snapshot")
            page.wait_for_function(
                "() => document.getElementById('snapshot').textContent.includes('出行条件已记录')")
            snapshot.get_by_text("出行条件已记录", exact=True).wait_for(state="visible")
            snapshot.get_by_text("还不能生成攻略", exact=False).wait_for(state="visible")
            # 没有旧“预览/最终保存”按钮，也没有任何 /report/save POST
            assert not page.get_by_role("button", name="最终保存攻略", exact=True).count()
            assert not page.get_by_role("button", name="预览 HTML 攻略", exact=True).count()
            assert page.evaluate("testPosts.length") == 0
            assert page.evaluate(
                "testPosts.filter(p => p.url.endsWith('/report/save')).length") == 0
            assert not errors, errors
        finally:
            browser.close()
