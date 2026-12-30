'use strict';
/* 思考展示的入口接线回归（跟随/展开/计时等行为逻辑由
   thinking-row-behavior.test.cjs 用 DOM 替身实际执行覆盖）：
   两对话入口均接入 shared/thinking-row.js 共享控制器，页面不再各自
   复制实现；挂起保留、重连续接、终态归档、历史恢复的接线语义与
   两入口一致性在此锁定。 */

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '../../..');
const read = (rel) => fs.readFileSync(path.join(root, rel), 'utf8');
const workbench = read('frontend/js/pages/agent-workbench.js');
const compact = read('frontend/js/pages/user/compact-planning.js');
const css = read('frontend/css/pages/agent-workbench.css');
const shared = read('frontend/js/shared/thinking-row.js');
const awHtml = read('frontend/pages/agent-workbench.html');
const profileHtml = read('frontend/pages/profile.html');

test('两入口均接入共享思考行控制器，且不再各自复制实现', () => {
  for (const [name, source] of [['workbench', workbench], ['compact', compact]]) {
    assert.ok(source.includes('C71ThinkingRow.createStream'), `${name} 接入控制器`);
    assert.ok(source.includes('.applyDelta('), `${name} 增量走控制器`);
    assert.ok(!source.includes('function buildThinkingRow'), `${name} 不再自带行构建`);
    assert.ok(!source.includes('function firstLineOfLastParagraph'), `${name} 不再自带预览提取`);
    assert.ok(!source.includes('scrollHeight - 24'), `${name} 不再自带贴底启发式`);
  }
  // 共享模块持有跟随状态机、首帧锚定与整段回填（行为见 behavior 测试）。
  assert.ok(shared.includes('FOLLOW_THRESHOLD_PX'));
  assert.ok(shared.includes('resume()'));
});

test('HTML 按序加载共享模块并同步版本参数', () => {
  // (?=["']) 结尾边界：版本号后必须紧跟引号，带更长后缀的值不误匹配。
  for (const [html, entry] of [
    [awHtml, /agent-workbench\.js\?v=20261230(?=["'])/],
    [profileHtml, /compact-planning\.js\?v=20261230a(?=["'])/],
  ]) {
    const sharedAt = html.search(/thinking-row\.js\?v=20261224(?=["'])/);
    assert.ok(sharedAt >= 0, 'thinking-row.js 已引入');
    const mergeAt = html.search(/transcript-merge\.js\?v=20261230(?=["'])/);
    assert.ok(mergeAt >= 0 && mergeAt < html.search(entry), '两入口均先加载转录合并模块');
    assert.ok(html.search(entry) > sharedAt, '入口脚本在共享模块之后加载');
  }
});

test('思考正文限高内滚（220px）与运行态样式由 CSS 承担', () => {
  assert.ok(css.includes('max-height: 220px; overflow-y: auto'));
  assert.ok(css.includes('.thinking-row.is-running > summary'));
});

test('工作台挂起保留与重连续接的接线语义', () => {
  // 挂起等答占位清理不丢思考留档；恢复时移除已被实时行完全包含的旧
  // 留档行，移除后清空的占位按同一判据一并清理（不留空壳气泡）。
  assert.ok(workbench.includes("&& !node.querySelector('.thinking-text')?.textContent"));
  assert.ok(workbench.includes('removeSupersededThinkingRows'));
  assert.ok(workbench.includes("node.querySelector('.thinking-row')?.remove()"));
  assert.ok(workbench.includes("if (!content && !hasThinking) node.remove()"));
  // 重连续接：累计状态（文本/净时长/锚点）跨 streamRun 续接。
  assert.ok(workbench.includes('options.thinkingState'));
  assert.ok(workbench.includes('// 续接重连前已累计的思考，终态归档不丢段。'));
  assert.ok(workbench.includes('thinkingState,'));
  assert.ok(workbench.includes('thinkingDurationMs: thinkingState.activeMs'));
  assert.ok(workbench.includes('thinkingText: thinkingState.text'));
});

test('简略入口挂起保留与恢复重建的接线语义', () => {
  // 无正文但有思考时保留对话行（行定格）；恢复重建行后整段回填并展开，
  // 旧定格留档行被实时行完全包含，一并移除（两入口同型）。
  assert.ok(compact.includes("} else if (thinking.body.textContent) {"));
  assert.ok(compact.includes('if (thinkingState.text) thinkingStream.resume();'));
  assert.ok(compact.includes('previousThinking.row.remove()'));
  assert.ok(compact.includes('thinkingDurationMs: thinkingState.activeMs'));
});

test('历史恢复（刷新）两入口同口径渲染留档思考行', () => {
  assert.ok(workbench.includes('C71ThinkingRow.buildSettled'));
  assert.ok(compact.includes('C71ThinkingRow.buildSettled'));
  assert.ok(workbench.includes('thinking_duration_ms'));
  assert.ok(compact.includes('thinking_duration_ms'));
  // 后端在展示开关关闭时不投影时长字段（口径完整，FIX-04）。
  const routes = read('Agent/api_v1/routes.py');
  assert.ok(routes.includes('presentation.pop("thinking_duration_ms", None)'));
});

test('agent-process keeps thinking row hidden when no thinking content exists', () => {
  // 关闭思考展示（无思考内容）时过程行不因空思考行而改变隐藏判定。
  const processJs = read('frontend/js/components/agent-process.js');
  assert.ok(processJs.includes("!body.querySelector('.thinking-text:not(:empty)')"));
});
