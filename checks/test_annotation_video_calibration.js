const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const context = {window: {}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/annotation_preview.js'), 'utf8'), context);
const time = (frame, fps = 30) => vm.runInContext(`annotationVideoAudioTime(${frame}, ${fps}, {audio_start_sec: .5, audio_content_duration_sec: 4}, 6)`, context);
assert.equal(time(14), null, 'leading silent frames cannot become negative audio times');
assert.equal(time(15), 0);
assert.equal(time(90), 2.5, 'page delay is subtracted exactly once');
assert.equal(time(134), 134 / 30 - .5);
assert.equal(time(135), null, 'audio end and trailing video hold are not valid speech points');
assert.equal(time(180), null);
assert.equal(time(10, 0), null);
context.ANNOTATIONS_WS = {page: {items: [{annotation_id: 'ann_001'}, {annotation_id: 'ann_002'}]}};
const message = context.annotationPrepareError({body: {detail: {
  code: 'annotation_prepare_failed', items: [{annotation_id: 'ann_002', reason: 'anchor_quote_mismatch'}],
}}});
assert.match(message, /^批注 2：讲稿已修改.*重新选择.*手动指定起笔时间/);
const label = context.annotationPreviewItemLabel;
assert.equal(label({
  annotation_id: 'ann_001', target: {kind: 'region', path_strokes: [[[1, 1], [2, 2]]]},
  timing: {trigger_mode: 'manual', time_reference: 'audio', manual_start_sec: 3, manual_end_sec: 5},
}, 0), '第 1 条手绘 · 旁白 3.00–5.00 秒');
assert.equal(label({
  annotation_id: 'ann_002', target: {kind: 'region'},
  timing: {trigger_mode: 'manual', time_reference: 'slide', manual_start_sec: 0},
}, 1), '第 2 条框选 · 页面 0.00 秒');
assert.equal(label({annotation_id: 'ann_003', anchor: {quote: '  先求差\n  再求比例  '}}, 2), '第 3 条 · 先求差 再求比例');
assert.equal(label({annotation_id: 'ann_004', anchor: {quote: '字'.repeat(29)}}, 3), `第 4 条 · ${'字'.repeat(28)}…`);

function fixture() {
  const deferred = () => {
    let resolve;
    const promise = new Promise(done => { resolve = done; });
    return { promise, resolve };
  };
  const status = {style: {}, textContent: ''};
  const data = new Map();
  const calls = {posts: 0, gets: [], toasts: [], stops: 0};
  const box = {
    window: {AnnotationPlayer: {stop: () => calls.stops++}},
    document: {getElementById: id => id === 'annotation-preview-status' ? status : null},
    sessionStorage: {getItem: key => data.get(key), setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key)},
    ANNOTATIONS_WS: {projectId: 'p', pageGeneration: 1, page: {slide_id: 's', revision: 3}, pendingOps: [], failedOps: []},
    annotationsApiBase: pid => `/projects/${pid}/annotations`,
    API: {},
    clearInterval() {},
    flushAnnotationsSave: async () => {},
    annotationTriggerNeedsSelection: () => false,
    showToast: text => calls.toasts.push(text),
  };
  vm.createContext(box);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/annotation_preview.js'), 'utf8'), box);
  const state = vm.runInContext('ANNOTATION_PREVIEW', box);
  return {box, deferred, calls, status, state};
}

async function lifecycle() {
  {
    const {box, deferred, calls, status, state} = fixture();
    const flush = deferred();
    box.flushAnnotationsSave = () => flush.promise;
    box.API.post = () => { calls.posts++; };
    const shown = box.window.showAnnotationSyncPreview();
    box.window.stopAnnotationSyncPreview();
    flush.resolve();
    await shown;
    assert.equal(calls.posts, 0, 'closing before save finishes must not start a build');
    assert.equal(state.request, null);
    assert.equal(status.textContent, '');
  }
  {
    const {box, deferred, calls, status, state} = fixture();
    const ack = deferred();
    const jobResult = deferred();
    box.API.post = () => { calls.posts++; return ack.promise; };
    box.API.get = url => {
      calls.gets.push(url);
      return jobResult.promise;
    };
    const old = box.window.showAnnotationSyncPreview();
    await new Promise(resolve => setImmediate(resolve)); // first POST started, acknowledgement still pending
    assert.equal(calls.posts, 1);
    box.window.stopAnnotationSyncPreview();
    const current = box.window.showAnnotationSyncPreview();
    const owner = state.request;
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls.posts, 1, 'reopen must attach to an in-flight submission');
    ack.resolve({job_id: 'local-ack'});
    await old;
    assert.equal(state.request, owner, 'late cleanup cannot clear the newly opened operation');
    assert.notEqual(status.textContent, '');
    box.window.stopAnnotationSyncPreview();
    jobResult.resolve({status: 'succeeded', result: {revision: 3}});
    await current;
    assert.equal(calls.gets.filter(url => url.includes('subtitle-settings')).length, 0);
    assert.deepEqual(calls.toasts, []);
  }
  {
    const {box, deferred, calls, state} = fixture();
    const subtitleFetch = deferred();
    const subtitleStarted = deferred();
    box.API.post = async () => ({job_id: 'local-ready'});
    box.API.get = async url => {
      if (!url.includes('subtitle-settings')) return {status: 'succeeded', result: {revision: 3}};
      subtitleStarted.resolve();
      return subtitleFetch.promise;
    };
    const shown = box.window.showAnnotationSyncPreview();
    await subtitleStarted.promise;
    box.ANNOTATIONS_WS.editGeneration = 1;
    subtitleFetch.resolve({subtitle_style: {}});
    await shown;
    assert.equal(state.prepared, null, 'edits after job success must still reject a stale timeline');
    assert.deepEqual(calls.toasts, ['页面已经更新，请重新预览。']);
  }
}

lifecycle().then(() => console.log('video calibration clock boundaries and request ownership checks passed'))
  .catch(error => { console.error(error); process.exitCode = 1; });
