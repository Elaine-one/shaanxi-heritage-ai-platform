const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = file => fs.readFileSync(path.join(__dirname, '../../js', file), 'utf8');

test('forum API maps sorting and encoded search to the existing HTTP contract', async () => {
    const endpoints = [];
    const context = vm.createContext({ URLSearchParams, apiRequest: async url => { endpoints.push(url); } });
    vm.runInContext(source('api/forum-api.js') + '\nthis.api = forumAPI;', context);
    for (const [sort, expected] of [['latest_reply', 'replies'], ['latest_post', 'latest'], ['hot', 'hot'], ['featured', 'featured']]) {
        await context.api.getPosts({ sort, search: '皮影 & 秦腔', tag: '传统戏剧', author: '测试作者', page: 2 });
        const query = new URL(endpoints.at(-1), 'https://example.invalid').searchParams;
        assert.equal(query.get('sort'), expected);
        assert.equal(query.get('q'), '皮影 & 秦腔');
        assert.equal(query.has('search'), false);
        assert.equal(query.get('tag'), '传统戏剧');
        assert.equal(query.get('author'), '测试作者');
        assert.equal(query.get('page'), '2');
    }
});

function managerSurface(response) {
    const list = {
        children: [], _html: '',
        set innerHTML(value) { this._html = value; this.children = []; },
        get innerHTML() { return this._html; },
        querySelector() { return this.children[0] || null; },
        appendChild(child) { this.children.push(child); }
    };
    const more = { style: {} };
    const info = { textContent: 'old result count' };
    const openButton = { innerHTML: '发布新帖', disabled: false, attributes: {},
        setAttribute(name, value) { this.attributes[name] = value; },
        removeAttribute(name) { delete this.attributes[name]; }
    };
    const elements = { postList: list, loadMoreBtn: more, paginationInfo: info, newPostBtn: openButton };
    const context = vm.createContext({
        console,
        Sanitizer: require('./helpers/sanitizer-stub.cjs'),
        document: { addEventListener() {}, getElementById: id => elements[id] },
        forumAPI: { getPosts: async () => response }
    });
    vm.runInContext(source('pages/forum/forum.js') + '\nthis.Manager = ForumManager;', context);
    const manager = Object.create(context.Manager.prototype);
    Object.assign(manager, { currentPage: 1, currentSort: 'latest_reply', currentTag: '', currentSearch: '', hasMorePosts: true, isLoading: false });
    manager.createPostElement = post => ({ id: post.id });
    manager.hideLoadingSkeleton = () => {};
    manager.showError = message => { throw new Error(message); };
    return { manager, list, more, info, openButton };
}

test('empty filter clears old counts and hides load more in the same response', async () => {
    const { manager, list, more, info } = managerSurface({ results: [], count: 0, next: null });
    await manager.loadPosts(true);
    assert.match(list.innerHTML, /暂无符合条件的帖子/);
    assert.equal(info.textContent, '');
    assert.equal(more.style.display, 'none');
    assert.equal(manager.isLoading, false);
});

test('last page hides load more without deleting already loaded posts', async () => {
    const { manager, list, more } = managerSurface({ results: [], count: 1, next: null });
    list.children.push({ id: 1 });
    await manager.loadPosts(false);
    assert.equal(list.children.length, 1);
    assert.equal(list.innerHTML, '');
    assert.equal(more.style.display, 'none');
});

test('first editor show waits for initialization and then opens without another click', async () => {
    const context = vm.createContext({ document: { body: { style: {} } } });
    vm.runInContext(source('components/post-editor.js') + '\nthis.Editor = PostEditor;', context);
    let ready, opened = 0, focused = 0;
    const editor = Object.create(context.Editor.prototype);
    editor.ready = new Promise(resolve => { ready = resolve; });
    editor.options = { mode: 'edit' };
    editor.editor = null;
    const show = editor.show();
    await Promise.resolve();
    assert.equal(opened, 0);
    editor.modal = { classList: { add() { opened++; } }, querySelector: () => ({ focus() { focused++; } }) };
    ready();
    await show;
    assert.equal(opened, 1);
    assert.equal(focused, 1);
    assert.equal(context.document.body.style.overflow, 'hidden');
});

test('publish entry shows progress and ignores repeated clicks until the editor opens', async () => {
    const { manager, openButton } = managerSurface({});
    let finish, opens = 0;
    manager.isLoggedIn = async () => true;
    manager.postEditor = { show() { opens++; return new Promise(resolve => { finish = resolve; }); } };
    const opening = manager.showNewPostModal();
    await Promise.resolve();
    await manager.showNewPostModal();
    assert.equal(opens, 1);
    assert.equal(openButton.disabled, true);
    assert.equal(openButton.attributes['aria-busy'], 'true');
    finish();
    await opening;
    assert.equal(openButton.disabled, false);
    assert.equal(openButton.innerHTML, '发布新帖');
    assert.equal(manager.openingEditor, false);
});

test('plain text editor fallback also resolves readiness', () => {
    const context = vm.createContext({});
    vm.runInContext(source('components/post-editor.js') + '\nthis.Editor = PostEditor;', context);
    const editor = Object.create(context.Editor.prototype);
    const textarea = { addEventListener() {}, value: '' };
    const root = { querySelector: () => textarea };
    let resolved = false;
    editor.modal = { querySelector: () => root };
    editor._readyResolve = () => { resolved = true; };
    editor.fallbackToTextarea();
    assert.equal(resolved, true);
    assert.equal(editor._readyResolve, null);
    assert.equal(editor.editor.getText(), '');
});

test('keyed follow notices replace one another while preserving unrelated errors', () => {
    const element = () => ({
        children: [], dataset: {}, style: {}, classList: { add() {} },
        addEventListener() {}, setAttribute() {},
        appendChild(child) { this.children.push(child); child.parent = this; },
        remove() { this.parent.children = this.parent.children.filter(child => child !== this); }
    });
    const container = element();
    const context = vm.createContext({
        console: { log() {} }, setTimeout() {},
        document: { getElementById: () => container, createElement: element }
    });
    vm.runInContext(source('components/notification-manager.js') + '\nthis.notices = NotificationManager;', context);
    const notices = context.notices;
    const failure = notices.error('请求失败', { duration: 0 });
    const previous = notices.success('已关注', { key: 'forum-follow', duration: 0 });
    const latest = notices.success('已取消关注', { key: 'forum-follow', duration: 0 });
    assert.equal(container.children.length, 2);
    assert.equal(notices.notifications.includes(previous), false);
    assert.equal(notices.notifications.includes(failure), true);
    assert.equal(notices.notifications.includes(latest), true);
});
