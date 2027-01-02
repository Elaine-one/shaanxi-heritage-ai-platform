const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function surface(viewer = 99) {
    const elements = {};
    for (const id of ['authorProfileLink', 'authorProfileAvatar', 'authorProfileName', 'authorProfileLevel', 'authorProfileBio', 'authorPostCount', 'authorFollowerCount', 'authorFollowingCount', 'followBtn', 'likeBtn', 'likeCount', 'commentToggleCount', 'viewCount', 'favoriteBtn', 'morePostsList']) {
        const classes = new Set();
        elements[id] = { style: {}, addEventListener() {}, querySelectorAll: () => [], classList: {
            add: name => classes.add(name), remove: name => classes.delete(name),
            contains: name => classes.has(name),
            toggle(name, value) { value ? classes.add(name) : classes.delete(name); }
        } };
    }
    const context = vm.createContext({ console, encodeURIComponent,
        Sanitizer: require('./helpers/sanitizer-stub.cjs'),
        localStorage: { getItem: () => JSON.stringify({ id: viewer }) },
        document: { getElementById: id => elements[id] || null }
    });
    const source = fs.readFileSync(path.join(__dirname, '../../js/pages/forum/forum-post.js'), 'utf8');
    vm.runInContext(source + '\nthis.Manager = ForumPostManager;', context);
    const manager = Object.create(context.Manager.prototype);
    manager.postData = { author: { post_count: 4, follower_count: 6, following_count: 2 } };
    manager.loadAuthorMorePosts = id => { manager.requestedAuthor = id; };
    return { manager, elements, context };
}

test('compact author card links to the post author and retains statistics without a second follow button', () => {
    const { manager, elements } = surface();
    manager.renderAuthorCard({ id: 42, username: '测试作者', bio: '非遗见闻', level: 2 });
    assert.equal(elements.authorProfileLink.href, '/pages/profile.html?user=42');
    assert.equal(elements.authorProfileName.textContent, '测试作者');
    assert.equal(elements.authorProfileBio.textContent, '非遗见闻');
    assert.equal(elements.authorPostCount.textContent, 4);
    assert.equal(manager.requestedAuthor, '测试作者');
});

test('more posts uses the author filter and omits the article being read', async () => {
    const { manager, elements, context } = surface();
    delete manager.loadAuthorMorePosts;
    manager.postId = '14';
    let request;
    context.forumAPI = { getPosts: async params => {
        request = params;
        return { results: [{ id: 14, title: '当前帖子' }, { id: 17, title: '另一个帖子', created_at: '2026-01-01T00:00:00Z' }] };
    } };
    await manager.loadAuthorMorePosts('测试作者');
    assert.equal(request.author, '测试作者');
    assert.equal(request.page_size, 6);
    assert.match(elements.morePostsList.innerHTML, /另一个帖子/);
    assert.doesNotMatch(elements.morePostsList.innerHTML, /当前帖子/);
});

test('article follow and interaction states remain functional after removing the duplicate follow control', () => {
    const { manager, elements } = surface(42);
    const post = { author: { id: 42, is_followed: false }, is_liked: true, like_count: 3, comment_count: 2, view_count: 18, is_favorited: true };
    manager.updateActionButtons(post);
    assert.equal(elements.followBtn.classList.contains('hidden'), true);
    assert.equal(elements.likeBtn.classList.contains('liked'), true);
    assert.equal(elements.favoriteBtn.classList.contains('active'), true);
    assert.equal(elements.commentToggleCount.textContent, 2);
    assert.equal(elements.viewCount.textContent, 18);
    manager.updateActionButtons({ ...post, author: { id: 8, is_followed: true } });
    assert.equal(elements.followBtn.classList.contains('hidden'), false);
    assert.equal(elements.followBtn.classList.contains('following'), true);
});

test('post manager calls feature and report endpoints with the forum-api signature', async () => {
    const { manager, elements, context } = surface();
    const calls = [];
    elements.featurePostBtn = { innerHTML: '' };
    elements.reportModal = { classList: { remove() {} } };
    const form = { reset() { form.resetCalled = true; } };
    elements.reportForm = form;
    context.FormData = function MockFormData() {
        return { get: key => key === 'reason' ? '垃圾广告' : key === 'description' ? '补充说明' : null };
    };
    context.forumAPI = {
        setPostFeatured: async postId => {
            calls.push(['feature', postId]);
            return { is_featured: true };
        },
        reportPost: async (postId, reportData) => {
            calls.push(['report', postId, reportData]);
            return {};
        },
    };
    manager.postId = '14';
    manager.showSuccess = () => {};
    manager.showError = message => assert.fail(message);
    await manager.toggleFeature();
    await manager.submitReport();
    assert.equal(calls.length, 2);
    assert.equal(calls[0][0], 'feature');
    assert.equal(calls[0][1], '14');
    assert.equal(calls[1][0], 'report');
    assert.equal(calls[1][1], '14');
    assert.equal(calls[1][2].reason, '垃圾广告');
    assert.equal(calls[1][2].description, '补充说明');
    assert.equal('post' in calls[1][2], false);
    assert.equal(form.resetCalled, true);
});
