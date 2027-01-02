const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../../js/pages/user/user-creation.js'), 'utf8');

function surface() {
    const busy = [];
    const context = vm.createContext({
        console: { log() {}, warn() {}, error() {} }, URLSearchParams, Sanitizer: require('./helpers/sanitizer-stub.cjs'),
        window: {
            checkLoginStatus: async () => false,
            location: { pathname: '/pages/user-creation.html' },
            // 打开作品会经 core/api.js 记录浏览；此处桩化不影响展示断言。
            API: { recordContentView: async () => null },
        },
        document: { addEventListener() {}, querySelector: () => null, getElementById: () => ({ setAttribute: (key, value) => busy.push([key, value]) }) }
    });
    vm.runInContext(source + '\nthis.Manager = UserCreation;', context);
    const manager = Object.create(context.Manager.prototype);
    Object.assign(manager, { currentPage: 1, pageSize: 10, currentSort: 'latest', currentCategory: 'all', creations: [], currentVideoIndex: 0 });
    return { manager, context, busy };
}
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const response = (results, next = null) => ({ ok: true, json: async () => ({ results, next }) });

test('a work opened from creator center becomes the first selected work without duplicate entries', async () => {
    const {manager,context} = surface();
    context.window.location.search = '?creation=8';
    manager.creations = [{id:1},{id:8,title:'对应作品'},{id:9}];
    let renders=0;
    manager.renderCreations=()=>renders++;
    context.fetch=()=>assert.fail('a loaded work needs no additional detail request');
    await manager.openLinkedCreation();
    assert.deepEqual(Array.from(manager.creations,item=>item.id),[8,1,9]);
    assert.equal(renders,1);
});

test('creator center can open a work outside the public first page, and reports unavailable works', async () => {
    const {manager,context} = surface();
    context.window.location.search='?creation=42';
    manager.creations=[{id:1}];
    context.fetch=async url=>{assert.equal(url,'/api/creations/42/');return {ok:true,json:async()=>({id:42})};};
    manager.renderCreations=()=>{};
    await manager.openLinkedCreation();
    assert.equal(manager.creations[0].id,42);
    manager.creations=[];
    context.fetch=async()=>({ok:false});
    let message;
    manager.showError=text=>message=text;
    await manager.openLinkedCreation();
    assert.match(message,/无法查看/);
});

test('a slow earlier category response cannot replace the latest selected category', async () => {
    const { manager, context, busy } = surface();
    const old = deferred(), latest = deferred(), urls = [];
    context.fetch = url => { urls.push(url); return urls.length === 1 ? old.promise : latest.promise; };
    manager.showLoadingSkeleton = () => {};
    manager.renderCreations = () => {};
    manager.renderFeedError = () => assert.fail('stale failure must not replace a newer result');
    manager.currentCategory = 'video';
    const first = manager.loadCreations();
    manager.currentCategory = 'photo';
    const second = manager.loadCreations();
    latest.resolve(response([{ id: 2, type: 'photo' }]));
    await second;
    assert.equal(manager.creations[0].id, 2);
    old.resolve(response([{ id: 1, type: 'video' }]));
    await first;
    assert.equal(manager.creations[0].id, 2);
    assert.equal(manager.isLoading, false);
    assert.equal(new URL(urls[1], 'https://example.invalid').searchParams.get('category'), 'photo');
    assert.deepEqual(busy, [['aria-busy', 'false']]);
});

test('a stale request failure does not erase the newly loaded work', async () => {
    const { manager, context } = surface();
    const old = deferred(); let calls = 0;
    context.fetch = () => ++calls === 1 ? old.promise : Promise.resolve(response([{ id: 7 }]));
    manager.showLoadingSkeleton = manager.renderCreations = () => {};
    manager.renderFeedError = () => assert.fail('old error is no longer relevant');
    const first = manager.loadCreations();
    await manager.loadCreations();
    old.reject(new Error('network failed'));
    await first;
    assert.equal(manager.creations[0].id, 7);
});

test('current network failure leaves a retry surface and clears the busy state', async () => {
    const { manager, context, busy } = surface();
    context.fetch = async () => ({ ok: false });
    manager.showLoadingSkeleton = () => {};
    let errors = 0;
    manager.renderFeedError = () => { errors++; };
    await manager.loadCreations();
    assert.equal(errors, 1);
    assert.equal(manager.isLoading, false);
    assert.deepEqual(busy.at(-1), ['aria-busy', 'false']);
});

test('guest browsing loads work without opening the login dialog', async () => {
    const { manager } = surface();
    const loaded = [];
    for (const name of ['initEventListeners', 'loadStatistics', 'loadCreations', 'loadTrendingTags', 'loadHeritageList']) manager[name] = async () => loaded.push(name);
    manager.showLoginRequired = () => assert.fail('browsing must not require sign-in');
    await manager.init();
    assert.ok(loaded.includes('loadCreations'));
});

test('article content and media attributes cannot inject markup or script URLs', () => {
    const { manager } = surface();
    const article = manager.renderMedia({ type: 'article', title: '<img src=x onerror=alert(1)>', description: '</div><script>alert(1)</script>' });
    assert.ok(article.includes('&lt;script&gt;'));
    assert.ok(!article.includes('<script>'));
    const photo = manager.renderMedia({ type: 'photo', image_url: 'javascript:alert(1)', title: '" onload="alert(1)' });
    assert.ok(!photo.includes('javascript:'));
    assert.ok(photo.includes('&quot;'));
    assert.equal(manager.mediaUrl('user_creations/photo.jpg'), '/media/user_creations/photo.jpg');
});

test('switching media pauses both video and audio without resetting the media source', () => {
    const { manager, context } = surface();
    const media = [{ pauses: 0, pause() { this.pauses++; } }, { pauses: 0, pause() { this.pauses++; } }];
    let plays = 0;
    const nextVideo = { play() { plays++; return Promise.resolve(); }, load() { assert.fail('switching must not reload the source'); } };
    const items = [0, 1].map(index => ({ hidden: index > 0, classList: { toggle() {} }, querySelector: () => index ? nextVideo : null }));
    context.document.querySelectorAll = selector => selector === '.video-item' ? items : media;
    manager.creations = [{ id: 1 }, { id: 2 }];
    manager.isMuted = true;
    manager.updateInteractiveBar = index => assert.equal(index, 1);
    manager.switchVideo(1);
    assert.equal(manager.currentVideoIndex, 1);
    assert.equal(items[0].hidden, true);
    assert.equal(items[1].hidden, false);
    assert.equal(media[0].pauses, 1);
    assert.equal(media[1].pauses, 1);
    assert.equal(plays, 1);
    assert.equal(nextVideo.muted, true);
});

test('favorite feedback uses the existing favorited response contract', async () => {
    const { manager, context } = surface();
    context.window.checkLoginStatus = async () => true;
    manager.creations = [{ id: 3 }];
    manager.getCSRFToken = async () => 'test-csrf';
    let updated = false;
    manager.updateInteractiveBar = () => { updated = true; };
    manager.showSuccess = () => {};
    manager.showError = message => assert.fail(message);
    context.fetch = async (url, options) => {
        assert.equal(url, '/api/creation-favorites/set/');
        assert.deepEqual(JSON.parse(options.body), { creation_id: 3, favorited: true });
        return { ok: true, json: async () => ({ favorited: true }) };
    };
    await manager.handleCollect(3);
    assert.equal(manager.creations[0].is_collected, true);
    assert.equal(updated, true);
});

test('an older favorite check cannot overwrite a newer toggle result', async () => {
    const { manager, context } = surface();
    const pending = deferred();
    context.fetch = () => pending.promise;
    manager.isAuthenticated = true;
    const work = { id: 4 };
    manager.creations = [work];
    const check = manager.syncFavoriteState(work);
    work.favoriteRevision = 1;
    work.is_collected = true;
    pending.resolve({ ok: true, json: async () => ({ favorited: false }) });
    await check;
    assert.equal(work.is_collected, true);
});

test('rapid switches cancel old transitions without hiding the newest work', async () => {
    const { manager, context } = surface();
    const transitions = [];
    const items = [0, 1, 2].map(index => {
        const classes = new Set(index ? [] : ['active']);
        return {
            hidden: index !== 0,
            classList: {
                add: name => classes.add(name), remove: name => classes.delete(name),
                toggle: (name, active) => active ? classes.add(name) : classes.delete(name)
            },
            querySelector: () => null,
            getAnimations() { return transitions.filter(animation => animation.item === this); },
            animate() {
                const finished = deferred();
                const animation = { item: this, finished: finished.promise, complete: finished.resolve, cancel: finished.reject };
                transitions.push(animation);
                return animation;
            }
        };
    });
    context.document.querySelectorAll = selector => selector === '.video-item' ? items : [];
    manager.creations = items.map((_, id) => ({ id }));
    manager.updateInteractiveBar = () => {};
    manager.switchVideo(1, 1);
    manager.switchVideo(2, 1);
    transitions.forEach(animation => animation.complete());
    await Promise.resolve(); await Promise.resolve();
    assert.equal(manager.currentVideoIndex, 2);
    assert.deepEqual(items.map(item => item.hidden), [true, true, false]);
});

test('creation success feedback uses the shared replacement key', () => {
    const { manager, context } = surface();
    const messages = [];
    context.NotificationManager = { success: (message, options) => messages.push({ message, ...options }) };
    manager.showSuccess('点赞成功');
    manager.showSuccess('收藏成功');
    assert.equal(messages[0].key, 'creation-feedback');
    assert.equal(messages[1].key, messages[0].key);
    assert.equal(messages[1].duration, 2400);
});

test('comment refresh uses escaped content and themeable class names', () => {
    const { manager } = surface();
    const html = manager.renderComment({ id: 8, user: { id: 2, username: '<b>读者</b>' }, content: '<script>alert(1)</script>', created_at: '2026-12-03T00:00:00Z' }, { id: 2 });
    assert.ok(html.includes('&lt;script&gt;'));
    assert.ok(html.includes('comment-item-text'));
    assert.ok(!html.includes('style='));
    assert.ok(html.includes('data-comment-id="8"'));
});

test('a slower previous discussion cannot replace the newly selected discussion', async () => {
    const { manager, context } = surface();
    context.window.checkLoginStatus = async () => true;
    const old = deferred(), latest = deferred(), displayed = [];
    context.fetch = url => url.includes('creation_id=1') ? old.promise : latest.promise;
    manager.showCommentsModal = (_, id) => displayed.push(id);
    const first = manager.handleComment(1);
    await Promise.resolve();
    const second = manager.handleComment(2);
    await Promise.resolve();
    latest.resolve({ ok: true, json: async () => [] });
    await second;
    old.resolve({ ok: true, json: async () => [] });
    await first;
    assert.deepEqual(displayed, [2]);
});

test('changing filters invalidates a pending discussion instead of reopening it later', async () => {
    const { manager, context } = surface();
    context.window.checkLoginStatus = async () => true;
    const pending = deferred();
    context.fetch = () => pending.promise;
    manager.showCommentsModal = () => assert.fail('stale discussion reopened after a filter change');
    manager.stopPlayback = () => {};
    const opening = manager.handleComment(1);
    await Promise.resolve();
    manager.showLoadingSkeleton();
    pending.resolve({ ok: true, json: async () => [] });
    await opening;
});

test('the comment button collapses its current dock without issuing another request', async () => {
    const { manager, context } = surface();
    let closed = false;
    manager.commentsCreationId = 3;
    manager.closeCommentsPanel = () => { closed = true; };
    context.fetch = () => assert.fail('collapsing the current dock should not fetch comments');
    await manager.handleComment(3);
    assert.equal(closed, true);
});
