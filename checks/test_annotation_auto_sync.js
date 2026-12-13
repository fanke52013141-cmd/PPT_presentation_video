// Exercise the same page synchronization hook as an automatic run.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const nodes = new Map();
const node = (id) => {
  if (!nodes.has(id)) nodes.set(id,{dataset:{},querySelectorAll:()=>[],classList:{toggle(){}},style:{}});
  return nodes.get(id);
};
let generation = 1, renderCount = 0;
const box = vm.createContext({
  console, window:{}, state:{}, API:{}, document:{getElementById:node,querySelectorAll:()=>[]},
  setTimeout, clearTimeout, renderAnnotationOverlay(){}, escHtml:String
});
vm.runInContext(fs.readFileSync('static/annotations_core.js','utf8'),box);
vm.runInContext(fs.readFileSync('static/annotations_workspace.js','utf8'),box);
box.renderAnnotationItems = () => renderCount++;
box.updateAnnotationConfirmButton = () => {};
const ws = box.window.ANNOTATIONS_WS;
ws.projectId='p';
ws.page = {slide_id:'s1',revision:0,items:[]};
box.API.getOptional = async () => ({settings:{revision:0},slides:[{slide_id:'s1',revision:generation}]});
const result = () => ({slide_id:'s1',revision:generation,items:[{annotation_id:'a',status:{content:'draft'}}]});
(async()=>{
  box.API.get = async () => result();
  await box.window.refreshAutomaticAnnotationPage({project_id:'p'});
  assert.equal(ws.page.revision,1);
  assert.equal(renderCount,1);
  assert.match(node('annotation-result-count').textContent,/1 处勾画/);
  generation++;
  box.API.get = async () => { ws.pendingOps.push({op:'update'}); return result(); };
  await box.window.refreshAutomaticAnnotationPage({project_id:'p'});
  assert.equal(renderCount,1);
  assert.equal(ws.page.revision,1);
  assert.match(node('annotation-next-action').textContent,/本地编辑/);
  ws.pendingOps=[];
  box.API.get=async()=>{ws.page={slide_id:'s2',revision:0,items:[]};return result();};
  await box.window.refreshAutomaticAnnotationPage({project_id:'p'});
  assert.equal(renderCount,1);
  assert.equal(ws.page.slide_id,'s2');
  console.log('one-click annotation page refresh: success, concurrent edits and page switch passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
