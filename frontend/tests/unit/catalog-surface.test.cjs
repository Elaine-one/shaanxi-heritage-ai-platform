const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function page(file, additions = {}) {
    const context = {
        document: { addEventListener() {} },
        FormData, URLSearchParams,
        Sanitizer: require('./helpers/sanitizer-stub.cjs'),
        ...additions
    };
    context.window = context;
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../js', file), 'utf8'), context);
    return context;
}

test('homepage distinguishes zero from an unavailable count and isolates statistics failures', async () => {
    const fields = {};
    const app = page('pages/index.js', {
        document: { addEventListener() {}, getElementById: id => fields[id] ||= {} },
        API: { heritage: { getStats: async () => ({
            total: 4, by_level: [{ level: '市级', count: 0 }], listed: [{ level: '市级', count: 3 }]
        }) } },
        fetch: async () => { throw new Error('offline'); }
    });
    await app.initStats();
    assert.equal(fields['stat-total'].textContent, 4);
    assert.equal(fields['stat-city'].textContent, 0);
    assert.equal(fields['stat-creations'].textContent, '--');
    app.API.heritage.getStats = async () => { throw new Error('offline'); };
    app.fetch = async () => ({ ok: true, json: async () => ({ total: 7 }) });
    await app.initStats();
    assert.equal(fields['stat-total'].textContent, '--');
    assert.equal(fields['stat-city'].textContent, '--');
    assert.equal(fields['stat-creations'].textContent, 7);
});

test('project detail presents supported claims and keeps personal awards separate', () => {
    const view = page('pages/heritage/heritage-detail.js');
    const html = view.catalogBody({
        id: 17, name: '山歌', canonical_name: '山歌', aliases: ['山歌','号子'],
        sections: [{ title: '乐器', text: '竹笛', sources: ['ref'] }, { title: '歌唱', text: '<b>对答</b>' }],
        sources: [{ id: 'ref', title: '地方志', url: 'https://example.org/book' }],
        recognitions: [
            { level: '省级', batch: 2, applicants: ['甲县','乙县'] },
            { level: '联合国教科文组织', submission_type: '联合申报子项' },
        ],
        people: [
            { name: '甲', relation_type: '创办人' },
            { name: '乙', relation_type: '传承人', designations: [{ level: '县级', batch: 1 }] },
        ],
        regions: [{ name: '甲县', group_id: 'group', role: '相关社区' }],
        organizations: [{ id: 'group', name: '歌社', role: '社团' }],
        places: [{ name: '戏台', kind: '历史展演地', visit_status: '曾演出' }],
        cover: { url: '/media/a.jpg', description: '舞台', review_notes: '内部核查',
            license: 'CC BY', license_url: 'https://example.org/license',
            modification: '裁剪<边框>', changes: '内部修改记录' },
        gallery: [{ url: '/media/a.jpg' }, { url: '/media/b.jpg', creator: '张三' }],
        related_news: [{ id: 4, title: '巡演' }],
    });
    assert.match(html, /乐器[\s\S]*本节资料[\s\S]*歌唱/);
    assert.match(html, /&lt;b&gt;对答/);
    assert.match(html, /甲县、乙县/);
    assert.match(html, /联合申报子项/);
    assert.match(html, /个人认定<\/b> 县级 · 第1批/);
    assert.equal(html.match(/个人认定/g).length, 1);
    assert.match(html, /甲县 · 相关社区 · 歌社/);
    assert.match(html, /历史展演地 · 曾演出/);
    assert.match(html, /news\.html\?id=4/);
    assert.doesNotMatch(html, /内部核查|undefined|<b>对答|暂无历史背景/);
    assert.equal(html.match(/src="\/media\/a.jpg"/g).length, 1);
    assert.match(html, /张三/);
    assert.match(html, /CC BY<\/a> · 裁剪&lt;边框&gt;/);
    assert.doesNotMatch(html, /内部修改记录/);
});

test('detail distinguishes the publication batch from the official extension list title', () => {
    const view = page('pages/heritage/heritage-detail.js');
    const html = view.recognitionRow({
        name: '秦腔', level: '国家级', year: 2008, batch: 2, entry_type: '扩展项目',
        list_name: '第一批国家级非物质文化遗产扩展项目名录'
    });
    assert.match(html, /国家级 · 2008年 · 第2批公布 · 扩展项目/);
    assert.match(html, /名录原名<\/b> 第一批国家级非物质文化遗产扩展项目名录/);
    const unesco = view.recognitionRow({
        name: '西安鼓乐', year: 2009, level: '联合国教科文组织', batch: null,
        list_name: '人类非物质文化遗产代表作名录', entry_type: '人类非物质文化遗产代表作名录'
    });
    assert.equal(unesco.match(/人类非物质文化遗产代表作名录/g).length, 1);
    assert.doesNotMatch(unesco, /批公布|名录原名/);
    assert.match(view.recognitionRow({ list_name: '<名录>' }), /&lt;名录&gt;/);
});

test('detail preserves separate roles and groups for repeated regional identities', () => {
    const view = page('pages/heritage/heritage-detail.js');
    const html = view.catalogBody({
        id: 12, name: '鼓乐',
        regions: [
            { id: 'county', name: '甲县', role: '申报地区' },
            { id: 'county', name: '甲县', role: '相关社区', group_id: 'east' },
            { id: 'county', name: '甲县', role: '相关社区', group_id: 'west' },
        ],
        organizations: [{ id: 'west', name: '西社' }, { id: 'east', name: '东社' }]
    });
    assert.match(html, /甲县 · 申报地区<\/p>/);
    assert.match(html, /甲县 · 相关社区 · 东社/);
    assert.match(html, /甲县 · 相关社区 · 西社/);
});

test('photos retain public attribution, separate collection credits and safe licensing links', () => {
    const view = page('pages/heritage/heritage-detail.js');
    const html = view.photoFigure({
        url: '/media/img.jpg', attribution: '某馆<图集> · CC BY 4.0',
        license: 'CC BY 4.0', license_url: 'https://example.org/license',
        source_url: 'javascript:void(0)', modification: '等比缩放'
    });
    assert.match(html, /某馆&lt;图集&gt; · CC BY 4.0/);
    assert.equal(html.match(/CC BY 4.0/g).length, 1);
    assert.match(html, /href="https:\/\/example.org\/license".*许可说明.*等比缩放/);
    assert.doesNotMatch(html, /javascript:|图片出处/);
    assert.match(view.photoFigure({
        url: '/media/art.jpg', creator: '甲', credit_line: '乙馆收藏'
    }), /甲 · 乙馆收藏/);
});

test('project choices and collections walk API pages without relying on absolute pagination URLs', async () => {
    const calls = [];
    const app = page('core/api.js', { fetch: async url => {
        calls.push(url);
        const n = Number(new URL(url, 'http://localhost').searchParams.get('page'));
        return {
            ok: true, status: 200,
            json: async () => ({
                count: 2, next: n === 1 ? 'http://example.org/page2' : null,
                results: [{ id: n, name: '同名', region: n === 1 ? '甲' : '乙' }]
            })
        };
    }});
    assert.equal((await app.API.heritage.getProjectChoices())[1].region, '乙');
    assert.equal((await app.API.heritage.getUserCollections('name-desc'))[1].id, 2);
    assert.equal(calls.length, 4);
    assert.equal(calls[3], '/api/favorites/?page=2&sort=name-desc');
});

test('catalog keeps current cards while filtering and ignores older responses', async () => {
    const list = {
        innerHTML: '原有卡片',
        setAttribute(key, value) { this[key] = value; },
        removeAttribute(key) { delete this[key]; }
    };
    const waiting = [];
    const view = page('pages/non-heritage-list.js', {
        document: {
            addEventListener() {},
            getElementById: id => id === 'heritage-list' ? list : { value: '' },
            querySelector: () => ({})
        },
        location: { pathname: '/pages/non-heritage-list.html' },
        history: { replaceState() {} },
        API: { heritage: { getAllItems: () => new Promise(resolve => waiting.push(resolve)) } }
    });
    const first = view.loadHeritageItems();
    const second = view.loadHeritageItems();
    assert.equal(list.innerHTML, '原有卡片');
    waiting[0]({ count: 0, results: [] });
    await first;
    assert.equal(list.innerHTML, '原有卡片');
    assert.equal(list['aria-busy'], 'true');
    waiting[1]({ count: 0, results: [] });
    await second;
    assert.match(list.innerHTML, /没有找到/);
    assert.equal(list['aria-busy'], undefined);
});

test('favorites discard late sort results and cancel by favorite id even for withdrawn projects', async () => {
    const waiting = [], calls = [];
    const user = { id: 3, username: 'reader', profile: {} };
    const element = () => ({
        style: {}, addEventListener(key, fn) { this[key] = fn; },
        setAttribute(key, value) { this[key] = value; },
        getAttribute(key) { return this[key]; },
        removeAttribute(key) { delete this[key]; },
        hasAttribute(key) { return key in this; },
    });
    const sort = { ...element(), value: 'date-desc' };
    const count = element();
    const remove = { ...element(), 'data-id': '47' };
    const list = {
        ...element(), appendChild(row) { this.row = row; },
        querySelector(selector) { return selector === '.remove-btn[data-id="47"]' ? remove : null; },
        querySelectorAll() { return this.row ? [this.row] : []; }
    };
    remove.closest = () => ({ remove() { delete list.row; } });
    const fields = { 'favorites-sort': sort, 'favorites-count': count, 'favorites-container': list };
    const document = {
        ...element(), getElementById: id => fields[id] || element(),
        querySelectorAll: () => [], querySelector: () => null,
        createElement: () => ({ ...element(), querySelector: key => key === '.remove-btn' ? remove : element() })
    };
    page('pages/user/profile.js', {
        document, location: { hash: '#favorites' }, addEventListener() {},
        localStorage: { setItem() {}, getItem: () => null },
        getCookie: () => '', checkBackendAuth: async () => user,
        fetch: async (url, options) => {
            if (options?.method === 'DELETE') calls.push(url);
            return { ok: true, json: async () => [] };
        },
        ForumAPI: { getFollowingList: async () => null, getFollowersList: async () => null },
        API: {
            userProfile: { getUserProfile: async () => user },
            heritage: { getUserCollections: order => new Promise(resolve => waiting.push({ order, resolve })) }
        }
    });
    await document.DOMContentLoaded();
    sort.value = 'name-asc';
    const sorted = sort.change();
    assert.deepEqual(waiting.map(job => job.order), ['date-desc', 'name-asc']);
    waiting[1].resolve([{ id: 47, heritage: { id: 7, name: '已撤回', is_active: false } }]);
    await sorted;
    waiting[0].resolve([]);
    await Promise.resolve();
    assert.equal(count.textContent, 1);
    assert.match(list.row.innerHTML, /view-btn" disabled/);
    assert.match(list.row.innerHTML, /remove-btn" data-id="47"/);
    await remove.click();
    assert.deepEqual(calls, ['/api/favorites/47/']);
    assert.equal(count.textContent, 0);
    assert.match(list.innerHTML, /还没有收藏/);
});

test('detail shows verified protection pairs and hides internal catalog annotations', () => {
    const view = page('pages/heritage/heritage-detail.js');
    const html = view.catalogBody({
        id: 19, name: '民歌',
        recognitions: [{
            level: '省级', category: '民间美术（原表类序Ⅶ，今称传统美术）', entry_type: '省级名录项目（序号前标★，已入选第一批国家级名录）',
            applicants: ['甲县', '乙县'], protection_units_at_source: ['乙馆', '甲馆'],
            protection_pairs: { 甲县: '甲馆', 乙县: '乙馆' }
        }],
        regions: [{ name: '甲乡（来源所载流传乡名，现行建制未核）', role: '传承地' }]
    });
    assert.match(html, /甲县 · 甲馆/);
    assert.match(html, /乙县 · 乙馆/);
    assert.match(html, /甲乡（资料所载乡名）/);
    assert.match(html, /已入选第一批国家级名录/);
    assert.match(html, /民间美术/);
    assert.doesNotMatch(html, /序号前标|现行建制未核|原表类序/);
});
