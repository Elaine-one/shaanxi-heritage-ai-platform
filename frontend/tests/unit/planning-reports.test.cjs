/* 我的规划列表（js/pages/planning-reports.js）纯前端单测。
 *
 * 模块是浏览器 IIFE，走 report-download.test.cjs 同款 vm 注入模式：
 * 提供 document/window/fetch 最小 stub，经 window.PlanningReports.init
 * 驱动真实 renderRow/renderVersionItem，断言 DOM 输出而非重写实现。
 *
 * 覆盖：
 * - /plans 行：已保存报告行渲染风格/来源会话/查看与下载入口；
 * - 尚未生成报告的规划（扩展后的 GET /plans）显示「尚未生成攻略」占位，
 *   不渲染查看/历史/下载入口，不产生指向未定义 Artifact 的链接；
 * - 历史版本行：style/thread_id 缺失或未知时安全降级（「—」/整段省略），
 *   不把旧版/未知风格误标为具体风格。
 */
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function makeNode(tag) {
    const classes = new Set();
    const node = {
        tagName: String(tag).toLowerCase(),
        children: [],
        attrs: {},
        listeners: {},
        dataset: {},
        textContent: undefined,
        type: undefined,
        hidden: false,
        href: '',
        isConnected: false,
        parentNode: null,
        classList: {
            add: (...names) => names.forEach((name) => classes.add(name)),
            toggle: () => {},
            contains: (name) => classes.has(name),
        },
        setAttribute(name, value) { node.attrs[name] = String(value); },
        getAttribute(name) { return node.attrs[name] ?? null; },
        addEventListener(type, fn) { (node.listeners[type] = node.listeners[type] || []).push(fn); },
        appendChild(child) {
            if (child.parentNode) child.parentNode.removeChild(child);
            node.children.push(child);
            child.parentNode = node;
            child.isConnected = true;
            return child;
        },
        removeChild(child) {
            const index = node.children.indexOf(child);
            if (index >= 0) node.children.splice(index, 1);
            child.parentNode = null;
            child.isConnected = false;
            return child;
        },
        remove() {
            if (node.parentNode) node.parentNode.removeChild(node);
        },
    };
    Object.defineProperty(node, 'className', {
        get: () => Array.from(classes).join(' '),
        set: (value) => {
            classes.clear();
            String(value || '').split(/\s+/).filter(Boolean).forEach((name) => classes.add(name));
        },
    });
    Object.defineProperty(node, 'firstChild', {
        get: () => node.children[0] || null,
    });
    return node;
}

function flatten(node, out = []) {
    out.push(node);
    node.children.forEach((child) => flatten(child, out));
    return out;
}

function byClass(root, className) {
    return flatten(root).filter((node) => node.classList.contains(className));
}

function textOf(root, className) {
    const hit = byClass(root, className)[0];
    return hit ? String(hit.textContent ?? '') : null;
}

async function until(condition, label) {
    for (let i = 0; i < 200; i += 1) {
        if (condition()) return;
        await new Promise((resolve) => setTimeout(resolve, 5));
    }
    throw new Error('等待条件超时：' + label);
}

/* 加载模块并注入 /plans 与 /plans/{id}/reports 的响应；返回面板根节点。 */
function setup(plansPayload, versionsPayload) {
    const responses = {
        '/api/v1/plans?limit=20': { status: 200, body: { reports: plansPayload, next_cursor: null } },
        '/api/v1/plans/plan-1/reports?limit=50':
            { status: 200, body: { reports: versionsPayload || [], next_cursor: null } },
    };
    const context = vm.createContext({
        window: {},
        document: {
            createElement: (tag) => makeNode(tag),
            addEventListener: () => {},
        },
        fetch: (url) => {
            const hit = responses[url];
            if (!hit) return Promise.reject(new Error('未预期的请求：' + url));
            return Promise.resolve({ status: hit.status, json: async () => hit.body });
        },
    });
    vm.runInContext(
        fs.readFileSync(path.join(__dirname, '../../js/pages/planning-reports.js'), 'utf8'),
        context);
    const listNode = makeNode('ul');
    const root = {
        dataset: {},
        querySelector: (selector) => selector === '[data-ph-reports="list"]' ? listNode : null,
    };
    context.window.PlanningReports.init([root]);
    return { root, listNode };
}

test('已保存报告行展示风格与来源会话，并保留查看/历史/下载入口', async () => {
    const { listNode } = setup([{
        plan_id: 'plan-1', title: '凤翔泥塑五日', summary_available: true, day_count: 5,
        artifact_id: 'art-1', content_url: '/api/v1/artifacts/art-1/content',
        style: 'travel-magazine', thread_id: '9f2e1c3a-4b5d-6e7f-8a9b-0c1d2e3f4a5b',
        created_at: '2026-12-20T10:30:00Z',
    }]);
    await until(() => byClass(listNode, 'ph-reports-item').length === 1, '列表行渲染');
    const row = byClass(listNode, 'ph-reports-item')[0];
    assert.equal(textOf(row, 'ph-reports-item-title'), '凤翔泥塑五日',
        'title 存在时标题原样（day_count 后缀仅在缺 title 时拼接，既有行为）');
    assert.match(textOf(row, 'ph-reports-item-meta'), /风格：旅行杂志/);
    assert.match(textOf(row, 'ph-reports-thread'), /来源会话 #9f2e1c3a/, '长 thread_id 截短展示');
    assert.ok(byClass(row, 'ph-reports-toggle').length === 1, '查看攻略入口保留');
    assert.ok(byClass(row, 'ph-reports-history-toggle').length === 1, '历史版本入口保留');
    const download = byClass(row, 'ph-reports-download')[0];
    assert.equal(download.href, '/api/v1/artifacts/art-1/content?download=1');
});

test('尚未生成报告的规划显示占位，不渲染报告入口与无效链接', async () => {
    const { listNode } = setup([
        { plan_id: 'plan-2', title: '只有工作稿的行程', summary_available: true, day_count: 2,
          created_at: '2026-12-20T08:00:00Z' },
        { plan_id: 'plan-3', summary_available: false, created_at: '2026-12-20T07:00:00Z' },
    ]);
    await until(() => byClass(listNode, 'ph-reports-item').length === 2, '列表行渲染');
    const rows = byClass(listNode, 'ph-reports-item');
    for (const row of rows) {
        const placeholder = textOf(row, 'ph-reports-item-empty');
        assert.equal(placeholder, '尚未生成攻略', '无报告行有明确占位而非空白');
        assert.equal(byClass(row, 'ph-reports-toggle').length, 0, '无报告不渲染查看入口');
        assert.equal(byClass(row, 'ph-reports-history-toggle').length, 0, '无报告不渲染历史入口');
        assert.equal(byClass(row, 'ph-reports-download').length, 0, '无报告不渲染下载链接');
        const links = flatten(row).filter((node) => node.tagName === 'a');
        assert.equal(links.length, 0, '不产生指向未定义 Artifact 的链接');
        assert.ok(!flatten(row).some((node) => String(node.href || '').includes('undefined')));
        assert.equal(textOf(row, 'ph-reports-item-meta')?.includes('风格'), false,
            '无报告行不显示风格');
    }
    assert.equal(textOf(rows[0], 'ph-reports-item-title'), '只有工作稿的行程',
        '摘要可用时标题照常显示');
    assert.equal(textOf(rows[1], 'ph-reports-item-title'), '尚未生成攻略',
        '摘要也不可用时不误报为错误提示');
});

test('历史版本行展示风格与来源会话；缺失或未知字段安全降级', async () => {
    const { listNode } = setup([{
        plan_id: 'plan-1', title: '凤翔泥塑五日', summary_available: true,
        artifact_id: 'art-1', content_url: '/api/v1/artifacts/art-1/content',
        created_at: '2026-12-20T10:30:00Z',
    }], [
        { artifact_id: 'art-v2', report_version: 2, assessment: 'complete', is_latest: true,
          style: 'professional-handbook', thread_id: 'thr_abc123',
          content_url: '/api/v1/artifacts/art-v2/content',
          created_at: '2026-12-20T09:00:00Z' },
        { artifact_id: 'art-v0', report_version: 1, assessment: 'partial',
          legacy_unassessed: true, style: 'diy-scrapbook',
          content_url: '/api/v1/artifacts/art-v0/content',
          created_at: '2026-12-19T09:00:00Z' },
    ]);
    await until(() => byClass(listNode, 'ph-reports-item').length === 1, '列表行渲染');
    const row = byClass(listNode, 'ph-reports-item')[0];
    const historyButton = byClass(row, 'ph-reports-history-toggle')[0];
    historyButton.listeners.click[0]();
    await until(() => byClass(row, 'ph-reports-version').length === 2, '版本行渲染');
    const versions = byClass(row, 'ph-reports-version');
    const latest = textOf(versions[0], 'ph-reports-version-meta');
    assert.match(latest, /风格：专业手册/);
    assert.match(latest, /来源会话 #thr_abc123/, '短 thread_id 原样展示');
    const legacy = textOf(versions[1], 'ph-reports-version-meta');
    assert.match(legacy, /风格：—/, '未知风格显示「—」而非猜测默认风格');
    assert.ok(!legacy.includes('来源会话'), '缺失 thread_id 时整段省略');
    assert.equal(byClass(versions[1], 'ph-reports-download')[0].href.includes('undefined'),
        false, '下载链接始终有 artifact 兜底');
});
