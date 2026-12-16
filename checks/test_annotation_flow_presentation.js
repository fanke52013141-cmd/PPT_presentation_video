const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/annotations_workspace.js', 'utf8');
const flow = source.slice(source.indexOf('function annotationReviewIssueLabel('), source.indexOf('function renderAnnotationItems('));
const nodes = new Map();
function node(phase) { return {dataset:{annotationPhase:String(phase)},classList:{toggle(name,on){this[name]=on;}},setAttribute(name,value){this[name]=value;},removeAttribute(name){delete this[name];}}; }
const phases=[1,2,3].map(node);
['annotation-result-count','annotation-next-action','annotation-confirm-hint','annotation-btn-ai-plan','annotation-btn-ai-all','annotation-btn-preview','annotation-stage-feedback','annotation-btn-confirm-page'].forEach(id=>nodes.set(id,node(0)));
const context = {ANNOTATIONS_WS:{page:{items:[]},slideIds:['slide_2'],activeJob:null},
  document:{getElementById:id=>nodes.get(id),querySelectorAll:()=>phases},
  annotationPrerequisitesBlocked:() => false, renderAnnotationBatchApplication(){},
  updateAnnotationConfirmButton(unavailable) {
    nodes.get('annotation-btn-confirm-page').disabled = unavailable || !context.ANNOTATIONS_WS.page.items.length;
  }};
vm.createContext(context);vm.runInContext(flow,context);
context.renderAnnotationFlow();
assert.equal(phases[0]['aria-current'],'step');
assert.equal(nodes.get('annotation-btn-confirm-page').disabled,true);
assert.equal(nodes.get('annotation-btn-ai-plan').textContent,'AI 勾画本页');
context.ANNOTATIONS_WS.page.items=[{status:{content:'draft'}},{status:{content:'disabled'}}];
context.renderAnnotationFlow();
assert.equal(phases[1]['aria-current'],'step');
assert.equal(nodes.get('annotation-result-count').textContent,'1 处勾画 · 0/1 已确认');
assert.equal(nodes.get('annotation-btn-preview').classList['annotation-recommended-action'],true);
context.ANNOTATIONS_WS.activeJob={operation:'align'};
context.renderAnnotationFlow();
assert.equal(nodes.get('annotation-btn-ai-plan').disabled,true);
assert.equal(nodes.get('annotation-btn-confirm-page').disabled,true);
assert.equal(nodes.get('annotation-stage-feedback').hidden,false);
assert.match(nodes.get('annotation-stage-feedback').textContent,/匹配语音/);
context.ANNOTATIONS_WS.activeJob=null;
context.ANNOTATIONS_WS.page.items[0].status.content='confirmed';
context.renderAnnotationFlow();
assert.equal(phases[2]['aria-current'],'step');
assert.equal(nodes.get('annotation-result-count').textContent,'1 处勾画 · 1/1 已确认');
assert.equal(nodes.get('annotation-btn-ai-plan').disabled,false);
assert.equal(nodes.get('annotation-stage-feedback').hidden,true);
console.log('annotation flow presentation checks passed');

context.ANNOTATIONS_WS.page = {slide_id:'slide_2', items:[]};
context.ANNOTATIONS_WS.summary = {readiness:{blocking:[{slide_id:'slide_2',reason:'missing_inputs'}]}};
context.renderAnnotationFlow();
assert.equal(nodes.get('annotation-result-count').textContent, '本页待处理');
assert.match(nodes.get('annotation-next-action').textContent, /补齐本页图片和讲稿/);
context.ANNOTATIONS_WS.summary = {readiness:{blocking:[],auto_scope:[{slide_id:'slide_2',state:'empty'}]}};
context.renderAnnotationFlow();
assert.equal(nodes.get('annotation-result-count').textContent,'本页无需勾画');

// Rejected AI suggestions are not the same as pending marks. Explain them
// even with no ink, and do not carry these warnings into the next revision.
const ws = context.ANNOTATIONS_WS;
ws.page.revision = 2;
ws.summary.settings = {enabled:true};
ws.summary.slides = [{slide_id:'slide_2', revision:2, plan_review_issues:['discontinuous_target','unsupported_provider_text']}];
context.renderAnnotationFlow();
assert.equal(nodes.get('annotation-result-count').textContent, 'AI 建议待核对');
const hint = nodes.get('annotation-confirm-hint');
assert.match(hint.textContent, /目标文字不连续.*按需补画/);
assert.doesNotMatch(hint.textContent, /unsupported_provider_text|草稿/);
ws.page.items = [{status:{content:'confirmed'}}, {status:{content:'draft'}}];
ws.summary.readiness.skipped_by_slide = {slide_2:1};
context.renderAnnotationFlow();
assert.match(hint.textContent, /有 AI 建议未采用.*跳过 1 条 AI 草稿/);
ws.page.aiSnapshot = {review_issues:['quote_mismatch']};
ws.page.aiSnapshotRevision = 3;
ws.page.revision = 3;
context.renderAnnotationFlow();
assert.match(hint.textContent, /讲稿引文不匹配/);
assert.doesNotMatch(hint.textContent, /目标文字不连续|跳过/);
ws.page.aiSnapshot.review_issues = ['ambiguous_anchor', 'ambiguous_target'];
context.renderAnnotationFlow();
assert.match(hint.textContent, /无法定位起笔时间.*无法确定位置/);
ws.page.revision++;
context.renderAnnotationFlow();
assert.doesNotMatch(hint.textContent, /未采用|跳过/);

(async () => {
  const output = fs.readFileSync('static/output_render.js', 'utf8');
  const note = node(0);
  nodes.set('step8-annotation-note', note);
  context.API = {get: async () => ws.summary};
  context.isCurrentWorkspaceProject = id => id === 'current';
  vm.runInContext(output.slice(output.indexOf('async function refreshStep8AnnotationNote('),
    output.indexOf('async function loadStep8Data(')), context);
  const refresh = () => context.refreshStep8AnnotationNote('current', 1);
  ws.summary.readiness = {can_render:true};
  await refresh();
  assert.equal(note.hidden, false);
  assert.match(note.textContent, /1 页的 AI 建议未通过检查/);
  assert.doesNotMatch(note.textContent, /草稿/);
  ws.summary.readiness.skipped_ai_drafts = 3;
  await refresh();
  assert.match(note.textContent, /跳过 3 条 AI 草稿.*1 页的 AI 建议/);
  ws.summary.settings.enabled = false;
  await refresh();
  assert.equal(note.hidden, true);
  ws.summary.settings.enabled = true;
  ws.summary.readiness.can_render = false;
  ws.summary.readiness.blocking = [{slide_id:'slide_2',reason:'unconfirmed'}];
  const first = await refresh();
  assert.equal(note.hidden, true);
  assert.equal(first.page, 1, 'show the user page order, not a raw slide id');
  assert.match(first.message, /第 1 页批注尚未确认/);
  ws.summary.slides.push({slide_id:'slide_1'});
  ws.summary.readiness.blocking.push({slide_id:'slide_1', reason:'stale_target'});
  assert.match((await refresh()).message, /第 1、2 页勾画未就绪/);
  ws.summary.settings.enabled = false;
  ws.summary.readiness.blocking = [{slide_id:'slide_1', reason:'auto_pending'}];
  assert.equal((await refresh()).retry, true, 'a pending automatic pass still matters before apply');
  ws.summary.readiness = {can_render:true, blocking:[]};
  assert.equal(await refresh(), undefined, 'a deliberately disabled step never gates MP4');
  ws.summary.settings.enabled = true;
  await context.refreshStep8AnnotationNote('previous', 1);
  assert.equal(note.hidden, true);
  console.log('annotation omission hints and project scope checks passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
