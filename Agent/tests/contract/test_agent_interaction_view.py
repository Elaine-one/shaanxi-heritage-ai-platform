"""C38 共享提问组件运行期反例；不访问数据库/网络/真实模型。"""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_question_submission_retry_dedup_disposal_and_safety():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node 未安装，无法运行前端组件反例")
    component = Path(__file__).resolve().parents[3] / "frontend/js/components/agent-interaction.js"
    script = r'''
const assert = require('node:assert/strict');
class Element {
  constructor(tag) {
    this.tagName=tag; this.children=[]; this.listeners={}; this.attrs={};
    this.dataset={}; this.classes=new Set(); this.textContent='';
    this.innerHTML=''; this.hidden=false; this.disabled=false; this.value='';
    this.className='';
    this.classList={
      add:(...names)=>names.forEach(name=>this.classes.add(name)),
      remove:(...names)=>names.forEach(name=>this.classes.delete(name)),
      contains:name=>this.classes.has(name)
        || String(this.className||'').split(/\s+/).indexOf(name)!==-1,
      toggle:(name,force)=>{
        const on=force===undefined? !this.classList.contains(name): Boolean(force);
        if (on) this.classes.add(name); else this.classes.delete(name);
        return on;
      },
    };
  }
  append(...children) {
    children.forEach(child=>{
      if (typeof child==='string') { this.textContent+=child; return; }
      this.children.push(child);
    });
  }
  replaceChildren(...children) { this.children=children; }
  setAttribute(k,v) { this.attrs[k]=v; }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs,k)? this.attrs[k]: null; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(k,v) { this.listeners[k]=v; }
  remove() { this.removed=true; }
  focus() {}
}
global.window={}; global.document={createElement: tag => new Element(tag)};
require(process.argv[1]);
const walk=(node,predicate,out=[])=>{
  if (predicate(node)) out.push(node);
  node.children.forEach(child=>walk(child,predicate,out));
  return out;
};
const byClass=(root,name)=>walk(root,node=>node.classList.contains(name));
(async () => {
  const container=new Element('div'); let calls=0, answered=0, release;
  const payload={prompt:'<script>unsafe()</script>', options:['自驾','公共交通']};
  const widget=window.AgentInteraction.mount({container,payload,
    onSubmit: async () => { calls++; await new Promise(r => release=r); },
    onAnswered: () => answered++});
  // P4：卡片外包装了"头像 + 卡片"行（与消息流同一头像语言）。
  const row=container.children[0];
  assert.equal(row.children[0].className,'agent-question-avatar');
  const card=row.children[1];
  // 提问只以 textContent 呈现，不解析 HTML（<script> 原样显示）。
  assert.equal(card.children[0].textContent,payload.prompt);
  assert.equal(card.children.filter(n => n.tagName==='input').length,0);
  const first=widget.answer('西安');
  assert.equal(await widget.answer('西安'),false); assert.equal(calls,1);
  release(); assert.equal(await first,true); assert.equal(answered,1);
  assert.equal(await widget.answer('西安'),false);
  let attempt=0;
  const retry=window.AgentInteraction.mount({container,payload,
    onSubmit: async () => { if (++attempt===1) throw Error('temporary'); }});
  assert.equal(await retry.answer('西安'),false);
  assert.equal(await retry.answer('西安'),true); assert.equal(attempt,2);
  let restrictedCalls=0;
  const restricted=window.AgentInteraction.mount({container,
    payload:{...payload,allow_free_text:false},
    onSubmit:async()=>restrictedCalls++});
  assert.equal(await restricted.answer('unknown'),false);
  assert.equal(restrictedCalls,0);
  assert.equal(await restricted.answer('自驾'),true);
  const disposed=window.AgentInteraction.mount({container,payload,
    onSubmit:async()=> { throw Error('must not submit'); }});
  disposed.destroy(); assert.equal(await disposed.answer('西安'),false);
  // 显示回调失败不得重发服务端已经接受的答案。
  const localFailure=window.AgentInteraction.mount({container,payload,
    onSubmit:async()=>{}, onAnswered:()=> { throw Error('view'); }});
  assert.equal(await localFailure.answer('西安'),true);
  assert.equal(await localFailure.answer('西安'),false);
  const projectPayload={field:'selected_heritage_ids',multi_select:true,
    allow_free_text:false,options:['皮影戏 · 戏剧 · 西安','剪纸 · 美术 · 延安','按我的收藏推荐']};
  let submitted;
  window.AgentInteraction.mount({container,payload:projectPayload,onSubmit:async text=>submitted=text});
  const choices=byClass(container,'agent-question-option');
  // 项目选项是"名称 + 详情"两行结构；名称仍是 textContent，不拼接 HTML。
  assert.equal(choices[0].children[0].textContent,'皮影戏');
  choices[0].listeners.click(); choices[1].listeners.click();
  // 多选控件是 checkbox 语义：状态同步 aria-checked（不再混用 aria-pressed）。
  assert.equal(choices[0].attrs['aria-checked'],'true');
  assert.equal(choices[1].attrs['aria-checked'],'true');
  assert.equal(choices[0].attrs['aria-pressed'], undefined);
  choices[2].listeners.click();
  assert.equal(choices[0].attrs['aria-checked'],'false');
  assert.equal(choices[1].attrs['aria-checked'],'false');
  byClass(container,'agent-question-confirm')[0].listeners.click();
  await Promise.resolve();
  assert.equal(submitted,'按我的收藏推荐');
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
    result = subprocess.run([node, "-e", script, str(component)],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
