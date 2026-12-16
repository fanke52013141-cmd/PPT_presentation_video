// Real workspace polling with controlled timers and transport failures.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const nodes = new Map();
const timers = new Map();
let sequence = 0;
const box = {
  console, Date, Math, Map, Set, Promise,
  window: {}, state: {}, escHtml: String, showToast() {},
  setTimeout(fn) { timers.set(++sequence, fn); return sequence; },
  clearTimeout(id) { timers.delete(id); },
  setUiTaskState(node, status, text) { node.dataset.state = status; node.textContent = text; },
  document: {
    querySelectorAll: () => [],
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, {
        style: {}, dataset: {}, classList: {toggle() {}},
        setAttribute() {}, removeAttribute() {}, querySelectorAll: () => [],
      });
      return nodes.get(id);
    },
  },
  API: {},
};
vm.createContext(box);
vm.runInContext(fs.readFileSync('static/annotations_core.js', 'utf8'), box);
vm.runInContext(fs.readFileSync('static/annotations_workspace.js', 'utf8'), box);
const run = code => vm.runInContext(code, box);
const ws = run('ANNOTATIONS_WS');
async function tick() {
  const [id, fn] = timers.entries().next().value;
  timers.delete(id);
  await fn();
}

(async () => {
  ws.projectId = 'p';
  ws.page = {slide_id: 's', items: [], imageHash:'visual', narration:{beats:[{}]}};
  ws.slideIds = ['s'];
  ws.activeJob = {projectId: 'p', slideId: 's', jobId: 'job', operation: 'plan', startedAt: Date.now() - 6000};
  box.API.get = async () => { throw new Error('offline'); };
  run('pollAnnotationJob("job", "plan", "p", "s")');
  await tick();
  assert.equal(ws.activeJob.jobId, 'job', 'network loss must retain ownership and prevent duplicate submissions');
  assert.match(nodes.get('annotation-job-status').textContent, /重新获取/);
  assert.equal(timers.size, 1);
  box.API.get = async () => ({status: 'running', progress: 5});
  await tick();
  assert.match(nodes.get('annotation-job-status').textContent, /已用时/);
  assert.ok(!nodes.get('annotation-job-status').textContent.includes('%'));
  const posts = [];
  box.API.post = async url => { posts.push(url); return {cancelled: true}; };
  await run('cancelCurrentAnnotationJob()');
  await run('cancelCurrentAnnotationJob()');
  assert.equal(posts.length, 1);
  assert.equal(posts[0], '/api/projects/p/annotations/jobs/job/cancel');
  assert.ok(ws.activeJob, 'a cancel request is not a terminal server state');
  box.API.get = async () => ({status: 'cancelled'});
  await tick();
  assert.equal(ws.activeJob, null);
  assert.equal(nodes.get('annotation-btn-cancel-job').hidden, true);
  assert.match(nodes.get('annotation-job-status').textContent, /已取消/);
  assert.equal(nodes.get('annotation-btn-ai-plan').disabled, false);

  let release;
  ws.activeJob = {jobId: 'old'};
  box.API.get = () => new Promise(resolve => { release = resolve; });
  run('pollAnnotationJob("old", "plan", "p", "s")');
  const pending = tick();
  run('stopAnnotationJobPolling()'); // Leave and reopen the same project.
  ws.activeJob = {jobId: 'new'};
  const before = nodes.get('annotation-job-status').textContent;
  release({status: 'failed', error: 'old failure'});
  await pending;
  assert.equal(ws.activeJob.jobId, 'new');
  assert.equal(nodes.get('annotation-job-status').textContent, before);
  assert.equal(timers.size, 0);
  // Enter through the public action, not an artificial internal "next" flag.
  const followups = [];
  box.loadAnnotationCandidates = async () => {};
  const submit = box.submitAnnotationJob;
  ws.activeJob = null;
  ws.slideIds = ['s', 's2'];
  box.API.post = async (url, body) => {
    followups.push({operation: body.operation, ids: [...body.slide_ids]});
    return {job_id: 'job-' + followups.length};
  };
  box.API.get = async () => ({status: 'succeeded', result: {slides: [
    {slide_id: 's', status: 'stale_input'}, {slide_id: 's2', status: 'cached'},
  ]}});
  await run('autoAnnotateCurrentPage(true)');
  await tick();
  assert.deepEqual(followups, [
    {operation: 'detect_text', ids: ['s', 's2']}, {operation: 'plan', ids: ['s2']},
  ]);
  box.API.get = async () => ({status: 'succeeded', result: {slides: [{slide_id: 's2', status: 'planned', added: 0}]}});
  await tick();
  box.API.get = async () => ({status: 'succeeded', result: {slides: [{slide_id: 's', status: 'stale_input'}]}});
  await run('autoAnnotateCurrentPage()');
  await tick();
  assert.equal(followups.length, 3);
  assert.deepEqual(followups[2], {operation: 'detect_text', ids: ['s']});
  assert.equal(ws.activeJob, null);
  assert.match(nodes.get('annotation-job-status').textContent, /输入已更新/);

  // Alignment writes word_alignment.json, not annotations.json. Re-read just
  // the lookup from the authoritative slide, never replace local ink or audio.
  const jobStatus = nodes.get('annotation-job-status');
  const locator = {ink: {start: 1.5, end: 2}};
  let paints = 0;
  box.window.AnnotationTimeline = {active: () => true, render() { paints++; }};
  box.API.post = async () => ({job_id: 'a'});
  async function align(read, slides = [{slide_id: 's', status: 'aligned'}]) {
    ws.projectId = 'p';
    ws.activeJob = null;
    const items = [{annotation_id: 'ink', anchor: {quote: '报名'}}];
    const page = ws.page = {slide_id: 's', revision: 3, audio_locator: {}, items};
    ws.selectedAnnotationId = 'ink';
    box.API.get = async url => {
      if (url.endsWith('/jobs/a')) return {status: 'succeeded', result: {slides}};
      assert.equal(url, '/api/projects/p/annotations/slides/s');
      return read({slide_id: 's', revision: 3, audio_locator: locator, items: []});
    };
    await submit('align', {slideIds: slides.map(s => s.slide_id)});
    await tick();
    assert.equal(page.items, items);
    assert.equal(ws.selectedAnnotationId, 'ink');
    return page;
  }
  const aligned = await align(data => data);
  assert.equal(ws.page, aligned);
  assert.equal(aligned.audio_locator, locator);
  assert.equal(paints, 1);
  assert.equal(jobStatus.dataset.state, 'done');
  assert.doesNotMatch(jobStatus.textContent, /无法|失败/);
  for (const mutate of [
    () => { ws.projectId = 'other'; },
    () => { ws.pageGeneration++; },
    () => { ws.page.revision++; },
    () => { ws.editGeneration = (ws.editGeneration || 0) + 1; },
    data => { data.revision++; },
    data => { data.slide_id = 'other'; },
    () => { run('stopAnnotationJobPolling()'); },
  ]) {
    const original = await align(data => { mutate(data); return data; });
    assert.equal(Object.keys(original.audio_locator).length, 0, String(mutate));
  }
  let reads = 0;
  await align(() => { reads++; }, [{slide_id: 's2', status: 'aligned'}]);
  assert.equal(reads, 0, 'batch did not align the current slide');
  await align(() => { throw new Error('network'); });
  assert.equal(jobStatus.dataset.state, 'error');
  assert.match(jobStatus.textContent, /刷新失败/);
  await align(() => { reads++; }, [{slide_id: 's', status: 'failed', error: '没有音频'}]);
  assert.equal(jobStatus.dataset.state, 'error');
  assert.match(jobStatus.textContent, /没有音频/);
  assert.equal(paints, 1);
  assert.equal(reads, 0);
  for (const source of [{audio_hash: 'other-audio'}, {narration: {hash:'other-script'}}]) {
    const prior = await align(data => ({...data, ...source, narration_cues:[{beat_id:'new'}]}));
    assert.equal(prior.clockStale, true);
    assert.equal(prior.narration_cues.length, 0, 'do not mount timings for a different recording or script');
    assert.equal(Object.keys(prior.audio_locator).length, 0);
    assert.match(jobStatus.textContent, /旁白或讲稿已更新/);
  }
  console.log('annotation job progress checks passed');
})().catch(error => { console.error(error); process.exit(1); });
