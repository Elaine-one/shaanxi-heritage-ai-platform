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
  constructor(tag) { this.tagName=tag; this.children=[]; this.listeners={}; this.attrs={}; this.classList={add:()=>{}}; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children=children; }
  setAttribute(k,v) { this.attrs[k]=v; }
  addEventListener(k,v) { this.listeners[k]=v; }
  remove() { this.removed=true; }
}
global.window={}; global.document={createElement: tag => new Element(tag)};
require(process.argv[1]);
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
  const project=container.children[0].children[1], choices=project.children[1].children;
  assert.equal(choices[0].children[0].textContent,'皮影戏');
  choices[0].listeners.click(); choices[1].listeners.click();
  assert.equal(choices[0].attrs['aria-pressed'],'true');
  assert.equal(choices[1].attrs['aria-pressed'],'true');
  choices[2].listeners.click();
  assert.equal(choices[0].attrs['aria-pressed'],'false');
  assert.equal(choices[1].attrs['aria-pressed'],'false');
  project.children[2].listeners.click();
  await Promise.resolve();
  assert.equal(submitted,'按我的收藏推荐');
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
    result = subprocess.run([node, "-e", script, str(component)],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
