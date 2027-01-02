const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

// 运行真实页面类；DOM、网络和计时器隔离，不启动服务或更改业务数据。
function setup(kind) {
    const modal = { style: { display: 'none' }, classList: { add() {}, remove() {} } };
    if (kind === 'policy') {
        modal.showModal = () => { modal.style.display = 'block'; };
        modal.close = () => { modal.style.display = 'none'; };
        modal.querySelector = () => modal;
    }
    const timers = new Map();
    const cards = [];
    const alerts = [];
    const calls = [];
    let timerId = 0;
    const context = {
        Sanitizer: require('./helpers/sanitizer-stub.cjs'),
        module: { exports: {} },
        console: { error() {} },
        window: {
            alert: message => alerts.push(message),
            // 浏览计数经由 core/api.js 的 recordContentView 触发 POST view/；
            // 测试通过 respondView 决定返回计数（默认 null = 计数接口失败）。
            API: { recordContentView: async url => {
                calls.push([url, { method: 'POST' }]);
                return context.respondView ? await context.respondView(url) : null;
            } },
        },
        document: {
            body: { style: { overflow: 'auto' } },
            addEventListener() {},
            getElementById: () => modal,
            querySelectorAll: selector => cards.filter(card => selector.includes(`.${card.variant}-card[data-id="${card.id}"]`)),
            createElement: () => ({ style: {}, dataset: {}, addEventListener() {} }),
        },
        setTimeout: callback => { timers.set(++timerId, callback); return timerId; },
        clearTimeout: id => timers.delete(id),
        fetch: (...args) => { calls.push(args); return context.respond(...args); },
    };
    vm.createContext(context);
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../js/pages', `${kind}.js`), 'utf8'), context);
    const Page = context.module.exports;
    Page.prototype.init = function () {};
    const page = new Page();
    const displayed = [];
    page.populateModal = item => displayed.push(item);
    const show = item => page[kind === 'news' ? 'showNewsDetail' : 'showPolicyDetail'](item);
    const addCard = (id, variant = kind) => {
        const counter = { innerHTML: '' };
        const card = { id, variant, counter, querySelector: () => counter };
        cards.push(card);
        return counter;
    };
    const runTimers = () => {
        const pending = [...timers.values()];
        timers.clear();
        pending.forEach(callback => callback());
    };
    return { page, show, context, modal, displayed, alerts, calls, addCard, runTimers };
}

const response = (id, count) => ({
    ok: true,
    headers: { get: () => 'application/json; charset=utf-8' },
    json: async () => ({ id, view_count: count, title: '测试标题' }),
});
function deferred() {
    let resolve;
    const promise = new Promise(done => { resolve = done; });
    return { promise, resolve };
}

test('policy: issuing-authority dropdown sends the authority parameter accepted by the API', async () => {
    const env = setup('policy');
    const fields = new Map();
    env.context.document.getElementById = id => {
        if (!fields.has(id)) fields.set(id,{handlers:{},addEventListener(type,handler){this.handlers[type]=handler;},style:{}});
        return fields.get(id);
    };
    env.context.URLSearchParams = URLSearchParams;
    env.page.resetAndLoad = () => {};
    env.page.bindEvents();
    fields.get('authorityFilter').handlers.change({target:{value:'文化和旅游部'}});
    env.page.showLoading = env.page.hideLoading = env.page.updateLoadMoreButton = () => {};
    env.page.renderPolicies = async () => {};
    env.context.respond = async () => ({json:async()=>({results:[],next:null})});
    await env.page.loadPolicies();
    const query = new URL(env.calls[0][0],'http://localhost:8000').searchParams;
    assert.equal(query.get('authority'),'文化和旅游部');
    assert.equal(query.has('issuing_authority'),false);
});

test('policy: only exact leading title and number are omitted from the reader', () => {
    const { page } = setup('policy');
    const policy = { title: '关于公布名录的通知', policy_number: '文〔2025〕1号' };
    const body = '各单位：\r\n关于公布名录的通知\n文〔2025〕1号\n<示例>';
    const html = '<p>各单位：</p><p>关于公布名录的通知</p><p>文〔2025〕1号</p><p>&lt;示例&gt;</p>';
    for (const prefix of ['', policy.title, policy.policy_number, policy.title + '\n' + policy.policy_number]) {
        assert.equal(page.formatContent({ ...policy, content: prefix + '\n' + body }), html);
    }
    assert.equal(page.formatContent({ ...policy, content: policy.title + '（节选）' }), '<p>关于公布名录的通知（节选）</p>');
});

test('policy: earlier or dismissed suggestions cannot reopen the dropdown', async () => {
    const env = setup('policy');
    const first = deferred(), cancelled = deferred();
    const shown = [];
    env.page.renderSearchSuggestions = rows => shown.push(...rows);
    const suggestions = rows => ({ ok: true, json: async () => rows });
    env.context.respond = () => first.promise;
    const older = env.page.showSearchSuggestions('政策');
    env.context.respond = () => suggestions(['政策指南']);
    await env.page.showSearchSuggestions('政策指');
    first.resolve(suggestions(['政策汇编']));
    await older;
    env.context.respond = () => cancelled.promise;
    const late = env.page.showSearchSuggestions('政策指');
    env.page.hideSearchSuggestions();
    cancelled.resolve(suggestions(['政策指导意见']));
    await late;
    assert.deepEqual(shown, ['政策指南']);
});

test('news: only the visible headline can receive keyboard focus', async () => {
    const env = setup('news');
    const carousel = {}, indicators = { querySelectorAll: () => [] };
    env.context.document.getElementById = id => id === 'heroCarousel' ? carousel : indicators;
    const slides = Array.from({ length: 2 }, () => ({ classList: { toggle() {} } }));
    env.context.document.querySelectorAll = selector => selector === '.hero-slide' ? slides : [];
    env.page.startHeroAutoPlay = () => {};
    env.context.respond = () => ({ ok: true, json: async () => ({ results: [{ id: 1 }, { id: 2 }] }) });
    await env.page.loadHeroNews();
    assert.match(carousel.innerHTML, /data-index="1" inert/);
    assert.doesNotMatch(carousel.innerHTML, /data-index="0" inert/);
    env.page.nextHero();
    assert.deepEqual(slides.map(slide => slide.inert), [true, false]);
    env.page.prevHero();
    assert.deepEqual(slides.map(slide => slide.inert), [false, true]);
});

test('news: cover credits show only the current public attribution and safe links', () => {
    const env = setup('news');
    const fields = {};
    env.context.document.getElementById = id => fields[id] ||= { style: {}, parentElement: {}, removeAttribute() {} };
    delete env.page.populateModal;
    env.page.populateModal({
        image_url: '/media/cover.jpg',
        cover_credit: { creator: '<某报>', source_url: 'https://example.org/photo', modification: '已裁剪', changes: '审核记录' },
    });
    assert.match(fields.modalImageCredit.innerHTML, /&lt;某报&gt;.*href="https:\/\/example.org\/photo".*已裁剪/);
    assert.doesNotMatch(fields.modalImageCredit.innerHTML, /审核记录/);
    env.page.populateModal({ image_url: '/media/b.jpg', cover_credit: { source_url: 'javascript:void(0)' } });
    assert.equal(fields.modalImageCredit.hidden, true);
    assert.equal(fields.modalImageCredit.innerHTML, '');
});

for (const kind of ['news', 'policy']) {
    test(`${kind}: after a failed request the retry button loads the same page`, async () => {
        const env = setup(kind);
        const grid = { childElementCount: 1, innerHTML: 'page one', setAttribute() {}, removeAttribute() {} };
        const button = { style: {} };
        env.context.document.getElementById = id => id === 'loadMoreBtn' ? button : grid;
        env.context.URLSearchParams = URLSearchParams;
        const load = kind === 'news' ? 'loadNews' : 'loadPolicies';
        const pages = [];
        env.context.respond = async url => {
            pages.push(new URL(url, 'http://localhost').searchParams.get('page'));
            if (pages.length === 1) throw new Error('offline');
            if (pages.length === 3) return { ok: false, json: async () => ({ detail: 'failed' }) };
            return { ok: true, json: async () => ({ results: ['row'], next: '/next' }) };
        };
        env.page[kind === 'news' ? 'renderNews' : 'renderPolicies'] = () => { grid.innerHTML = 'page one'; };
        await env.page[load]();
        assert.match(button.textContent, /重试/);
        await env.page.loadMore();
        await env.page.loadMore();
        assert.equal(grid.innerHTML, 'page one');
        assert.match(button.textContent, /重试/);
        await env.page.loadMore();
        assert.deepEqual(pages, ['1', '1', '2', '2']);
    });

    test(`${kind}: a fast filter change keeps cards visible and ignores a late first page`, async () => {
        const env = setup(kind);
        const old = deferred();
        const fresh = deferred();
        const rows = [];
        const grid = { childElementCount: 1, innerHTML: 'original', setAttribute() {}, removeAttribute() {} };
        const button = { style: {} };
        env.context.document.getElementById = id => id === 'loadMoreBtn' ? button : grid;
        env.context.URLSearchParams = URLSearchParams;
        env.context.respond = () => env.calls.length === 1 ? old.promise : fresh.promise;
        env.page[kind === 'news' ? 'renderNews' : 'renderPolicies'] = data => rows.push(...data);
        const first = env.page[kind === 'news' ? 'loadNews' : 'loadPolicies']();
        env.page.currentFilters.search = '陕西';
        env.page.resetAndLoad();
        assert.equal(grid.innerHTML, 'original');
        assert.equal(env.calls.length, 2);
        fresh.resolve({ json: async () => ({results: ['new'], next: null}) });
        await new Promise(resolve => setImmediate(resolve));
        old.resolve({ json: async () => ({results: ['stale'], next: '/page/2'}) });
        await first;
        assert.deepEqual(rows, ['new']);
        assert.equal(env.page.hasMore, false);
        assert.equal(button.disabled, false);
    });

    test(`${kind}: pending double-click issues one uncached request`, async () => {
        const env = setup(kind);
        const pending = deferred();
        env.context.respond = () => pending.promise;
        const item = { id: 1, view_count: 0 };
        const opening = env.show(item);
        await env.show(item);
        assert.equal(env.calls.length, 1);
        assert.equal(env.calls[0][1].cache, 'no-store');
        pending.resolve(response(1, 1));
        await opening;
        assert.equal(env.calls.length, 2, 'opening fires the detail GET and one view-count POST');
        assert.equal(env.calls[1][0], `/api/${kind === 'news' ? 'news' : 'policies'}/1/view/`);
        assert.equal(env.calls[1][1].method, 'POST');
        assert.equal(env.displayed[0].view_count, 1);
        assert.equal(item.view_count, 1);
        await env.show(item);
        assert.equal(env.calls.length, 2, 'already open detail does not increment again');
        env.page.closeModal();
        env.context.respond = () => response(1, 2);
        await env.show(item);
        assert.equal(env.calls.length, 4, 'explicit reopening is a new view');
        env.runTimers();
        assert.equal(env.modal.style.display, 'block', 'old close timer cannot hide new opening');
    });

    test(`${kind}: closing a pending detail never reopens it`, async () => {
        const env = setup(kind);
        const pending = deferred();
        const card = env.addCard(1);
        env.context.respond = () => pending.promise;
        const opening = env.show({ id: 1, view_count: 0 });
        env.page.closeModal();
        pending.resolve(response(1, 4));
        await opening;
        env.runTimers();
        assert.equal(env.modal.style.display, 'none');
        assert.equal(env.displayed.length, 0);
        assert.match(card.innerHTML, /4$/);
        assert.equal(env.alerts.length, 0);
    });

    test(`${kind}: older response cannot overwrite newer selected detail`, async () => {
        const env = setup(kind);
        const first = deferred();
        const second = deferred();
        env.context.respond = url => url.endsWith('/1/') ? first.promise : second.promise;
        const oldOpening = env.show({ id: 1, view_count: 0 });
        const newOpening = env.show({ id: 2, view_count: 0 });
        second.resolve(response(2, 7));
        await newOpening;
        first.resolve(response(1, 3));
        await oldOpening;
        assert.equal(env.displayed.length, 1);
        assert.equal(env.displayed[0].id, 2);
        assert.equal(env.page.viewCounts.get(1), 3);
        assert.equal(env.page.viewCounts.get(2), 7);
    });

    test(`${kind}: all matching counters update and late list rendering keeps latest count`, async () => {
        const env = setup(kind);
        const regular = env.addCard(1);
        const other = env.addCard(2);
        const featured = kind === 'news' ? env.addCard(1, 'featured') : null;
        if (kind === 'news') {
            env.page.heroData = [{ id: 1, view_count: 0 }];
            env.page.featuredData = [{ id: 1, view_count: 0 }];
        }
        env.context.respond = () => response(1, 9);
        await env.show({ id: 1, view_count: 0 });
        assert.match(regular.innerHTML, /9$/);
        assert.equal(other.innerHTML, '');
        if (featured) {
            assert.match(featured.innerHTML, /9$/);
            assert.equal(env.page.heroData[0].view_count, 9);
            assert.equal(env.page.featuredData[0].view_count, 9);
        }
        const stale = { id: 1, view_count: 0, title: '旧列表', publish_date: '2026-01-01' };
        const card = env.page[kind === 'news' ? 'createNewsCard' : 'createPolicyCard'](stale, 0);
        assert.equal(stale.view_count, 9);
        assert.match(card.innerHTML, /data-view-count><i class="fas fa-eye"><\/i> 9/);
        assert.equal(env.calls.length, 2, 'detail view is one GET plus one count POST, card rendering fetches nothing');
    });

    test(`${kind}: opening without a list card still updates source object`, async () => {
        const env = setup(kind);
        const item = { id: 1, view_count: 0 };
        env.context.respond = () => response(1, 8);
        await env.show(item);
        assert.equal(item.view_count, 8);
        assert.equal(env.displayed[0].view_count, 8);
    });

    test(`${kind}: view-count POST refreshes the displayed counter, failure keeps the fetched value`, async () => {
        const env = setup(kind);
        const item = { id: 1, view_count: 0 };
        env.context.respond = () => response(1, 4);
        env.context.respondView = async () => 7;
        await env.show(item);
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(env.displayed[0].view_count, 7);
        assert.equal(item.view_count, 7);
        assert.equal(env.modal.textContent, 7);
        env.context.respond = () => response(1, 9);
        env.context.respondView = async () => null;
        env.page.closeModal();
        await env.show(item);
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(env.displayed[1].view_count, 9, 'failed count POST keeps the fetched detail value');
    });

    for (const failure of ['http', 'html', 'network', 'wrong-id', 'bad-count']) {
        test(`${kind}: ${failure} failure reports error without stale fallback, and permits retry`, async () => {
            const env = setup(kind);
            env.context.respond = () => {
                if (failure === 'http') return { ok: false };
                if (failure === 'html') return { ok: true, headers: { get: () => 'text/html' } };
                if (failure === 'network') throw new Error('offline');
                if (failure === 'wrong-id') return response(2, 3);
                return response(1, 'invalid');
            };
            const item = { id: 1, view_count: 2 };
            await env.show(item);
            assert.equal(env.alerts.length, 1);
            assert.equal(env.displayed.length, 0);
            assert.equal(item.view_count, 2);
            assert.equal(env.modal.style.display, 'none');
            env.context.respond = () => response(1, 3);
            await env.show(item);
            assert.equal(env.displayed.length, 1);
            assert.equal(env.calls.length, 3);
        });
    }
}
