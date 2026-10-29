/* 独立交互样稿：无 API 写入；示例作品、草稿和收藏只保留于本次页面会话。 */
'use strict';
const MEDIA = '../../../backend/media/';
const poster = 'assets/opera-poster.jpg';
const video = MEDIA + 'user_creations/2026/03/18/3_20260318_114817_55f2b115.mp4';
const icons = {
  play:'<path d="m9 5 11 7-11 7Z"/>', plus:'<path d="M12 5v14M5 12h14"/>',
  compass:'<circle cx="12" cy="12" r="9"/><path d="m16 8-3 5-5 3 3-5Z"/>',
  clock:'<circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/>',
  flame:'<path d="M12 3c1 5-4 5-4 9 0 2 1 3 3 3-1-3 3-4 3-7 4 4 5 6 4 9a7 7 0 0 1-13-2c0-4 3-8 7-12Z"/>',
  grid:'<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  file:'<path d="M14 3H5v18h14V8Zm0 0v5h5M8 12h8M8 16h6"/>',
  bookmark:'<path d="M6 3h12v18l-6-4-6 4Z"/>',
  search:'<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
  heart:'<path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1.1-1.1a5.5 5.5 0 0 0-7.8 7.8L12 21l8.8-8.6a5.5 5.5 0 0 0 0-7.8Z"/>',
  comment:'<path d="M21 11.5a9 9 0 0 1-9 9 10 10 0 0 1-4-1L3 21l1.5-5a9 9 0 1 1 16.5-4.5Z"/>',
  share:'<path d="m14 4 7 6-7 6v-4C7 12 5 15 3 19c0-8 3-12 11-12Z"/>',
  up:'<path d="m6 15 6-6 6 6"/>', down:'<path d="m6 9 6 6 6-6"/>', right:'<path d="m9 6 6 6-6 6"/>',
  close:'<path d="m6 6 12 12M6 18 18 6"/>',
  upload:'<path d="M12 16V3m-5 5 5-5 5 5M4 15v6h16v-6"/>',
  image:'<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8" cy="8" r="1.5"/><path d="m21 16-6-6L3 21"/>',
  music:'<path d="M9 18V5l11-2v13M9 8l11-2"/><ellipse cx="6" cy="18" rx="3" ry="3"/><ellipse cx="17" cy="16" rx="3" ry="3"/>',
  check:'<path d="m5 12 4 4L19 6"/>', shield:'<path d="m12 3 8 3v6c0 5-8 9-8 9s-8-4-8-9V6Z"/><path d="m8 12 3 3 5-6"/>'
};
const icon = name => `<svg viewBox="0 0 24 24" aria-hidden="true">${icons[name] || icons.file}</svg>`;
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function hydrateIcons(root = document) { root.querySelectorAll('[data-icon]').forEach(el => { el.innerHTML = icon(el.dataset.icon); }); }
const labels = {video:'视频',photo:'图片',article:'文章',music:'音乐'};
const statuses = {published:'已发布',draft:'草稿',reviewing:'审核中'};
const examples = [
  {id:1,title:'一起走进陕西非遗，听见传承的声音',description:'从秦腔到汉调桄桄，从宁强羌绣到民间技艺。跟随镜头，看见三秦大地上的鲜活传承。',type:'video',status:'published',cover:poster,media:video,duration:'00:48',date:'2026-10-02 16:30',views:1286,likes:86,comments:12,tags:['陕西非遗','传统戏剧','文化记录'],heritage:'秦腔'},
  {id:2,title:'一剪一纸，把生活剪成窗上的风景',description:'记录陕西剪纸的纹样、色彩与手艺。',type:'photo',status:'published',cover:MEDIA+'heritage_images/shanxijianzhi/main.jpg',date:'2026-10-01 10:18',views:862,likes:42,comments:6,tags:['陕西非遗','传统美术'],heritage:'陕西剪纸'},
  {id:3,title:'一方幕布，千年光影：走近陕西皮影',description:'幕前是故事，幕后是手艺。记录一次皮影戏的观演见闻，以及那些值得被记住的细节。',type:'article',status:'draft',cover:MEDIA+'heritage_images/shaanxipiyingxi/main.jpg',date:'2026-09-30 19:42',views:0,likes:0,comments:0,tags:['皮影戏','手艺记录'],heritage:'陕西皮影戏'},
  {id:4,title:'鼓声响起，在陕北遇见安塞腰鼓',description:'黄土地上的节奏，是一代又一代人共同的记忆。',type:'photo',status:'reviewing',cover:MEDIA+'heritage_images/ansaiyaogu/1.jpg',date:'2026-09-29 15:06',views:0,likes:0,comments:0,tags:['民俗','安塞腰鼓'],heritage:'安塞腰鼓'}
];
let works = examples.map(w => ({...w,tags:[...w.tags]}));
let feedIndex = 0, feedType = 'all', feedSort = 'recommended', query = '', listQuery = '', currentFilter = 'all';
let liked = new Set(), saved = new Set([2]), followed = false, editing = null, editor = null, objectUrls = [];
let toastTimer;
const main = document.getElementById('main');
function toast(message) { const el = document.getElementById('toast'); el.textContent = message; el.hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => {el.hidden = true;}, 4200); }
function visibleFeed() {
  let list = works.filter(w => w.status === 'published' && (feedType === 'all' || w.type === feedType) && w.title.includes(query));
  if (feedSort === 'popular') list.sort((a,b) => b.likes-a.likes);
  else if(feedSort === 'latest') list.sort((a,b) => b.date.localeCompare(a.date));
  return list;
}
function navigate(hash) { if (location.hash === hash) route(); else location.hash = hash; }
function setActive(name) {
  document.querySelectorAll('.side-link').forEach(a => {
    const active = a.dataset.nav === name || (name === 'browse' && a.dataset.browse === feedSort);
    a.classList.toggle('active', active);
    if(active) a.setAttribute('aria-current','page'); else a.removeAttribute('aria-current');
  });
  document.getElementById('draftBadge').textContent = works.filter(w => w.status === 'draft').length;
}
function renderBrowse() {
  setActive('browse');
  const list = visibleFeed();
  feedIndex = Math.max(0, Math.min(feedIndex,list.length-1));
  const work = list[feedIndex];
  main.innerHTML = `<div class="browse-page"><div class="feed-heading"><h1>${{recommended:'为你推荐',latest:'最新发布',popular:'热门作品'}[feedSort]}<small>在作品里，遇见鲜活的非遗</small></h1><label class="feed-search">${icon('search')}<input id="feedSearch" aria-label="搜索作品" placeholder="搜索你感兴趣的作品" value="${esc(query)}"></label></div><div class="feed-filters" aria-label="作品类型">${[['all','全部'],...Object.entries(labels)].map(([key,text]) => `<button data-type="${key}" class="${feedType===key?'active':''}" aria-pressed="${feedType===key}">${text}</button>`).join('')}</div>${work ? `<div class="watch-grid"><div class="screen">${work.type==='video'?`<video id="feedVideo" src="${esc(work.media)}" poster="${esc(work.cover)}" controls playsinline preload="metadata"></video>`:work.type==='article'?`<article class="article-preview"><h2>${esc(work.title)}</h2><p>${esc(work.description)}</p></article>`:work.type==='music'?`<div class="article-preview">${icon('music')}<h2>${esc(work.title)}</h2><audio src="${esc(work.media)}" controls></audio></div>`:`<img src="${esc(work.cover)}" alt="${esc(work.title)}">`}<span class="screen-label">${esc(work.heritage)} · ${labels[work.type]}</span></div><div class="watch-actions"><button data-action="like" aria-label="点赞" aria-pressed="${liked.has(work.id)}" class="${liked.has(work.id)?'on':''}"><span class="round-action">${icon('heart')}</span><span>${work.likes + Number(liked.has(work.id))}</span></button><button data-action="comments" aria-label="查看评论"><span class="round-action">${icon('comment')}</span><span>${work.comments}</span></button><button data-action="save" aria-label="收藏" aria-pressed="${saved.has(work.id)}" class="${saved.has(work.id)?'on':''}"><span class="round-action">${icon('bookmark')}</span><span>${saved.has(work.id)?'已收藏':'收藏'}</span></button><button data-action="share" aria-label="分享作品"><span class="round-action">${icon('share')}</span><span>分享</span></button><div class="stepper"><button data-step="-1" aria-label="上一件作品" ${feedIndex===0?'disabled':''}>${icon('up')}</button><button data-step="1" aria-label="下一件作品" ${feedIndex===list.length-1?'disabled':''}>${icon('down')}</button></div></div></div><div class="work-caption"><div><h2>${esc(work.title)}</h2><p>${esc(work.description)}</p><div class="tags">${work.tags.map(t => '# '+esc(t)).join('　')}</div><div class="author-line"><span class="avatar">陕</span><strong>非遗记录者</strong><small>10月2日 · 陕西</small><button class="follow" data-action="follow">${followed?'已关注':'+ 关注'}</button></div></div><span class="feed-count">${String(feedIndex+1).padStart(2,'0')} / ${String(list.length).padStart(2,'0')}</span></div>` : `<div class="empty">${icon('search')}<p>暂时没有符合条件的示例作品</p><button class="secondary" id="resetFeed">查看全部作品</button></div>`}</div>`;
  main.querySelectorAll('[data-type]').forEach(btn => btn.onclick = () => {feedType=btn.dataset.type;feedIndex=0;renderBrowse();});
  main.querySelector('#feedSearch').onchange = event => {query=event.target.value.trim();feedIndex=0;renderBrowse();};
  main.querySelector('#resetFeed')?.addEventListener('click',() => {feedType='all';query='';renderBrowse();});
  main.querySelectorAll('[data-step]').forEach(btn => btn.onclick=() => {feedIndex+=Number(btn.dataset.step);renderBrowse();});
  main.querySelectorAll('[data-action]').forEach(btn => btn.onclick=() => {
    const action = btn.dataset.action;
    if(action==='comments') document.getElementById('commentsDialog').showModal();
    if(action==='share') toast('分享预览：正式接入后将复制当前作品链接。');
    if(action==='follow') {followed=!followed;btn.textContent=followed?'已关注':'+ 关注';toast('关注状态仅在样稿中生效');}
    if(action==='like'||action==='save') {
      const set = action==='like'?liked:saved;set.has(work.id)?set.delete(work.id):set.add(work.id);
      btn.classList.toggle('on',set.has(work.id));btn.setAttribute('aria-pressed',String(set.has(work.id)));
      btn.lastElementChild.textContent=action==='like'?work.likes+Number(liked.has(work.id)):saved.has(work.id)?'已收藏':'收藏';
    }
  });
}
function row(w) {
  return `<div class="work-row"><div class="work-summary"><div class="thumb"><img src="${esc(w.cover)}" alt="${esc(w.title)}"><span>${w.duration || labels[w.type]}</span></div><div class="work-text"><h3 title="${esc(w.title)}">${esc(w.title)}</h3><p><span class="content-type">${labels[w.type]}</span>${esc(w.heritage)}</p><p>${esc(w.date)}</p></div></div><div class="status ${w.status}">${statuses[w.status]}</div><div class="work-numbers"><div>${w.views.toLocaleString()}<small>浏览</small></div><div>${w.likes}<small>点赞</small></div><div>${w.comments}<small>评论</small></div></div><div class="row-actions"><button data-edit="${w.id}">${w.status==='draft'?'继续编辑':'编辑'}</button><button data-view="${w.id}">预览</button></div></div>`;
}
function renderCenter(isSaved = false) {
  setActive(isSaved?'saved':currentFilter==='draft'?'draft':'center');
  const all = isSaved?works.filter(w=>saved.has(w.id)):works;
  const filtered = all.filter(w => (currentFilter==='all'||w.status===currentFilter)&&w.title.includes(listQuery));
  main.innerHTML = `<section class="studio"><div class="studio-inner"><div class="breadcrumb">创作社区 ${icon('right')} ${isSaved?'我的收藏':'创作者中心'}</div><div class="page-heading"><div><h1>${isSaved?'我的收藏':'创作者中心'}</h1><p>${isSaved?'收藏喜欢的作品，让灵感随时可见。':'管理每一份创作，让你的记录被更多人看见。'}</p></div><a class="primary" href="#publish">${icon('plus')}发布作品</a></div>${isSaved?'':`<div class="stats-bar">${[['作品总数',works.length,'包含草稿与审核中的作品'],['累计浏览',works.reduce((n,w)=>n+w.views,0).toLocaleString(),'作品获得的观看次数'],['获得点赞',works.reduce((n,w)=>n+w.likes,0),'每一份认可，都值得记录'],['已发布作品',works.filter(w=>w.status==='published').length,'正在与大家见面的作品']].map(([label,value,note])=>`<div class="metric"><div class="metric-label">${label}</div><div class="metric-value">${value}</div><small>${note}</small></div>`).join('')}</div>`}<section class="work-panel"><div class="panel-heading"><h2>${isSaved?'收藏的作品':'作品管理'}<small>${all.length} 件作品</small></h2><label class="list-search">${icon('search')}<input id="listSearch" placeholder="搜索作品标题" aria-label="搜索我的作品" value="${esc(listQuery)}"></label></div><div class="status-tabs">${[['all','全部'],['published','已发布'],['draft','草稿'],['reviewing','审核中']].filter(([s])=>!isSaved||s==='all').map(([key,text])=>`<button data-status="${key}" class="${currentFilter===key?'active':''}" aria-pressed="${currentFilter===key}">${text} ${key==='all'?all.length:all.filter(w=>w.status===key).length}</button>`).join('')}</div><div class="table-head"><span>作品信息</span><span>发布状态</span><span>作品数据</span><span>操作</span></div><div id="workRows">${filtered.length?filtered.map(row).join(''):`<div class="empty">${icon('file')}<p>这里还没有符合条件的作品</p><a class="secondary" href="#publish">去创作</a></div>`}</div><div class="table-foot"><span>共 ${filtered.length} 件作品</span><span>所有示例作品已显示</span></div></section><p class="studio-note">交互样稿：统计为示例数据，编辑与保存不会修改现有作品。</p></div></section>`;
  main.querySelectorAll('[data-status]').forEach(btn => btn.onclick=()=>{currentFilter=btn.dataset.status;renderCenter(isSaved);});
  main.querySelector('#listSearch').onchange=e=>{listQuery=e.target.value.trim();renderCenter(isSaved);};
  main.querySelectorAll('[data-edit]').forEach(btn=>btn.onclick=()=>navigate('#publish/'+btn.dataset.edit));
  main.querySelectorAll('[data-view]').forEach(btn=>btn.onclick=()=>{
    const work=works.find(w=>w.id===Number(btn.dataset.view));
    if(work.status!=='published') {navigate('#publish/'+work.id);toast('已打开编辑预览，可检查尚未发布的作品。');return;}
    feedType='all';query='';feedIndex=visibleFeed().findIndex(w=>w.id===work.id);navigate('#browse');
  });
}
function newEditor(id) {
  editing = works.find(w=>w.id===id) || null;
  editor = editing ? {...editing,tags:[...editing.tags]} : {...examples[0],id:null,title:'',description:'',tags:['陕西非遗'],status:'draft'};
  editor.fileName = editing?.type==='article'?'文章封面': '陕西非遗记录.mp4';
}
function renderPublish() {
  setActive('publish');
  const type = editor.type;
  main.innerHTML = `<section class="studio"><div class="studio-inner"><div class="breadcrumb"><a href="#center">创作者中心</a>${icon('right')}${editing?'编辑作品':'发布作品'}</div><div class="page-heading"><div><h1>${editing?'编辑作品':'发布作品'}</h1><p>把你看到的、听到的，和用心创作的非遗故事分享出来。</p></div><a class="secondary" href="#center">返回作品管理</a></div><div class="editor-types" aria-label="创作类型">${Object.entries(labels).map(([key,text])=>`<button data-editor-type="${key}" class="${type===key?'active':''}" aria-pressed="${type===key}">${icon({video:'play',photo:'image',article:'file',music:'music'}[key])}${text}</button>`).join('')}</div><div class="editor-grid"><section class="media-panel"><div class="section-heading"><h2>${type==='article'?'文章封面':'作品预览'}</h2><small>${type==='video'?'保留原始画面比例':type==='photo'?'图片完整展示':'编辑预览'}</small></div><div class="editor-preview ${type==='article'?'article-cover':type==='music'?'audio-preview':''}" id="editorPreview">${type==='video'?`<video src="${esc(editor.media||video)}" poster="${esc(editor.cover)}" controls playsinline preload="metadata"></video>`:type==='music'?`${icon('music')}<span>上传音频，预览你的声音作品</span>`:`<img src="${esc(editor.cover)}" alt="作品封面预览">`}</div><div class="file-detail"><span>${icon(type==='video'?'play':type==='music'?'music':'image')}</span><div><strong id="fileName">${esc(editor.fileName)}</strong><small id="fileMeta">${type==='video'?'示例素材 · 1920 × 1080 · 00:48':type==='music'?'支持 MP3、WAV':'可替换为自己的图片'}</small></div><button class="text-btn" id="replaceFile">替换</button></div><div class="drop-zone" id="dropZone" role="button" tabindex="0" aria-label="选择或拖入文件">${icon('upload')}<strong>拖入文件，或点击选择</strong><span>${type==='video'?'MP4、MOV、AVI':type==='music'?'MP3、WAV':'JPG、PNG、GIF'} · 仅在本地预览</span></div><input id="mediaFile" type="file" accept="${type==='video'?'video/*':type==='music'?'audio/*':'image/*'}" hidden><input id="coverFile" type="file" accept="image/*" hidden><div class="cover-row"><img id="coverImage" src="${esc(editor.cover)}" alt="当前封面"><p>一个清晰的封面，更容易被看见<button class="text-btn" id="changeCover">更换封面</button></p></div></section><section class="details-panel"><div class="section-heading"><h2>作品信息</h2><small>带 * 为必填</small></div><div class="field"><label for="workTitle">作品标题 *<small>一句话介绍你的作品</small></label><div class="input-wrap"><input id="workTitle" type="text" maxlength="50" placeholder="例如：一起走进陕西非遗，听见传承的声音" value="${esc(editor.title)}"><span class="counter" id="titleCount">${editor.title.length}/50</span></div></div><div class="field"><label for="workDescription">${type==='article'?'文章正文 *':'作品说明'}<small>${type==='article'?'写下你的故事与见闻':'介绍内容、拍摄地点或创作灵感'}</small></label><textarea id="workDescription" maxlength="5000" placeholder="说说这个作品背后的故事…">${esc(editor.description)}</textarea></div><div class="field"><label for="workTags">作品标签</label><input id="workTags" type="text" placeholder="用逗号分隔，例如：陕西非遗，传统戏剧" value="${esc(editor.tags.join('，'))}"><div class="tag-chips">${['陕西非遗','传统戏剧','手艺记录','民俗','传统美术'].map(tag=>`<button type="button" data-tag="${tag}" class="${editor.tags.includes(tag)?'selected':''}"># ${tag}</button>`).join('')}</div></div><div class="field"><label for="workHeritage">关联非遗项目<small>选填</small></label><select id="workHeritage">${['不关联项目','秦腔','汉调桄桄','陕西剪纸','陕西皮影戏','安塞腰鼓'].map(name=>`<option ${name===editor.heritage?'selected':''}>${name}</option>`).join('')}</select><p class="field-hint">关联项目，帮助感兴趣的人找到你的作品。</p></div><div class="field"><span class="field-label">谁可以看</span><div class="visibility"><label><input type="radio" name="visibility" value="public" ${editor.private?'':'checked'}>所有人</label><label><input type="radio" name="visibility" value="private" ${editor.private?'checked':''}>仅自己</label></div></div></section></div><div class="editor-footer"><p>${icon('shield')}请使用原创或已获授权的素材，尊重非遗传承与创作者权益。</p><div class="footer-buttons"><button class="secondary" id="saveDraft">保存草稿</button><button class="primary" id="publishWork">${editing?'保存并提交审核':'发布作品'}</button></div></div><p class="studio-note">交互样稿：可试选本地文件、修改信息和保存流程；不会上传文件或向服务器发布作品。</p></div></section>`;
  document.getElementById('workTitle').oninput=e=>{editor.title=e.target.value;document.getElementById('titleCount').textContent=e.target.value.length+'/50';};
  document.getElementById('workDescription').oninput=e=>{editor.description=e.target.value;};
  document.getElementById('workTags').oninput=e=>{editor.tags=e.target.value.split(/[,，]/).map(s=>s.trim()).filter(Boolean);};
  document.getElementById('workHeritage').onchange=e=>{editor.heritage=e.target.value;};
  main.querySelectorAll('[name=visibility]').forEach(input=>input.onchange=()=>{editor.private=input.value==='private';});
  main.querySelectorAll('[data-tag]').forEach(btn=>btn.onclick=()=>{const tag=btn.dataset.tag;editor.tags=editor.tags.includes(tag)?editor.tags.filter(t=>t!==tag):[...editor.tags,tag];document.getElementById('workTags').value=editor.tags.join('，');btn.classList.toggle('selected',editor.tags.includes(tag));});
  main.querySelectorAll('[data-editor-type]').forEach(btn=>btn.onclick=()=>{editor.type=btn.dataset.editorType;editor.media=editor.type==='video'?video:'';editor.fileName=editor.type==='video'?'陕西非遗记录.mp4':editor.type==='music'?'请选择音频文件':'非遗作品封面.jpg';renderPublish();});
  const fileInput=document.getElementById('mediaFile'),drop=document.getElementById('dropZone');
  document.getElementById('replaceFile').onclick=()=>fileInput.click();drop.onclick=()=>fileInput.click();
  drop.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();fileInput.click();}};
  drop.ondragover=e=>{e.preventDefault();drop.style.borderColor='#b43028';};
  drop.ondragleave=()=>{drop.style.borderColor='';};
  drop.ondrop=e=>{e.preventDefault();drop.style.borderColor='';acceptFile(e.dataTransfer.files[0]);};
  fileInput.onchange=()=>acceptFile(fileInput.files[0]);
  document.getElementById('changeCover').onclick=()=>document.getElementById('coverFile').click();
  document.getElementById('coverFile').onchange=e=>{const file=e.target.files[0];if(!file)return;if(!file.type.startsWith('image/'))return toast('请选择图片作为封面');const url=URL.createObjectURL(file);objectUrls.push(url);editor.cover=url;document.getElementById('coverImage').src=url;if(editor.type==='video')document.querySelector('#editorPreview video').poster=url;else if(editor.type!=='music')document.querySelector('#editorPreview img').src=url;};
  document.getElementById('saveDraft').onclick=()=>saveWork('draft');document.getElementById('publishWork').onclick=()=>saveWork('reviewing');
}
function acceptFile(file) {
  if(!file)return;
  const prefix={video:'video/',photo:'image/',article:'image/',music:'audio/'}[editor.type];
  if(!file.type.startsWith(prefix)){toast('文件类型不匹配，请选择'+labels[editor.type]+'对应的素材。');return;}
  const url=URL.createObjectURL(file);objectUrls.push(url);editor.fileName=file.name;
  if(prefix==='image/')editor.cover=url;else editor.media=url;
  renderPublish();document.getElementById('fileMeta').textContent=(file.size/1024/1024).toFixed(1)+' MB · 本地预览，不上传';
  if(editor.type==='music')document.getElementById('editorPreview').innerHTML=`${icon('music')}<audio src="${esc(url)}" controls></audio>`;
}
function saveWork(status) {
  if(status!=='draft'&&editor.title.trim().length<5){toast('请填写至少 5 个字的作品标题');document.getElementById('workTitle').focus();return;}
  if(status!=='draft'&&editor.type==='article'&&!editor.description.trim()){toast('请先填写文章正文');document.getElementById('workDescription').focus();return;}
  if(status!=='draft'&&editor.type==='music'&&!editor.media){toast('请先选择音频文件');return;}
  const now=new Date();const item={...editor,id:editing?.id || Date.now(),title:editor.title.trim()||'未命名草稿',status,date:now.toLocaleDateString('sv-SE')+' '+now.toTimeString().slice(0,5),views:editing?.views||0,likes:editing?.likes||0,comments:editing?.comments||0};
  const index=works.findIndex(w=>w.id===item.id);if(index>=0)works[index]=item;else works.unshift(item);
  currentFilter=status;listQuery='';navigate('#center/'+status);toast(status==='draft'?'样稿草稿已保存到本次会话，刷新后重置。':'已演示提交审核流程，未向服务器发布。');
}
function route() {
  main.querySelectorAll('video,audio').forEach(media=>media.pause());
  const [page,arg] = location.hash.slice(1).split('/');
  if(page==='publish'){newEditor(Number(arg));renderPublish();}
  else if(page==='center'||page==='saved'){currentFilter=page==='saved'?'all':['draft','published','reviewing'].includes(arg)?arg:'all';listQuery='';renderCenter(page==='saved');}
  else renderBrowse();
  main.scrollTop=0;
  document.title=({publish:'发布作品',center:'创作者中心',saved:'我的收藏'}[page]||'创作社区')+' · 陕西非遗';
}
document.querySelectorAll('[data-browse]').forEach(btn=>btn.onclick=()=>{feedSort=btn.dataset.browse;feedIndex=0;navigate('#browse');});
document.querySelector('[data-close-comments]').onclick=()=>document.getElementById('commentsDialog').close();
document.getElementById('commentForm').onsubmit=e=>{e.preventDefault();document.getElementById('commentsDialog').close();document.getElementById('commentText').value='';toast('评论发送流程已演示，未提交到服务器。');};
window.addEventListener('hashchange',route);
window.addEventListener('beforeunload',()=>objectUrls.forEach(url=>URL.revokeObjectURL(url)));
document.querySelectorAll('.sidebar a, .sidebar button').forEach(el => {
  el.setAttribute('aria-label', el.textContent.trim().replace(/\s+/g, ' '));
});
hydrateIcons();route();
if (window.innerWidth <= 600) {
  const nav = document.querySelector('.site-nav');
  const active = nav.querySelector('.selected');
  nav.scrollLeft = active.offsetLeft - nav.clientWidth / 2 + active.offsetWidth / 2;
}
