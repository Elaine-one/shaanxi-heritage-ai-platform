const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../../js/pages/user/creation-center.js'), 'utf8');

function surface() {
    const elements = new Map();
    const element = id => {
        if (!elements.has(id)) elements.set(id, { textContent:'', innerHTML:'', value:'', hidden:false, disabled:false, files:[], setAttribute() {}, close() {}, classList:{toggle(){}} });
        return elements.get(id);
    };
    const context = vm.createContext({ URL, URLSearchParams, FormData, console, setTimeout,
        window:{ location:{origin:'http://localhost:8000'} },
        document:{addEventListener(){},getElementById:element,querySelectorAll:()=>[]}
    });
    vm.runInContext(source + '\nthis.Manager = CreationCenter;', context);
    const manager = Object.create(context.Manager.prototype);
    Object.assign(manager, {currentUser:{id:1},currentTab:'my-creations',collections:{},errors:{},requests:{},filters:{},pageSize:8});
    return {manager, context, element};
}
const response = data => ({ok:true,status:200,json:async()=>data});
const deferred = () => { let resolve; const promise = new Promise(r=>resolve=r); return {promise,resolve}; };

test('loads all API pages so search, totals and export are not limited to the first page', async()=>{
    const {manager,context} = surface(); const urls=[];
    context.fetch = async url => { urls.push(url); return response(urls.length===1 ? {results:[{id:1}],next:'http://localhost:8000/api/creations/my_creations/?page=2'} : {results:[{id:2}],next:null}); };
    const works = await manager.fetchAll('/api/creations/my_creations/');
    assert.deepEqual(Array.from(works,w=>w.id),[1,2]);
    assert.equal(urls[1],'/api/creations/my_creations/?page=2');
});
test('refuses pagination to another origin and repeated pagination URLs', async()=>{
    const {manager,context} = surface();
    context.fetch = async()=>response({results:[],next:'https://external.invalid/api/data'});
    await assert.rejects(manager.fetchAll('/api/creations/'),/分页/);
    context.fetch = async()=>response({results:[],next:'/api/creations/'});
    await assert.rejects(manager.fetchAll('/api/creations/'),/分页/);
});
test('newer refresh wins when an older response arrives late', async()=>{
    const {manager} = surface(); const old=deferred(), fresh=deferred(); let calls=0;
    manager.fetchAll = ()=>++calls===1 ? old.promise : fresh.promise;
    manager.showState=manager.renderList=manager.updateMetrics=()=>{};
    const first=manager.loadCollection('my-creations'),second=manager.loadCollection('my-creations',true);
    fresh.resolve([{id:2}]); await second;
    old.resolve([{id:1}]); await first;
    assert.equal(manager.collections['my-creations'][0].id,2);
});
test('refresh preserves status and keyword filters; numeric counts sort numerically', ()=>{
    const {manager}=surface();
    manager.collections['my-creations']=[{id:1,title:'剪纸',status:'draft',type:'photo',view_count:'9'},{id:2,title:'剪纸故事',status:'draft',type:'photo',view_count:'100'},{id:3,title:'剪纸',status:'published',type:'photo',view_count:200}];
    Object.assign(manager.getFilters(),{status:'draft',search:'剪纸',sort:'views'});
    assert.deepEqual(Array.from(manager.filteredRecords(),r=>r.work.id),[2,1]);
    assert.equal(manager.getFilters().status,'draft');
});
test('history supports nested records and the previous flattened response', ()=>{
    const {manager}=surface();
    assert.equal(manager.normalizeRecord({id:8,creation:{id:3},viewed_at:'2026-12-01'},'view-history').work.id,3);
    assert.equal(manager.normalizeRecord({id:3,viewed_at:'2026-12-01'},'view-history').work.id,3);
    assert.equal(manager.normalizeRecord({id:8,creation:null},'favorites'),null);
});
test('a failed load produces retry state instead of a misleading empty list', async()=>{
    const {manager}=surface(); let state;
    manager.fetchAll=async()=>{throw new Error('offline');}; manager.showState=(...args)=>state=args;
    await manager.loadCollection('my-creations');
    assert.equal(manager.errors['my-creations'],'offline');
    assert.equal(state[2],'retry');
    assert.equal(manager.collections['my-creations'],undefined);
});
test('work and comment text cannot inject markup; unsafe media schemes are rejected', ()=>{
    const {manager}=surface();
    const html=manager.renderRow({work:{id:1,title:'<img onerror="attack()">',description:'<script>attack()</script>',type:'article',status:'draft'},time:null});
    assert.ok(!html.includes('<script>')); assert.ok(html.includes('&lt;img'));
    assert.equal(manager.mediaUrl('javascript:attack()'),''); assert.equal(manager.mediaUrl('//external.invalid/file'),'');
});
test('analytics time range selects works by created date and excludes future records', ()=>{
    const {manager}=surface();
    manager.collections['my-creations']=[{id:1,created_at:'2026-12-02T00:00:00Z'},{id:2,created_at:'2026-10-01T00:00:00Z'},{id:3,created_at:'2027-01-01T00:00:00Z'}];
    assert.deepEqual(Array.from(manager.analyticsWorks('7',new Date('2026-12-03T12:00:00Z')),w=>w.id),[1]);
    assert.equal(manager.sum([{view_count:'2'},{view_count:'5'},{view_count:null}],'view_count'),7);
});
test('mutating requests use CSRF and surface a rejected server response', async()=>{
    const {manager,context}=surface(); const calls=[];
    context.fetch=async(url,config)=>{calls.push([url,config]);return calls.length===1?response({csrfToken:'test-token'}):{ok:false,json:async()=>({detail:'没有权限'})};};
    await assert.rejects(manager.request('/api/creations/1/',{method:'DELETE'}),/没有权限/);
    assert.equal(calls[1][1].headers['X-CSRFToken'],'test-token');
});
test('editing reviewing works preserves moderation status and failed saves keep the editor open', async()=>{
    const {manager,element}=surface(); let sent,closed=false;
    manager.editingId=4; manager.editingWork={id:4,status:'reviewing'};
    for(const [id,value] of [['editTitle','作品标题'],['editDescription','作品内容'],['editType','article'],['editVisibility','false'],['editTags','剪纸，传统技艺']]) element(id).value=value;
    element('workEditor').close=()=>{closed=true;};
    manager.request=async(url,options)=>{sent=options;throw new Error('保存失败');};
    await manager.saveWork({value:'published'});
    assert.equal(sent.method,'PATCH'); assert.equal(sent.body.has('status'),false);
    assert.equal(sent.body.get('is_public'),'false');
    assert.equal(closed,false); assert.equal(element('editorError').textContent,'保存失败');
});

test('editing preserves unavailable projects and submits only an explicit change or removal', async () => {
    const { manager, context, element } = surface();
    const select = element('editHeritage');
    context.Option = class { constructor(label, value) { this.label = label; this.value = String(value); } };
    select.replaceChildren = (...options) => { select.options = options; select.value = options[0].value; };
    select.add = option => select.options.push(option);
    context.window.API = { heritage: { getProjectChoices: async () => [{ id: 12, name: '民歌', region: '甲县' }] } };
    manager.editingWork = { id: 4, status: 'published', heritage_id: 99 };
    manager.editingId = manager.editingWork.id;
    element('editTitle').value = '标题';
    element('editDescription').value = '内容';
    element('editType').value = 'article';
    const sent = [];
    manager.request = async (url, options) => {
        sent.push(options.body.get('heritage_id'));
        throw new Error('offline');
    };
    await manager.loadProjectChoices(manager.editingWork);
    assert.equal(select.options[1].label, '民歌 · 甲县');
    assert.equal(select.options[2].value, '99');
    assert.match(select.options[2].label, /保留/);
    select.value = String(select.value);
    await manager.saveWork();
    select.value = '12';
    await manager.saveWork();
    select.value = '';
    await manager.saveWork();
    context.window.API.heritage.getProjectChoices = async () => { throw new Error('offline'); };
    await manager.loadProjectChoices(manager.editingWork);
    assert.equal(select.disabled, true);
    await manager.saveWork();
    assert.deepEqual(sent, [null, '12', '', null]);
});
