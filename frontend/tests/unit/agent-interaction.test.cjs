/* 统一 Ask 交互规则（真实生产模块 components/agent-interaction.js）。
 *
 * 2026-11-08 阅读与交互统一：单选不自动提交、同一项再点保持、点他项替换；
 * 多选再点取消；"自己填写"是每题显式入口；进度、按钮状态和实际提交值
 * 必须由同一份选择状态生成（不许出现"界面显示 A、提交 B"）。
 *
 * 测试在 Node 内置运行器下跑真实组件，用手写的最小 DOM 隔离浏览器；
 * 不启动服务、不访问网络或业务数据库。
 */
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const review = require('../../js/shared/ask-review.js');

// 选中状态属性与角色一一对应（checkbox→aria-checked，toggle→aria-pressed）。
function pickedState(element) {
    return element.getAttribute('role') === 'checkbox'
        ? (element.getAttribute('aria-checked') || 'false')
        : (element.getAttribute('aria-pressed') || 'false');
}

function makeDom() {
    class Element {
        constructor(tag) {
            this.tagName = String(tag).toUpperCase();
            this.children = [];
            this.parent = null;
            this.attributes = {};
            this.dataset = {};
            this.listeners = {};
            this.textContent = '';
            this.innerHTML = '';
            this.className = '';
            this.hidden = false;
            this.disabled = false;
            this.value = '';
            this.type = '';
            this.placeholder = '';
            this.offsetParent = {};
            this._rect = {top: 0, bottom: 0, height: 0};
            this.scrolled = null;
            const self = this;
            this.classList = {
                add() {
                    const set = new Set(self._classes());
                    Array.prototype.forEach.call(arguments, name => set.add(name));
                    self.className = Array.from(set).join(' ');
                },
                remove() {
                    const set = new Set(self._classes());
                    Array.prototype.forEach.call(arguments, name => set.delete(name));
                    self.className = Array.from(set).join(' ');
                },
                contains(name) {
                    return self._classes().indexOf(name) !== -1;
                },
                toggle(name, force) {
                    const on = force === undefined ? !self.classList.contains(name) : Boolean(force);
                    if (on) self.classList.add(name);
                    else self.classList.remove(name);
                    return on;
                },
            };
        }

        _classes() {
            return String(this.className || '').split(/\s+/).filter(Boolean);
        }

        append() {
            Array.prototype.forEach.call(arguments, node => {
                if (typeof node === 'string') {
                    this.textContent += node;
                    return;
                }
                node.parent = this;
                this.children.push(node);
            });
        }

        replaceChildren() {
            this.children.forEach(child => { child.parent = null; });
            this.children = [];
            this.append.apply(this, arguments);
        }

        setAttribute(name, value) {
            this.attributes[name] = String(value);
        }

        getAttribute(name) {
            return Object.prototype.hasOwnProperty.call(this.attributes, name)
                ? this.attributes[name] : null;
        }

        removeAttribute(name) {
            delete this.attributes[name];
        }

        addEventListener(type, handler) {
            if (!this.listeners[type]) this.listeners[type] = [];
            this.listeners[type].push(handler);
        }

        dispatch(type, event) {
            (this.listeners[type] || []).forEach(handler => handler(event || { type }));
        }

        focus() {
            this.focused = true;
        }

        getBoundingClientRect() {
            return this._rect;
        }

        scrollIntoView(options) {
            this.scrolled = options;
        }

        remove() {
            this.removed = true;
            if (!this.parent) return;
            this.parent.children = this.parent.children.filter(child => child !== this);
            this.parent = null;
        }
    }
    return { document: { createElement: tag => new Element(tag) } };
}

function loadComponent(extraWindow = {}) {
    const dom = makeDom();
    const context = vm.createContext({
        document: dom.document,
        window: Object.assign({}, extraWindow),
        console: { error() {} },
    });
    vm.runInContext(
        fs.readFileSync(path.join(__dirname, '../../js/components/agent-interaction.js'), 'utf8'),
        context,
    );
    return context.window.AgentInteraction;
}

const interaction = loadComponent();

function all(root, predicate) {
    const found = [];
    (function walk(node) {
        if (predicate(node)) found.push(node);
        (node.children || []).forEach(walk);
    }(root));
    return found;
}

function byClass(root, name, index = 0) {
    return all(root, node => node.classList.contains(name))[index] || null;
}

function byQuestionId(root, questionId) {
    return all(root, node => node.dataset && node.dataset.questionId === questionId)[0] || null;
}

function optionsIn(root) {
    return all(root, node => node.classList.contains('agent-question-option'));
}

function mount(payload, extra = {}, component = interaction) {
    // 组件只用 replaceChildren 写入，容器本身不需要 document 归属。
    const container = makeDom().document.createElement('div');
    const calls = [];
    const events = [];
    const handle = component.mount(Object.assign({
        container,
        payload,
        onSubmit: async (...args) => { calls.push(args); },
        onAnswered: answer => events.push(['answered', answer]),
        onStale: () => events.push(['stale']),
        onError: error => events.push(['error', error && error.message]),
        onBusy: busy => events.push(['busy', busy]),
    }, extra));
    return { container, calls, events, handle };
}

const single = (extra = {}) => Object.assign({
    prompt: '从哪里出发？',
    field: 'departure_location',
    options: ['西安', '咸阳', '宝鸡'],
    multi_select: false,
    allow_free_text: true,
}, extra);

const batch = () => ({
    prompt: '还有 2 件事想和你确认',
    questions: [
        {
            id: 'days', prompt: '玩几天？', options: ['3 天', '5 天'],
            multi_select: false, allow_free_text: true,
        },
        {
            id: 'mode', prompt: '怎么出行？', options: ['自驾', '公共交通'],
            multi_select: false, allow_free_text: true,
        },
    ],
    allow_free_text: true,
});

function options(container) {
    return all(container, node => node.classList.contains('agent-question-option'));
}

function progressText(container) {
    return byClass(container, 'agent-question-progress').textContent;
}

function errorText(container) {
    return byClass(container, 'agent-question-error').textContent;
}

test('单选：点击选中不提交；再点同一项取消；点他项替换；确认后提交', async () => {
    const ctx = mount(single());
    const [xian, xianyang, baoji] = options(ctx.container);
    const confirm = byClass(ctx.container, 'agent-question-confirm');

    assert.strictEqual(byClass(ctx.container, 'agent-question-single-tag').textContent, '单选');
    xian.dispatch('click');
    assert.deepStrictEqual(ctx.calls, [], '选中选项本身不自动提交');
    assert.strictEqual(xian.getAttribute('aria-pressed'), 'true');
    assert.strictEqual(confirm.disabled, false);
    assert.strictEqual(progressText(ctx.container), '已填写 1/1');

    xian.dispatch('click');
    assert.strictEqual(xian.getAttribute('aria-pressed'), 'false', '再点同一项取消');
    assert.strictEqual(progressText(ctx.container), '已填写 0/1', '取消后进度回落');
    assert.strictEqual(confirm.disabled, true, '取消后确认禁用');

    baoji.dispatch('click');
    assert.strictEqual(baoji.getAttribute('aria-pressed'), 'true');
    assert.strictEqual(xianyang.getAttribute('aria-pressed'), 'false');

    xianyang.dispatch('click');
    xian.dispatch('click');
    assert.strictEqual(baoji.getAttribute('aria-pressed'), 'false');
    assert.strictEqual(xianyang.getAttribute('aria-pressed'), 'false');
    assert.strictEqual(xian.getAttribute('aria-pressed'), 'true');
    baoji.dispatch('click');

    await ctx.handle.submit();
    assert.deepStrictEqual(ctx.calls, [['宝鸡']], '提交值与界面选中项一致');
    assert.strictEqual(ctx.container.children.length, 0, '提交成功后卡片收起');
});

test('单选：未选择时确认不可提交，缺答提示不伪装成已发送', async () => {
    const ctx = mount(single());
    const confirm = byClass(ctx.container, 'agent-question-confirm');
    assert.strictEqual(confirm.disabled, true);

    confirm.dispatch('click');
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.deepStrictEqual(ctx.calls, []);
    assert.match(errorText(ctx.container), /还有 1 题未回答/);
});

test('多选：标注可多选；再次点击取消；提交值为取消后的集合', async () => {
    const ctx = mount(single({ multi_select: true, prompt: '想去哪些项目？' }));
    assert.ok(byClass(ctx.container, 'agent-question-multi-tag'), '多选卡应有"可多选"标注');
    const [xian, xianyang, baoji] = options(ctx.container);
    const confirm = byClass(ctx.container, 'agent-question-confirm');

    xian.dispatch('click');
    xianyang.dispatch('click');
    assert.strictEqual(progressText(ctx.container), '已填写 1/1');
    xian.dispatch('click');
    assert.strictEqual(pickedState(xian), 'false', '再次点击取消');
    assert.strictEqual(xian.getAttribute('aria-checked'), 'false', 'checkbox 角色同步 aria-checked');
    assert.strictEqual(confirm.disabled, false);

    xianyang.dispatch('click');
    assert.strictEqual(pickedState(xianyang), 'false');
    assert.strictEqual(confirm.disabled, true, '全部取消后回到不可提交');
    assert.strictEqual(progressText(ctx.container), '已填写 0/1');

    xian.dispatch('click');
    baoji.dispatch('click');
    await ctx.handle.submit();
    assert.deepStrictEqual(ctx.calls, [['西安、宝鸡']]);
});

test('批量：可自由前后切换与跳题，最后一题校验全部答案后提交 answers[]', async () => {
    const ctx = mount(batch());
    const confirm = byClass(ctx.container, 'agent-question-confirm');
    const prev = byClass(ctx.container, 'agent-question-prev');
    const step = byClass(ctx.container, 'agent-question-step');
    const tabs = byClass(ctx.container, 'agent-question-tabs');
    const tabButtons = all(ctx.container, node => node.classList.contains('agent-question-tab'));
    const days = byQuestionId(ctx.container, 'days');
    const mode = byQuestionId(ctx.container, 'mode');
    assert.strictEqual(step.textContent, '第 1 / 2 题');
    assert.strictEqual(tabs.hidden, false);
    assert.strictEqual(tabButtons.length, 2);
    assert.strictEqual(tabButtons[0].getAttribute('aria-current'), 'step');
    assert.strictEqual(tabButtons[1].getAttribute('aria-current'), 'false');
    assert.strictEqual(days.hidden, false, '第一题应可见');
    assert.strictEqual(mode.hidden, true, '第二题应先隐藏');
    assert.strictEqual(prev.hidden, false, '上一题按钮位置固定');
    assert.strictEqual(prev.disabled, true, '第一题不能回退');
    assert.strictEqual(progressText(ctx.container), '已填写 0/2 · 还有 2 题未答');
    assert.strictEqual(confirm.disabled, false, '未填写也可以向后切换');
    assert.strictEqual(confirm.textContent, '下一题');

    confirm.dispatch('click'); // 未作答也可进入第二题
    assert.strictEqual(step.textContent, '第 2 / 2 题');
    assert.strictEqual(days.hidden, true);
    assert.strictEqual(mode.hidden, false);
    assert.strictEqual(prev.disabled, false);
    assert.strictEqual(confirm.disabled, true, '最后一题缺答不能提交');
    assert.strictEqual(confirm.textContent, '确认并继续');

    tabButtons[0].dispatch('click'); // tab 直接跳回第一题
    assert.strictEqual(step.textContent, '第 1 / 2 题');
    assert.strictEqual(days.hidden, false);
    optionsIn(days)[0].dispatch('click'); // 第一题 3 天
    assert.strictEqual(progressText(ctx.container), '已填写 1/2 · 还有 1 题未答');
    assert.strictEqual(tabButtons[0].classList.contains('is-answered'), true);
    assert.strictEqual(tabButtons[0].textContent, '✓ 1');

    tabButtons[1].dispatch('click'); // tab 直接跳到第二题
    assert.strictEqual(step.textContent, '第 2 / 2 题');
    assert.strictEqual(mode.hidden, false);
    assert.strictEqual(confirm.disabled, true);
    optionsIn(mode).find(button => button.dataset.option === '自驾').dispatch('click');
    assert.strictEqual(progressText(ctx.container), '已填写 2/2');
    assert.strictEqual(tabButtons[1].classList.contains('is-answered'), true);
    assert.strictEqual(confirm.disabled, false);

    prev.dispatch('click'); // 返回第一题，已选状态保留
    assert.strictEqual(step.textContent, '第 1 / 2 题');
    assert.strictEqual(days.hidden, false);
    assert.strictEqual(confirm.textContent, '下一题');
    confirm.dispatch('click'); // 再回到第二题

    await ctx.handle.submit();
    // vm 沙箱创建的对象与测试文件不同源，按序列化后的结构比较。
    assert.deepStrictEqual(JSON.parse(JSON.stringify(ctx.calls)), [[null, {
        answers: [
            { id: 'days', answer: '3 天' },
            { id: 'mode', answer: '自驾' },
        ],
    }]]);
});

test('批量：上一题与下一题同处底部操作区，切题自动滚入视口', () => {
    const component = loadComponent({ innerHeight: 600 });
    const ctx = mount(batch(), {}, component);
    const actions = byClass(ctx.container, 'agent-question-actions');
    const prev = byClass(ctx.container, 'agent-question-prev');
    const confirm = byClass(ctx.container, 'agent-question-confirm');
    const card = byClass(ctx.container, 'agent-question');
    assert.ok(actions.children.includes(prev), '上一题必须与下一题在同一操作区');
    assert.ok(actions.children.indexOf(prev) < actions.children.indexOf(confirm));

    // 切题后卡片整体落到视口上方：自动滚到最近可见位置。
    card._rect = { top: -40, bottom: 240, height: 280 };
    confirm.dispatch('click');
    assert.deepStrictEqual(JSON.parse(JSON.stringify(card.scrolled)), { block: 'nearest', inline: 'nearest' });

    // 卡片高于视口时优先把底部操作区滚入视野。
    card.scrolled = null;
    card._rect = { top: 0, bottom: 800, height: 800 };
    actions._rect = { top: 700, bottom: 780, height: 80 };
    prev.dispatch('click');
    assert.deepStrictEqual(JSON.parse(JSON.stringify(actions.scrolled)), { block: 'nearest', inline: 'nearest' });
});

test('批量：滚动容器裁切卡片时也按容器可见范围滚入视口', () => {
    const component = loadComponent({
        innerHeight: 600,
        getComputedStyle: node => node._style || {},
    });
    const ctx = mount(batch(), {}, component);
    const card = byClass(ctx.container, 'agent-question');
    const confirm = byClass(ctx.container, 'agent-question-confirm');
    // 外层滚动容器只有 400px 可见高度；卡片在窗口内但超出容器底部。
    ctx.container._style = { overflowY: 'auto' };
    ctx.container._rect = { top: 0, bottom: 400, height: 400 };
    card._rect = { top: 300, bottom: 580, height: 280 };
    card.scrolled = null;
    confirm.dispatch('click');
    assert.deepStrictEqual(JSON.parse(JSON.stringify(card.scrolled)),
        { block: 'nearest', inline: 'nearest' });
});

test('草稿持久化：刷新后恢复题号、选项与自定义文本，提交后清除', async () => {
    const store = new Map();
    const sessionStorage = {
        getItem: key => store.has(key) ? store.get(key) : null,
        setItem: (key, value) => store.set(key, String(value)),
        removeItem: key => store.delete(key),
    };
    const component = loadComponent({ sessionStorage });
    const payload = Object.assign(batch(), { interaction_id: 'i-persist' });
    const first = mount(payload, {}, component);
    optionsIn(byQuestionId(first.container, 'days'))[0].dispatch('click');
    byClass(first.container, 'agent-question-confirm').dispatch('click');
    const modeInput = byClass(
        byQuestionId(first.container, 'mode'), 'agent-question-custom-input');
    modeInput.value = '自驾';
    modeInput.dispatch('input');
    assert.ok(store.has('heritage-agent-question-draft:i-persist'));

    const second = mount(payload, {}, component);
    assert.strictEqual(
        byClass(second.container, 'agent-question-step').textContent, '第 2 / 2 题');
    assert.strictEqual(byQuestionId(second.container, 'mode').hidden, false);
    assert.strictEqual(
        byClass(byQuestionId(second.container, 'mode'),
            'agent-question-custom-input').value, '自驾');
    assert.strictEqual(
        byClass(second.container, 'agent-question-progress').textContent, '已填写 2/2');
    await second.handle.submit();
    assert.strictEqual(store.has('heritage-agent-question-draft:i-persist'), false);
});

test('其他：与预设选项同组、输入框直接可见；输入即选中、提交自定义原文', async () => {
    const ctx = mount(single());
    const chip = byClass(ctx.container, 'agent-question-custom-chip');
    const input = byClass(ctx.container, 'agent-question-custom-input');
    assert.ok(chip && input, '「其他：输入框」应与预设选项同组直接可见');
    assert.strictEqual(chip.getAttribute('aria-pressed'), 'false');
    assert.strictEqual(progressText(ctx.container), '已填写 0/1', '只出现输入框不算已填写');

    input.value = '从渭南出发';
    input.dispatch('input');
    assert.strictEqual(chip.getAttribute('aria-pressed'), 'true', '输入即选中「其他」');
    assert.strictEqual(progressText(ctx.container), '已填写 1/1');

    await ctx.handle.submit();
    assert.deepStrictEqual(ctx.calls, [['从渭南出发']], '提交值是输入的原文');
});

test('开放题无预设选项：不显示「其他：」前缀，直接输入答案', () => {
    const ctx = mount({
        prompt: '从哪出发？',
        questions: [{ id: 'departure', prompt: '你从哪儿出发？' }],
        allow_free_text: true,
    });
    assert.strictEqual(byClass(ctx.container, 'agent-question-custom-chip'), null);
    const input = byClass(ctx.container, 'agent-question-custom-input');
    assert.ok(input && byClass(ctx.container, 'agent-question-custom-item')
        .classList.contains('is-open-question'));
    input.value = '武汉';
    input.dispatch('input');
    assert.strictEqual(progressText(ctx.container), '已填写 1/1');
    assert.strictEqual(byClass(ctx.container, 'agent-question-confirm').disabled, false);
});

test('输入框回车：非最后一题前进，最后一题全部答完提交', async () => {
    const ctx = mount(batch());
    const mode = byQuestionId(ctx.container, 'mode');
    const step = byClass(ctx.container, 'agent-question-step');
    // batch() 第一题有选项：用主输入框填入当前题，再按回车前进。
    assert.strictEqual(ctx.handle.answer('3 天'), true);
    assert.strictEqual(step.textContent, '第 2 / 2 题');
    const modeInput = byClass(mode, 'agent-question-custom-input');
    modeInput.value = '自驾';
    modeInput.dispatch('input');
    modeInput.dispatch('keydown', {
        key: 'Enter', isComposing: false, preventDefault() {},
    });
    await Promise.resolve();
    assert.deepStrictEqual(JSON.parse(JSON.stringify(ctx.calls)), [[null, {
        answers: [
            { id: 'days', answer: '3 天' },
            { id: 'mode', answer: '自驾' },
        ],
    }]]);
});

test('多行输入与收起：Shift+Enter 不前进，Enter 前进；卡片可收起展开', () => {
    const ctx = mount(batch());
    const days = byQuestionId(ctx.container, 'days');
    const input = byClass(days, 'agent-question-custom-input');
    const step = byClass(ctx.container, 'agent-question-step');
    assert.strictEqual(input.tagName, 'TEXTAREA');
    input.value = '3 天';
    input.dispatch('input');
    input.dispatch('keydown', {
        key: 'Enter', shiftKey: true, isComposing: false, preventDefault() {},
    });
    assert.strictEqual(step.textContent, '第 1 / 2 题');
    input.dispatch('keydown', {
        key: 'Enter', shiftKey: false, isComposing: false, preventDefault() {},
    });
    assert.strictEqual(step.textContent, '第 2 / 2 题');

    const card = byClass(ctx.container, 'agent-question');
    const collapse = byClass(ctx.container, 'agent-question-collapse');
    assert.ok(card && collapse);
    collapse.dispatch('click');
    assert.ok(card.classList.contains('is-minimized'));
    assert.strictEqual(collapse.getAttribute('aria-expanded'), 'false');
    collapse.dispatch('click');
    assert.ok(!card.classList.contains('is-minimized'));

    const tabs = byClass(ctx.container, 'agent-question-tabs');
    assert.strictEqual(tabs.getAttribute('role'), 'tablist');
    const tabButtons = all(ctx.container, node => node.classList.contains('agent-question-tab'));
    assert.strictEqual(tabButtons[1].getAttribute('aria-selected'), 'true');
    assert.strictEqual(tabButtons[0].getAttribute('aria-selected'), 'false');
});

test('其他 chip：单选重复点击保持选中，多选再次点击取消', () => {
    const singleCtx = mount(single());
    singleCtx.handle; // 挂载
    const singleChip = byClass(singleCtx.container, 'agent-question-custom-chip');
    const singleInput = byClass(singleCtx.container, 'agent-question-custom-input');
    singleInput.value = '汉中';
    singleInput.dispatch('input');
    singleChip.dispatch('click');
    assert.strictEqual(singleChip.getAttribute('aria-pressed'), 'true', '单选重复点击不取消');
    assert.strictEqual(progressText(singleCtx.container), '已填写 1/1');

    const multiCtx = mount(single({ multi_select: true, prompt: '想去哪些项目？' }));
    const multiChip = byClass(multiCtx.container, 'agent-question-custom-chip');
    const multiInput = byClass(multiCtx.container, 'agent-question-custom-input');
    assert.strictEqual(multiChip.getAttribute('role'), 'checkbox', '多选「其他」是 checkbox 语义');
    multiInput.value = '特殊安排';
    multiInput.dispatch('input');
    assert.strictEqual(pickedState(multiChip), 'true');
    assert.strictEqual(multiChip.getAttribute('aria-checked'), 'true');
    multiChip.dispatch('click');
    assert.strictEqual(pickedState(multiChip), 'false', '多选再次点击取消');
    assert.strictEqual(multiChip.getAttribute('aria-checked'), 'false');
    assert.strictEqual(multiInput.value, '');
    assert.strictEqual(progressText(multiCtx.container), '已填写 0/1');
});

test('预设与自定义互斥：先选预设再输入，或输入后点预设，界面/计数/提交值一致', async () => {
    const ctx = mount(single());
    const [xian] = options(ctx.container);
    const chip = byClass(ctx.container, 'agent-question-custom-chip');
    const input = byClass(ctx.container, 'agent-question-custom-input');

    xian.dispatch('click');
    input.value = '汉中市';
    input.dispatch('input');
    assert.strictEqual(xian.getAttribute('aria-pressed'), 'false', '输入自定义会取消预设选中');

    xian.dispatch('click');
    assert.strictEqual(input.value, '', '切回预设会清空自定义输入');
    assert.strictEqual(chip.getAttribute('aria-pressed'), 'false');
    assert.strictEqual(xian.getAttribute('aria-pressed'), 'true');
    assert.strictEqual(progressText(ctx.container), '已填写 1/1');

    await ctx.handle.submit();
    assert.deepStrictEqual(ctx.calls, [['西安']], '提交值是当前界面显示的预设项');
});

test('清空自定义文本：计数回落、确认禁用，不会提交空答案', async () => {
    const ctx = mount(single());
    const input = byClass(ctx.container, 'agent-question-custom-input');
    input.value = '汉中';
    input.dispatch('input');
    assert.strictEqual(progressText(ctx.container), '已填写 1/1');

    input.value = '   ';
    input.dispatch('input');
    assert.strictEqual(progressText(ctx.container), '已填写 0/1');
    assert.strictEqual(byClass(ctx.container, 'agent-question-confirm').disabled, true);

    await ctx.handle.submit();
    assert.deepStrictEqual(ctx.calls, []);
});

test('仅选项题：主输入框自由文本被拒绝，命中选项时按选项选中', () => {
    const ctx = mount({
        prompt: '怎么出行？',
        questions: [{
            id: 'mode', prompt: '怎么出行？',
            options: ['自驾', '公共交通', '咸阳'],
            multi_select: false, allow_free_text: false,
        }],
        allow_free_text: false,
    });

    assert.strictEqual(ctx.handle.answer('包车'), false);
    assert.match(errorText(ctx.container), /请使用上面的选项回答/);
    assert.strictEqual(progressText(ctx.container), '已填写 0/1');

    assert.strictEqual(ctx.handle.answer('咸阳'), true);
    assert.strictEqual(progressText(ctx.container), '已填写 1/1');
    const xianyang = options(ctx.container)[2];
    assert.strictEqual(xianyang.getAttribute('aria-pressed'), 'true');
    assert.deepStrictEqual(ctx.calls, [], '批量卡由确认键统一提交');
});

test('单选题卡：主输入框发送即提交（两页 sendMessage 的既有语义）', async () => {
    const ctx = mount(single());
    const answered = ctx.handle.answer('渭南');
    assert.ok(answered && typeof answered.then === 'function', '返回 Promise 供两页 await');
    assert.strictEqual(await answered, true);
    assert.deepStrictEqual(ctx.calls, [['渭南']]);
    assert.strictEqual(ctx.container.children.length, 0);
});

test('主输入逐题回复：填入当前题并前进，全部填完后提示改用确认按钮', () => {
    const ctx = mount(batch());
    const step = byClass(ctx.container, 'agent-question-step');
    assert.strictEqual(ctx.handle.answer('3 天'), true);
    assert.strictEqual(progressText(ctx.container), '已填写 1/2 · 还有 1 题未答');
    assert.strictEqual(step.textContent, '第 2 / 2 题', '答完当前题自动前进到下一题');
    assert.strictEqual(ctx.handle.answer('自驾'), true);
    assert.strictEqual(progressText(ctx.container), '已填写 2/2');
    assert.strictEqual(ctx.handle.answer('随便'), false);
    assert.match(errorText(ctx.container), /点「确认并继续」/);
});

test('提交中：按钮显示进度、控件禁用；成功后触发 onAnswered 并收起', async () => {
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    const ctx = mount(single(), { onSubmit: () => pending });
    options(ctx.container)[0].dispatch('click');
    const confirm = byClass(ctx.container, 'agent-question-confirm');

    const submitting = ctx.handle.submit();
    assert.strictEqual(confirm.textContent, '正在提交…');
    assert.strictEqual(confirm.disabled, true);
    assert.ok(options(ctx.container)[0].disabled, '提交中选项被禁用');
    assert.deepStrictEqual(ctx.events.filter(item => item[0] === 'busy').pop(), ['busy', true]);

    release();
    await submitting;
    assert.deepStrictEqual(ctx.events.filter(item => item[0] === 'answered'), [['answered', '西安']]);
    assert.strictEqual(ctx.container.children.length, 0);
});

test('过期交互：卡片移除并交给 onStale 重新同步，不当作可重试错误', async () => {
    const stale = Object.assign(new Error('interaction 已消费'), { code: 'INTERACTION_NOT_FOUND' });
    const ctx = mount(single(), { onSubmit: async () => { throw stale; } });
    options(ctx.container)[0].dispatch('click');

    assert.strictEqual(await ctx.handle.submit(), false);
    assert.strictEqual(ctx.container.children.length, 0);
    assert.deepStrictEqual(ctx.events.filter(item => item[0] === 'stale'), [['stale']]);
    assert.strictEqual(byClass(ctx.container, 'agent-question-error'), null, '过期卡不留错误提示');
});

test('收藏项目选择：多选下「按我的收藏推荐」与具体项目互斥', async () => {
    const ctx = mount(single({
        field: 'selected_heritage_ids',
        prompt: '想去看哪些项目？',
        multi_select: true,
        options: ['凤翔木版年画 · 传统美术 · 宝鸡', '耀州窑陶瓷 · 传统技艺 · 铜川', '按我的收藏推荐'],
    }));
    assert.ok(byClass(ctx.container, 'is-project-selection'), '沿用项目卡布局类');
    const [wood, kiln, favorite] = options(ctx.container);

    favorite.dispatch('click');
    wood.dispatch('click');
    assert.strictEqual(pickedState(favorite), 'false', '选了具体项目就放弃默认推荐');
    assert.strictEqual(pickedState(wood), 'true');
    assert.strictEqual(wood.getAttribute('aria-checked'), 'true');

    favorite.dispatch('click');
    await ctx.handle.submit();
    assert.deepStrictEqual(ctx.calls, [['按我的收藏推荐']], '选默认推荐时不混入具体项目');
});

test('多选顺序一致性：正/反/取消重选经真实组件提交，保存的答案回看还原出同一选中项', async () => {
    // 用户复现的缺陷：组件按 Set 点击顺序拼接（先选木版年画再选皮影戏
    // → "木版年画、皮影戏"），回看却按原选项顺序枚举 → 认不出。
    // 修复后组件按题目原选项顺序确定性编码，三种操作序列必须得到
    // 同一提交文本与同一回看选中项。
    const scenario = async (clicks) => {
        const ctx = mount(single({
            multi_select: true,
            prompt: '想看哪些项目？',
            options: ['皮影戏', '木版年画'],
        }));
        for (const option of clicks) {
            options(ctx.container).find(b => b.dataset.option === option).dispatch('click');
        }
        await ctx.handle.submit();
        assert.strictEqual(ctx.calls.length, 1, '三种序列都应成功提交一次');
        return ctx.calls[0][0];
    };
    const forward = await scenario(['皮影戏', '木版年画']);
    const backward = await scenario(['木版年画', '皮影戏']);
    const cancelReselect = await scenario(['皮影戏', '皮影戏', '木版年画', '皮影戏']);
    // 确定性编码：提交文本与点击顺序无关。
    assert.strictEqual(forward, '皮影戏、木版年画', forward);
    assert.strictEqual(backward, '皮影戏、木版年画', `反向选择也按原选项顺序编码（实际 ${backward}）`);
    assert.strictEqual(cancelReselect, '皮影戏、木版年画', `取消后重选同样编码（实际 ${cancelReselect}）`);
    // 保存的答案经回看还原：三种操作得到同一选中项。
    const opts = ['皮影戏', '木版年画'];
    const expected = { kind: 'resolved', selected: ['皮影戏', '木版年画'], extra: '' };
    assert.deepStrictEqual(review.resolveSelections(opts, true, forward), expected);
    assert.deepStrictEqual(review.resolveSelections(opts, true, backward), expected,
        '历史点击顺序文本之外，新编码必须能还原');
    assert.deepStrictEqual(review.resolveSelections(opts, true, cancelReselect), expected);
});

test('多选历史记录无法可靠还原时保留原文，不认定为自定义输入', () => {
    const opts = ['皮影戏', '木版年画'];
    // 旧组件按点击顺序保存的记录：还原不出唯一子集 → 原文保留。
    assert.deepStrictEqual(review.resolveSelections(opts, true, '木版年画、皮影戏'),
        { kind: 'raw', selected: [], extra: '木版年画、皮影戏' });
    // 自定义文本同样保留原文（无法与历史顺序区分，不伪造勾选）。
    assert.deepStrictEqual(review.resolveSelections(opts, true, '上午紧凑下午轻松'),
        { kind: 'raw', selected: [], extra: '上午紧凑下午轻松' });
});

test('批量卡内项目题按题启用：项目布局、收藏互斥与普通题互不干扰', async () => {
    // 2026-11-08 缺口：项目判定只看顶层单题——批量内 field 为
    // selected_heritage_ids 的题丢了项目布局与收藏互斥。
    const ctx = mount({
        prompt: '还有 2 件事想和你确认',
        allow_free_text: true,
        questions: [
            {
                id: 'items', prompt: '想看哪些项目？', field: 'selected_heritage_ids',
                multi_select: true, allow_free_text: false,
                options: ['陕西皮影戏 · 传统戏剧 · 陕西', '凤翔泥塑 · 传统美术 · 宝鸡', '按我的收藏推荐'],
            },
            {
                id: 'mode', prompt: '怎么走？', field: 'travel_mode',
                multi_select: false, allow_free_text: true,
                options: ['自驾', '公共交通'],
            },
        ],
    });
    const projectRow = byQuestionId(ctx.container, 'items');
    assert.ok(projectRow.classList.contains('is-project-selection'), '项目题按题加布局类');
    assert.ok(!byQuestionId(ctx.container, 'mode')
        .classList.contains('is-project-selection'), '普通题不继承项目布局');

    const projectButtons = optionsIn(projectRow);
    projectButtons[0].dispatch('click');
    projectButtons[1].dispatch('click');
    assert.deepStrictEqual(
        [pickedState(projectButtons[0]), pickedState(projectButtons[1])], ['true', 'true'],
        '项目题可多选');
    projectButtons[2].dispatch('click');  // 按我的收藏推荐
    assert.deepStrictEqual(
        [pickedState(projectButtons[0]), pickedState(projectButtons[1]),
         pickedState(projectButtons[2])], ['false', 'false', 'true'],
        '收藏推荐与具体项目互斥');
    projectButtons[2].dispatch('click');  // 再次点击取消
    assert.strictEqual(pickedState(projectButtons[2]), 'false', '收藏推荐再次点击取消');
    projectButtons[0].dispatch('click');

    const modeRow = byQuestionId(ctx.container, 'mode');
    assert.strictEqual(modeRow.hidden, true, '第二题在进入前保持隐藏');
    byClass(ctx.container, 'agent-question-confirm').dispatch('click');
    assert.strictEqual(modeRow.hidden, false, '答完项目题后进入下一题');
    optionsIn(modeRow).find(button => button.dataset.option === '自驾').dispatch('click');

    await ctx.handle.submit();
    assert.deepStrictEqual(JSON.parse(JSON.stringify(ctx.calls)), [[null, {
        answers: [
            { id: 'items', answer: '陕西皮影戏 · 传统戏剧 · 陕西' },
            { id: 'mode', answer: '自驾' },
        ],
    }]]);
});

test('批量卡内项目题：单题卡顶层 field 判定保持兼容', () => {
    const ctx = mount(single({
        field: 'selected_heritage_ids',
        prompt: '想去看哪些项目？',
        multi_select: true,
        options: ['陕西皮影戏 · 传统戏剧 · 陕西', '按我的收藏推荐'],
    }));
    const item = byClass(ctx.container, 'agent-question-single-item');
    assert.ok(item.classList.contains('is-project-selection'), '单题项目卡兼容');
});
