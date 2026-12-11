const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../../js/components/unified-select.js'),'utf8');
function control(){
    const events=[];
    const context=vm.createContext({window:{addEventListener(){}},document:{addEventListener(){}},HTMLElement:{prototype:{}},Event:class{constructor(type){this.type=type;}},innerWidth:390,innerHeight:844});
    vm.runInContext(source.replace('window.UnifiedSelect = {','window.Control = SelectControl; window.UnifiedSelect = {'),context);
    const item=Object.create(context.window.Control.prototype);
    Object.assign(item,{select:{options:[{textContent:'视频'},{textContent:'停用',disabled:true},{textContent:'文章'}],selectedIndex:0,dispatchEvent:event=>events.push(event.type)},trigger:{setAttribute(){},removeAttribute(){},focus(){}},menu:{children:[],style:{},getBoundingClientRect:()=>({height:180})},opened:true,highlighted:0});
    item.sync=()=>{};
    return {item,events};
}
function key(value){return {key:value,preventDefault(){this.prevented=true;},stopPropagation(){this.stopped=true;}};}
test('keyboard skips disabled options and supports Home and End',()=>{
    const {item}=control(); item.highlight=index=>item.highlighted=index;
    item.keydown(key('ArrowDown')); assert.equal(item.highlighted,2);
    item.keydown(key('Home')); assert.equal(item.highlighted,0);
    item.keydown(key('End')); assert.equal(item.highlighted,2);
});
test('Escape dismisses the menu without dismissing its owning editor',()=>{
    const {item}=control(); let closes=0;item.close=()=>closes++;
    const event=key('Escape');item.keydown(event);
    assert.equal(closes,1);assert.equal(event.stopped,true);assert.equal(event.prevented,true);
});
test('choosing a new value emits one input/change pair; choosing it again emits none',()=>{
    const {item,events}=control();item.close=()=>{};
    item.choose(2); assert.equal(item.select.selectedIndex,2);assert.deepEqual(events,['input','change']);
    item.choose(2);assert.equal(events.length,2);
    item.choose(1);assert.equal(item.select.selectedIndex,2);
});
test('popup flips upward near the bottom and stays inside the narrow viewport',()=>{
    const {item}=control();item.trigger.getBoundingClientRect=()=>({left:300,top:760,bottom:802,width:100});
    item.position();
    assert.equal(item.menu.style.width,'160px');assert.equal(item.menu.style.left,'218px');assert.equal(item.menu.style.top,'574px');
});
