// Real workspace + deterministic job transport; no provider, user files or clocks.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const script = fs.readFileSync('static/annotations_workspace.js', 'utf8');

function fixture(count = 3) {
  const timers = new Map(), nodes = new Map(), posts = [], jobs = new Map(), pages = new Map();
  let seq = 0;
  const ids = Array.from({length: count}, (_, i) => 's' + (i + 1));
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {dataset: {}, style: {}, classList: {toggle() {}},
      setAttribute() {}, removeAttribute() {}, querySelectorAll: () => [], textContent: ''});
    return nodes.get(id);
  };
  const box = vm.createContext({
    console, window: {}, state: {}, showToast() {}, escHtml: String, renderAnnotationOverlay() {},
    document: {getElementById: node, querySelectorAll: () => []},
    setTimeout(fn) { timers.set(++seq, fn); return seq; },
    clearTimeout(id) { timers.delete(id); },
    setUiTaskState(el, status, label) { el.dataset.taskState = status; el.textContent = label; },
    API: {
      async post(url, body) {
        if (url.endsWith('/cancel')) return {cancelled: true};
        assert.equal(url, '/api/projects/p/annotations/jobs');
        const req = [body.operation, [...body.slide_ids]];
        posts.push(req);
        const job_id = 'j' + posts.length;
        jobs.set(job_id, req);
        return {job_id};
      },
      async getOptional() {
        return {slides: Array.from(pages.values(), p => ({slide_id: p.slide_id,
          revision: p.revision, counts: {total: p.items.length},
          plan_review_issues: p.ai_suggestion_snapshot?.review_issues}))};
      },
      async get(url) {
        const key = url.split('/').pop();
        if (key === 'text-layout') return {candidates: []};
        if (pages.has(key)) return structuredClone(pages.get(key));
        const [op, scope] = jobs.get(key);
        if (f.result) return f.result(op, scope);
        const slides = scope.map(id => {
          const forced = f.inject?.(op, id);
          if (forced !== undefined) return forced && {slide_id: id, ...forced};
          const page = pages.get(id);
          if (op === 'plan') {
            page.items.push({annotation_id: 'ai-' + id, anchor: {quote: id}});
            page.revision++;
          }
          if (op === 'align') page.audio_locator = {[id]: {start: .3, end: .7}};
          return {slide_id: id, status: {detect_text: 'cached', plan: 'planned', align: 'aligned'}[op], added: 1};
        }).filter(Boolean);
        return {status: 'succeeded', result: {slides}};
      },
    },
  });
  const run = code => vm.runInContext(code, box);
  run(fs.readFileSync('static/annotations_core.js', 'utf8'));
  run(script);
  run('selectAnnotationPage = async () => { throw Error("background jobs must not force a page switch"); };');
  const ws = run('ANNOTATIONS_WS');
  ws.projectId = 'p';
  ws.slideIds = ids.slice();
  for (const slide_id of ids) pages.set(slide_id, {slide_id, revision: 1,
    image: {hash: 'image'}, narration: {hash: 'narration', beats: [{}]}, audio_hash: 'voice', audio_locator: {},
    items: [{annotation_id: 'manual-' + slide_id, protection: {locked: true}}]});
  const f = {
    ws, box, run, node, posts, ids, pages,
    status: node('annotation-job-status'), retry: node('annotation-btn-retry-job'),
    go(index) {
      ws.activeIndex = index;
      ws.pageGeneration++;
      ws.page = {...structuredClone(pages.get(ids[index])), imageHash: 'image'};
      ws.selectedAnnotationId = 'manual-' + ids[index];
    },
    start: () => run('autoAnnotateCurrentPage(true)'),
    async tick() {
      assert.ok(timers.size, 'missing next batch stage');
      const [key, fn] = timers.entries().next().value;
      timers.delete(key);
      await fn();
    },
    async finish() {
      for (let i = 0; timers.size && i < 30; ++i) await f.tick();
      assert.equal(timers.size, 0);
      assert.equal(ws.activeJob, null);
    },
  };
  f.go(0);
  return f;
}

async function applyEligibleOnly() {
  const f = fixture(5);
  const summary = {settings:{enabled:true,revision:0},slides:f.ids.map(slide_id => ({
    slide_id, revision:1, counts:{draft:1,needs_review:0}
  }))};
  summary.slides[1].counts.needs_review = 1;
  summary.slides[2].plan_review_issues = ['ambiguous_target'];
  f.box.showCustomConfirm = async () => true;
  f.run('flushAnnotationsSave = reloadAnnotationsSummary = selectAnnotationPage = async () => {}');
  const writes = [];
  f.box.API.get = async url => url.endsWith('/annotations') ? summary : {
    revision:url.endsWith('s4') ? 2 : 1,
    items:[{protection:{source:'ai',modified_fields:url.endsWith('s5') ? ['style'] : []},
      status:{content:'draft',spatial:'valid'}}]
  };
  f.box.API.post = async (url,body) => writes.push([url,body.expected_revision,body.accepted_review.length]);
  await f.run('applyReadyAnnotationPages()');
  assert.deepEqual(writes,[['/api/projects/p/annotations/slides/s1/confirm',1,0]]);
  assert.equal(f.node('step-panel-10').inert,false);
}

async function batchSyncsDriftedSettingsAndReportsMidConfirmConflict() {
  const f = fixture(2);
  f.ws.settingsRevision = 0;
  const summary = {settings:{enabled:true,revision:2},slides:[
    {slide_id:'s1',revision:1,counts:{draft:1,needs_review:0,batch_eligible_draft:1,manual_draft:0}},
    {slide_id:'s2',revision:1,counts:{draft:1,needs_review:0,batch_eligible_draft:0,manual_draft:1}},
  ]};
  // T04: manual draft page is excluded from batch candidates and stays in review queue.
  f.ws.summary = {...summary, readiness:{blocking:[
    {slide_id:'s1',annotation_id:'a1',reason:'unconfirmed'},
    {slide_id:'s2',annotation_id:'m1',reason:'unconfirmed'},
  ]}};
  const reviewRows = JSON.parse(f.run('JSON.stringify(annotationProjectReviewEntries().map(r => r.slideId))'));
  assert.deepEqual(reviewRows, ['s2'], 'manual draft must stay visible in review queue');
  // T02a: drifted local settingsRevision (0 vs server 2) syncs before confirm instead of silently returning.
  f.box.showCustomConfirm = async () => true;
  f.run('flushAnnotationsSave = reloadAnnotationsSummary = selectAnnotationPage = async () => {}');
  const writes = [];
  f.box.API.get = async url => url.endsWith('/annotations') ? summary : {
    revision:1,
    items:[{protection:{source:'ai',modified_fields:[]},status:{content:'draft',spatial:'valid'}}],
  };
  f.box.API.post = async (url,body) => { writes.push([url,body.expected_revision]); return {timeline_built:true}; };
  await f.run('applyReadyAnnotationPages()');
  assert.equal(f.ws.settingsRevision, 2);
  assert.deepEqual(writes, [['/api/projects/p/annotations/slides/s1/confirm', 1]]);

  // T02b: settings changing *while* confirm modal is open notifies user and reloads summary.
  let reloaded = 0;
  f.run('reloadAnnotationsSummary = async () => { reloadedCount = (reloadedCount || 0) + 1; return null; }');
  f.box.reloadedCount = 0;
  f.box.showCustomConfirm = async () => { f.ws.settingsRevision = 99; return true; };
  await f.run('applyReadyAnnotationPages()');
  assert.match(f.node('annotation-confirm-hint').textContent, /批注设置已更新/);
  assert.equal(f.box.reloadedCount, 1);
}

async function unknownConfirmWithHealthySummaryKeepsNeedsRefresh() {
  const f = fixture(2);
  const summary = {settings:{enabled:true,revision:1},slides:[
    {slide_id:'s1',revision:1,counts:{draft:1,needs_review:0,batch_eligible_draft:1,manual_draft:0}},
    {slide_id:'s2',revision:1,counts:{draft:1,needs_review:0,batch_eligible_draft:1,manual_draft:0}},
  ]};
  f.ws.settingsRevision = 1;
  f.box.showCustomConfirm = async () => true;
  f.run('flushAnnotationsSave = selectAnnotationPage = async () => {}');
  f.run('reloadAnnotationsSummary = async () => ({settings:{enabled:true,revision:1},slides:[]})');
  f.box.API.get = async url => url.endsWith('/annotations') ? summary : {
    revision:1,
    items:[{protection:{source:'ai',modified_fields:[]},status:{content:'draft',spatial:'valid'}}],
  };
  f.box.API.post = async () => { const err = new Error('timeout'); err.status = 504; throw err; };
  await f.run('applyReadyAnnotationPages()');
  const state = JSON.parse(f.run('JSON.stringify({needsRefresh: ANNOTATION_APPLY_RESULTS.get("p").needsRefresh, refreshBlocked: ANNOTATION_APPLY_RESULTS.get("p").refreshBlocked, text: annotationBatchResultText(ANNOTATION_APPLY_RESULTS.get("p"))})'));
  assert.equal(state.needsRefresh, true, 'unknown write must keep needsRefresh=true even when GET summary succeeds');
  assert.equal(state.refreshBlocked, false);
  assert.match(state.text, /请刷新核实结果/);
}

async function navigate() {
  const f = fixture();
  await f.start();
  f.go(1);
  await f.tick();
  assert.deepEqual(f.posts[1], ['plan', f.ids], 'changing slides during OCR must not stop planning');
  f.go(2);
  await f.tick();
  assert.deepEqual(f.posts[2], ['align', f.ids], 'planning must continue on the original scope');
  assert.equal(f.ws.page.slide_id, 's3');
  assert.deepEqual(f.ws.page.items.map(i => i.annotation_id), ['manual-s3', 'ai-s3']);
  assert.equal(f.ws.selectedAnnotationId, 'manual-s3');
  assert.equal(f.ws.summary.slides[0].counts.total, 2);
  f.go(1);
  await f.finish();
  assert.equal(f.ws.page.slide_id, 's2');
  assert.equal(f.ws.page.audio_locator.s2.start, .3);
  assert.equal(f.status.dataset.taskState, 'done');
  assert.match(f.status.textContent, /3\/3/);
}

async function partialFailure() {
  const f = fixture();
  f.inject = (op, id) => op === 'plan' && id === 's2' ? {status: 'failed', error: '模型繁忙'} : undefined;
  await f.start();
  await f.finish();
  assert.deepEqual(f.posts[2], ['align', ['s1', 's3']]);
  assert.equal(f.status.dataset.taskState, 'error', 'alignment must not mask the plan failure');
  assert.match(f.status.textContent, /2\/3.*第 2 页.*模型繁忙/);
  assert.equal(f.retry.hidden, false);
  f.go(1);
  f.inject = null;
  await f.retry.onclick();
  await f.finish();
  assert.deepEqual(f.posts.slice(3), [['plan', ['s2']], ['align', ['s2']]]);
  assert.equal(f.retry.hidden, true);
  assert.equal(f.status.dataset.taskState, 'done');
  assert.match(f.status.textContent, /3\/3/);
  for (const page of f.pages.values()) assert.equal(page.items.length, 2);
}

async function manualApplyResolvesOnlyTheConfirmedFailure() {
  const f = fixture(2);
  f.inject = op => op === 'align' ? {status: 'failed', error: 'alignment_worker_unavailable'} : undefined;
  await f.start();
  await f.finish();
  assert.match(f.status.textContent, /第 1 页.*手动起笔/);
  assert.doesNotMatch(f.status.textContent, /alignment_worker_unavailable/);
  const {ws} = f;
  const apply = {projectId: 'p', slideId: 's1', batch: ws.batch};
  const result = {timeline_built: true, confirmed: 1, revision: ws.page.revision};
  ws.summary.settings = {enabled: true};
  ws.summary.readiness = {blocking: [{slide_id: 's1', reason: 'unconfirmed'}]};
  const resolve = f.box.resolveAppliedAnnotationBatchPage;
  resolve(apply, result);
  assert.match(f.status.textContent, /0\/2/, 'do not override remaining server blocks');
  ws.summary.readiness.blocking = [{slide_id: 's2', reason: 'unconfirmed'}];
  resolve(apply, {...result, timeline_built: false});
  resolve(apply, {...result, revision: result.revision - 1});
  resolve({...apply, batch: {...ws.batch}}, result);
  assert.match(f.status.textContent, /0\/2/, 'only the current batch and a new timeline may clear failures');
  resolve(apply, result);
  assert.match(f.status.textContent, /1\/2.*人工应用 1 页.*第 2 页/);
  assert.equal(f.retry.hidden, false);
  f.inject = null;
  await f.retry.onclick();
  await f.finish();
  assert.deepEqual(f.posts.slice(3), [['align', ['s2']]], 'manual correction must not be retried');
  assert.equal(f.retry.hidden, true);
  assert.equal(f.status.dataset.taskState, 'done');
  assert.match(f.status.textContent, /2\/2.*人工应用 1 页/);
}

async function pendingReviewIsNotSuccessOrAutomaticallyReplanned() {
  const f = fixture();
  f.inject = (op, id) => ({
    'plan:s1': {status: 'planned', added: 1, review_issues: ['unknown_beat']},
    'plan:s2': {status: 'failed', error: '模型繁忙'},
  })[op + ':' + id];
  await f.start();
  await f.finish();
  assert.deepEqual(f.posts[2], ['align', ['s1', 's3']]);
  assert.match(f.status.textContent, /1\/3.*第 2 页.*第 1 页.*待核对/);
  f.inject = null;
  await f.retry.onclick();
  await f.finish();
  assert.deepEqual(f.posts.slice(3), [['plan', ['s2']], ['align', ['s2']]]);
  assert.equal(f.retry.hidden, true, 'review requires a human, not an automatic retry');
  assert.match(f.status.textContent, /2\/3.*第 1 页.*待核对/);
  const notice = f.run("annotationJobSlideFailure({outcome:'blocked',page_outcomes:[{status:'not_run',reason:'not_run'}]})");
  assert.match(notice, /尚未执行/);
}

async function onlyFailedPagesRetryAfterNoopReviewAndBlocked() {
  const f = fixture();
  await f.start();
  await f.tick(); // OCR complete, now simulating a zero-add replay of a review draft.
  f.pages.get('s1').items.push({annotation_id: 'old-ai', review_issues: [{code: 'stale_plan'}]});
  f.result = () => ({status: 'succeeded', review_slide_ids: ['s1'], blocked_slide_ids: ['s2'],
    retry_slide_ids: ['s3'], result: {slides: [
      {slide_id: 's1', status: 'planned', added: 0, needs_review: true},
      {slide_id: 's2', status: 'skipped', reason: 'missing_inputs', missing: ['narration_beats']},
      {slide_id: 's3', status: 'failed', error: '模型繁忙'},
    ]}});
  await f.finish();
  assert.equal(f.ws.page.items.at(-1).review_issues[0].code, 'stale_plan');
  assert.equal(f.retry.hidden, false);
  f.result = null;
  await f.retry.onclick();
  await f.finish();
  assert.deepEqual(f.posts.slice(2), [['plan', ['s3']], ['align', ['s3']]]);
  assert.match(f.status.textContent, /1\/3.*第 2 页.*补充素材.*第 1 页.*待核对/);
  assert.equal(f.retry.hidden, true, 'missing inputs and review cannot be solved by retry');
}

async function rejectedPlanReviewAppearsAndClearsAtSameRevision() {
  const f = fixture(2);
  for (const page of f.pages.values()) {
    page.items = [];
    page.revision = 0;
    page.ai_suggestion_snapshot = {review_issues: ['ambiguous_target']};
  }
  f.go(0);
  await f.box.window.refreshAutomaticAnnotationPage({project_id:'p'});
  assert.equal(f.ws.page.revision, 0);
  assert.equal(f.ws.page.items.length, 0);
  assert.match(f.node('annotation-confirm-hint').textContent, /有 AI 建议未采用/);
  for (const page of f.pages.values()) delete page.ai_suggestion_snapshot;
  await f.box.window.refreshAutomaticAnnotationPage({project_id:'p'});
  assert.equal(f.ws.page.aiSnapshot, null);
  assert.doesNotMatch(f.node('annotation-confirm-hint').textContent, /有 AI 建议未采用/);
}

function crossPageReviewQueueMergesPageCauses() {
  const f = fixture(4);
  f.ws.summary = {
    slides: [
      {slide_id: 's1', counts: {needs_review: 2}, plan_review_issues: ['ambiguous_target']},
      {slide_id: 's2', counts: {needs_review: 1}},
      {slide_id: 's3', counts: {needs_review: 0}},
      {slide_id: 's4', counts: {draft: 1, needs_review: 0}},
    ],
    readiness: {blocking: [
      {slide_id: 's2', annotation_id: 'manual-s2', reason: 'unconfirmed'},
      {slide_id: 's2', reason: 'unconfirmed'},
      {slide_id: 's3', reason: 'missing_inputs'},
      {slide_id: 's4', reason: 'unconfirmed'},
    ]},
  };
  const rows = JSON.parse(f.run('JSON.stringify(annotationProjectReviewEntries().map(row => ({slideId: row.slideId, annotationId: row.annotationId, reasons: [...row.reasons,], blocking: row.blocking})))'));
  assert.deepEqual(rows.map(row => row.slideId), ['s2', 's3', 's1'], 'blocking pages come first in page order');
  assert.equal(rows[0].annotationId, 'manual-s2', 'a targeted readiness failure keeps its mark target');
  assert.deepEqual(rows[0].reasons, ['有勾画尚未确认', '本页有 1 处需要核对']);
  assert.deepEqual(rows[1].reasons, ['缺少图片或讲稿']);
  assert.deepEqual(rows[2].reasons, ['本页有 2 处需要核对', '画面有重复内容，无法确定位置']);
  assert.ok(!rows.some(row => row.slideId === 's4'), 'batchable AI drafts stay out of the manual review queue');
}

async function mixedStages() {
  const f = fixture(6);
  f.inject = (op, id) => ({
    'detect_text:s1': {status: 'stale_input'},
    'detect_text:s2': null,
    'plan:s3': {status: 'skipped', reason: 'missing_inputs'},
    'plan:s4': {status: 'planned', added: 0},
    'align:s5': {status: 'failed', error: '音频缺失'},
  })[op + ':' + id];
  await f.start();
  await f.finish();
  assert.equal(f.status.dataset.taskState, 'error');
  const text = f.node('annotation-batch-pages').textContent;
  for (const match of [/第 1 页.*更新/, /第 2 页.*未返回/, /第 3 页.*讲稿/, /第 4 页.*无新增/, /第 5 页.*音频缺失/, /第 6 页.*已定位/]) {
    assert.match(text, match);
  }
  f.inject = null;
  await f.retry.onclick();
  await f.finish();
  assert.deepEqual(f.posts.slice(3), [
    ['detect_text', ['s1', 's2']], ['plan', ['s1', 's2', 's3']], ['align', ['s1', 's2', 's3', 's5']],
  ]);
  assert.match(f.status.textContent, /无新增/);
  assert.equal(f.pages.get('s5').items.length, 2);
}

async function cancelOrReset() {
  const f = fixture();
  await f.start();
  await f.run('cancelCurrentAnnotationJob()');
  await f.finish(); // Server finished OCR just before it received the cancel.
  assert.equal(f.posts.length, 1);
  assert.match(f.status.textContent, /取消/);
  let release;
  f.result = () => new Promise(resolve => { release = resolve; });
  await f.start();
  const pending = f.tick();
  f.run('resetAnnotationsProjectState()');
  f.ws.projectId = 'p';
  f.ws.activeJob = {jobId: 'replacement'};
  release({status: 'succeeded', result: {slides: f.ids.map(slide_id => ({slide_id, status: 'cached'}))}});
  await pending;
  assert.equal(f.ws.activeJob.jobId, 'replacement');
  assert.equal(f.status.style.display, 'none');
  assert.equal(f.retry.hidden, true);
  assert.equal(f.posts.length, 2);
}

async function preserveDraft() {
  const f = fixture();
  await f.start();
  await f.tick();
  f.go(1);
  f.ws.page.items.push({annotation_id: 'local-draft', __deferredAdd: true});
  f.ws.pendingOps.push({op: 'update', annotation_id: 'manual-s2'});
  let flushes = 0;
  f.box.window.flushAnnotationEditorEdits = () => flushes++;
  await f.finish();
  assert.equal(f.posts.length, 3);
  assert.equal(flushes, 0, 'background stages must not commit freshly selected page edits');
  assert.equal(f.ws.page.items[1].annotation_id, 'local-draft');
  assert.equal(f.ws.pendingOps.length, 1);
}

async function boundedRequests() {
  const f = fixture(41);
  await f.start();
  await f.finish();
  assert.equal(f.posts.length, 6);
  for (const op of ['detect_text', 'plan', 'align']) {
    const groups = f.posts.filter(([operation]) => operation === op);
    assert.deepEqual(groups.flatMap(([, ids]) => ids), f.ids);
    assert.ok(groups.every(([, ids]) => ids.length <= 40));
  }
}

(async () => {
  for (const test of [applyEligibleOnly, batchSyncsDriftedSettingsAndReportsMidConfirmConflict, unknownConfirmWithHealthySummaryKeepsNeedsRefresh, navigate, partialFailure, manualApplyResolvesOnlyTheConfirmedFailure, pendingReviewIsNotSuccessOrAutomaticallyReplanned, onlyFailedPagesRetryAfterNoopReviewAndBlocked, rejectedPlanReviewAppearsAndClearsAtSameRevision, crossPageReviewQueueMergesPageCauses, mixedStages, cancelOrReset, preserveDraft, boundedRequests]) {
    try { await test(); console.log(test.name, 'passed'); }
    catch (error) { console.error(test.name, error); process.exitCode = 1; }
  }
})();
