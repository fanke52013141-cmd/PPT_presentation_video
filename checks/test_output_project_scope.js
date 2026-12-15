// Exercise actual workspace event handlers against deferred transport and a minimal DOM.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = process.env.CHECK_SOURCE_ROOT || path.join(__dirname, '..');
const defer = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
const drain = () => new Promise(resolve => setImmediate(resolve));

function fixture({ realCards = false } = {}) {
  const listeners = new Map(), requests = [], toasts = [], routes = new Map(), timers = [];
  const elements = new Map();
  function element(id) {
    const attributes = new Map();
    const node = {
      style: {}, dataset: {}, classList: { toggle() {}, contains() { return false; } },
      addEventListener(event, callback) { listeners.set(id + ':' + event, callback); },
      getAttribute(key) { return attributes.get(key); },
      setAttribute(key, val) { attributes.set(key, val); },
      hasAttribute(key) { return attributes.has(key); },
      removeAttribute(key) { attributes.delete(key); },
      querySelector() { return null; }, querySelectorAll() { return []; },
      replaceChildren() {}, append() {},
      pause() {}, load() {}, isConnected: true,
    };
    Object.defineProperty(node, 'src', {
      get: () => attributes.get('src'), set: value => attributes.set('src', value),
    });
    return node;
  }
  const target = element('target'); target.dataset.videoFilename = 'out.mp4'; target.setAttribute('src', 'A video');
  const unrelated = element('presenter'); unrelated.dataset.videoFilename = 'presenter'; unrelated.setAttribute('src', 'A presenter');
  for (const id of ['digital-human-panel', 'dh-upload-video-file', 'dh-btn-generate-all', 'dh-enabled', 'dh-generate-status',
    'dh-comfyui-avatar-file', 'dh-comfyui-avatar-status', 'dh-tab-upload']) {
    elements.set(id, element(id));
  }
  for (const id of ['dh-circle-canvas', 'dh-circle-layer', 'dh-preview-video', 'dh-btn-save',
    'dh-btn-apply-layout', 'dh-lock-status', 'dh-upload-start', 'dh-upload-short-policy',
    'dh-upload-timing', 'dh-upload-video-status', 'dh-tab-comfyui', 'step9-btn-skip']) {
    elements.set(id, element(id));
  }
  for (const id of ['step6-btn-export-audio', 'dh-btn-export-audio', 'dh-audio-export-status']) {
    elements.set(id, Object.assign(element(id), { textContent: id }));
  }
  const canvas = elements.get('dh-circle-canvas');
  canvas.clientWidth = 200; canvas.clientHeight = 100;
  const video = elements.get('dh-preview-video');
  Object.assign(video, { videoWidth: 200, videoHeight: 100, readyState: 2, duration: 12,
    currentTime: 0, parentElement: element('frame'), play: () => Promise.resolve(),
  });
  const local = new Map();
  const state = { currentProject: { id: 'A' } };
  const dispatch = (method, url, body) => {
    requests.push({ method, url, body });
    const handler = routes.get(method + ' ' + url);
    if (handler) return handler(body);
    if (method === 'GET' && url.endsWith('/config')) return {
      success: true, config: { enabled: false, avatar_id: 'test-avatar' }, audio_ready_count: 1, total_slides: 1,
    };
    return { success: true, videos: [] };
  };
  const box = {
    workspaceNavigationVersion: 1, state, console: { error() {}, warn() {} },
    isCurrentWorkspaceProject(id, ver) { return id === state.currentProject?.id && ver === box.workspaceNavigationVersion; },
    document: {
      readyState: 'loading', addEventListener: (event, fn) => listeners.set(event, fn),
      getElementById: id => elements.get(id) ?? null,
      querySelector: () => null, querySelectorAll: sel => sel.includes('video') ? [target, unrelated] : [],
    },
    showToast: text => toasts.push(text), addEventListener() {}, FormData: class { append() {} },
    renderPageTaskState() {}, setUiTaskState(node, _, label) { if (node) node.textContent = label; },
    escHtml: text => String(text),
    URL: { createObjectURL: file => file.url, revokeObjectURL() {} },
    setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; }, clearTimeout() {},
    localStorage: { getItem: key => local.get(key), setItem: (key, val) => local.set(key, val), removeItem: key => local.delete(key) },
    API: {
      get: async (url, extra) => dispatch('GET', url, extra),
      getBinary: async url => ({ url, size: 1024 }),
      post: async (url, body) => dispatch('POST', url, body),
      put: async (url, body) => dispatch('PUT', url, body),
      delete: async (url, body) => dispatch('DELETE', url, body),
      fetch: async (url, opts) => dispatch(opts.method, url, opts.body),
    },
    confirmLatest: null,
    showCustomConfirm(title, message, onYes) { box.confirmLatest = onYes; },
    switchTo(id) {
      box.workspaceNavigationVersion++;
      box.DigitalHumanPanel.resetProjectState?.();
      state.currentProject = { id };
    },
  };
  box.window = box;
  const ctx = vm.createContext(box);
  for (const name of ['output_render.js', 'digital_human_panel.js']) {
    vm.runInContext(fs.readFileSync(path.join(root, 'static', name), 'utf8'), ctx, { filename: name });
  }
  listeners.get('DOMContentLoaded')();
  const rendered = [];
  box.recordVideo = list => rendered.push([state.currentProject.id, list]);
  if (realCards) {
    for (const id of ['step8-btn-render', 'step8-video-list', 'step8-result-box']) {
      elements.set(id, element(id));
    }
  } else {
    vm.runInContext('showStep8VideoResult = recordVideo', ctx);
  }
  async function pickVideo() {
    elements.get('dh-upload-video-file').files = [{ name: 'placeholder.mp4' }];
    listeners.get('dh-upload-video-file:change')();
    await drain();
  }
  return { box, requests, routes, toasts, rendered, timers, elements, listeners, target, unrelated, pickVideo, video };
}

async function testSharedAudioExport() {
  const f = fixture();
  const audio = f.elements.get('step6-btn-export-audio');
  const presenter = f.elements.get('dh-btn-export-audio');
  const fromAudio = f.listeners.get('step6-btn-export-audio:click');
  const fromPresenter = f.listeners.get('dh-btn-export-audio:click');
  const writes = () => f.requests.filter(r => r.method === 'POST' && r.url.endsWith('/export-audio'));
  const pendingA = defer(), pendingB = defer();
  const enter = id => {
    f.box.switchTo(id);
    f.listeners.get('ppt:workspace-opened')();
  };
  f.routes.set('POST /api/projects/A/digital-human/export-audio', () => pendingA.promise);
  f.routes.set('POST /api/projects/B/digital-human/export-audio', () => pendingB.promise);
  const first = fromAudio();
  assert.ok(audio.disabled && presenter.disabled);
  assert.match(audio.textContent, /导出中/);
  assert.equal(audio.getAttribute('aria-busy'), 'true');
  await fromPresenter();
  assert.equal(writes().length, 1);
  enter('B');
  assert.ok(!audio.disabled && !presenter.disabled);
  const second = fromPresenter();
  assert.equal(writes().length, 2);
  pendingA.reject(new Error('stale A'));
  await first;
  assert.ok(audio.disabled && presenter.disabled);
  assert.ok(!f.toasts.some(text => text.includes('stale A')));
  pendingB.reject(new Error('503 fixture'));
  await second;
  assert.ok(!audio.disabled && !presenter.disabled);
  assert.equal(audio.textContent, 'step6-btn-export-audio');
  assert.equal(presenter.textContent, 'dh-btn-export-audio');
  assert.equal(f.toasts.filter(text => text.includes('503 fixture')).length, 1);
  const retry = defer(), downloads = [];
  f.box.document.body = { appendChild() {} };
  f.box.document.createElement = () => ({ click() { downloads.push(this.href); }, remove() {} });
  f.routes.set('POST /api/projects/B/digital-human/export-audio', () => retry.promise);
  const trying = fromAudio();
  f.box.workspaceNavigationVersion++; // another step, same project entry
  retry.resolve({ success: true, url: '/local/output.mp3', slides: 2, duration_sec: 18 });
  await trying;
  assert.equal(writes().length, 3);
  assert.deepEqual(downloads, ['/local/output.mp3']);
  assert.ok(!audio.disabled && !presenter.disabled);
  const stale = defer();
  f.routes.set('POST /api/projects/B/digital-human/export-audio', () => stale.promise);
  const oldEntry = fromPresenter();
  enter('A');
  assert.ok(!audio.disabled && !presenter.disabled);
  enter('B');
  assert.ok(audio.disabled && presenter.disabled);
  await fromAudio();
  assert.equal(writes().length, 4);
  stale.resolve({ success: true, url: '/local/obsolete.mp3' });
  await oldEntry;
  assert.deepEqual(downloads, ['/local/output.mp3']);
  assert.ok(!audio.disabled && !presenter.disabled);
}

async function testNarrationExportProtection() {
  const f = fixture();
  const panel = f.box.DigitalHumanPanel;
  const audio = f.elements.get('step6-btn-export-audio');
  const presenter = f.elements.get('dh-btn-export-audio');
  const run = f.listeners.get('step6-btn-export-audio:click');
  const writes = () => f.requests.filter(r => r.method === 'POST' && r.url.endsWith('/export-audio'));
  panel.setNarrationReadiness('第 2 页旁白已修改');
  assert.ok(audio.disabled && presenter.disabled);
  assert.match(presenter.title, /第 2 页/);
  await run();
  assert.equal(writes().length, 0);
  panel.setNarrationReadiness('');
  f.box.hasStep6PendingEdits = () => true;
  f.box.flushStep6PendingEdits = async () => false;
  await run();
  assert.equal(writes().length, 0);
  assert.ok(f.toasts.some(s => /保存失败/.test(s)));
  f.box.hasStep6PendingEdits = () => false;
  panel.syncAudioExportState();
  assert.ok(!audio.disabled && !presenter.disabled);
  const downloads = [];
  f.box.document.body = { appendChild() {} };
  f.box.document.createElement = () => ({ click() { downloads.push(this.href); }, remove() {} });
  f.routes.set('POST /api/projects/A/digital-human/export-audio', () => ({ success: true, url: '/output.mp3' }));
  const transfer = defer();
  f.box.API.getBinary = async () => transfer.promise;
  const exporting = run();
  await drain();
  panel.setNarrationReadiness('第 1 页旁白已修改');
  transfer.resolve({ url: '/output.mp3', size: 1 });
  await exporting;
  assert.deepEqual(downloads, [], 'edited during transfer must suppress download');
  panel.setNarrationReadiness('');
  f.box.API.getBinary = async () => { throw Object.assign(new Error('语音配置不符'), {status: 409}); };
  await run();
  assert.deepEqual(downloads, [], 'a stale GET is not an audio download');
  assert.match(f.elements.get('dh-audio-export-status').textContent, /语音配置不符/);
}

async function testDisabledPresenterRecovers() {
  const f = fixture();
  const panel = f.box.DigitalHumanPanel;
  const enabled = f.elements.get('dh-enabled');
  let config = { enabled: true, mode: 'upload', upload_start_sec: 0 };
  const base = '/api/projects/A/digital-human/config';
  const input = f.elements.get('dh-upload-start');
  const warning = f.elements.get('dh-upload-timing');
  f.routes.set('GET ' + base, () => ({
    config: { ...config }, total_slides: 2, audio_ready_count: 1,
    audio_export_issue: '第 1 页需补齐音频', upload_video_exists: true,
    output_readiness: config.enabled && config.mode === 'upload'
      ? { enabled: true, ready: false, issues: ['upload_video_too_short'],
        message: '讲师视频短于课程，请更换视频', duration_sec: 2, expected_duration_sec: 5.8 }
      : { enabled: config.enabled, ready: !config.enabled, issues: [] },
  }));
  let rejectDisable = true;
  f.routes.set('PUT ' + base, body => {
    if (body.upload_start_sec < 0) throw new Error('视频起点必须为非负秒数');
    if (body.enabled === false && rejectDisable) throw new Error('保存失败');
    return { success: true, config: config = { ...config, ...body } };
  });
  await panel.loadStep9Data();
  assert.match(warning.textContent, /素材 2 秒.*课程 5.8 秒.*短于课程/);
  assert.equal(f.elements.get('dh-btn-export-audio').disabled, true);
  const badStart = async () => {
    input.value = '-1';
    f.listeners.get('dh-upload-start:change')();
    await assert.rejects(panel.waitForPendingPersistence(), /非负秒数/);
    assert.equal(input.getAttribute('aria-invalid'), 'true');
  };
  await badStart();
  enabled.checked = false;
  f.listeners.get('dh-enabled:change')();
  await assert.rejects(panel.waitForPendingPersistence(), /非负秒数|保存失败/);
  await drain();
  assert.equal(config.enabled, true, 'rejected disable cannot release a block');
  rejectDisable = false;
  enabled.checked = false;
  f.listeners.get('dh-enabled:change')();
  await panel.waitForPendingPersistence();
  await drain();
  assert.equal(input.getAttribute('aria-invalid'), 'false');
  assert.equal((await panel.getOutputStatus()).canRender, true);
  let next = null;
  f.box.navigateToStep = async step => { next = step; };
  await f.listeners.get('step9-btn-skip:click')({ preventDefault() {}, stopImmediatePropagation() {} });
  assert.equal(next, 8, 'successful disable must allow direct navigation without reloading');
  enabled.checked = true;
  f.listeners.get('dh-enabled:change')();
  await panel.waitForPendingPersistence();
  await drain();
  await badStart();
  f.listeners.get('dh-tab-comfyui:click')();
  await panel.waitForPendingPersistence();
  assert.equal(config.mode, 'latentsync', 'obsolete upload validation cannot poison the other mode');
}

function testPublishedVideoCards() {
  const f = fixture({ realCards: true });
  const current = { kind: 'full', artifact_state: 'current', filename: 'new.mp4', url: '/new.mp4' };
  const older = { ...current, filename: 'older.mp4', url: '/older.mp4' };
  const preview = { ...current, kind: 'preview', url: '/preview.mp4' };
  const speed = { ...current, is_speed_variant: true, url: '/speed.mp4' };
  const stale = { ...current, artifact_state: 'stale', url: '/stale.mp4' };
  const render = (items, url) => {
    f.box.showStep8VideoResult(items, url);
    assert.equal(f.elements.get('step8-result-box').style.display, 'block');
    return f.elements.get('step8-video-list').innerHTML;
  };
  const cards = [stale, preview, speed, current, older];
  for (const requested of [null, stale.url, preview.url, speed.url, older.url]) {
    const html = render(cards, requested);
    const selected = requested === older.url ? older : current;
    assert.equal(html.match(/下载 MP4/g)?.length, 1);
    const link = html.split('<a href="').slice(1).find(a => a.split('</a>')[0].includes('下载 MP4'));
    assert.ok(link.startsWith(selected.url + '"'), 'only a current, non-speed full MP4 may be primary');
    assert.match(html, /下载单页预览/);
    assert.match(html, /下载调速版/);
    assert.match(html, /下载历史版本/);
  }
  assert.doesNotMatch(render([stale, preview, speed]), /下载 MP4/);
  assert.match(render([current], current.url), /成片视频/);
}

async function main() {
  testPublishedVideoCards();
  await testSharedAudioExport();
  await testNarrationExportProtection();
  await testDisabledPresenterRecovers();
  const f = fixture();
  await drain();
  const upload = defer();
  f.routes.set('POST /api/projects/A/digital-human/upload', () => upload.promise);
  await f.pickVideo();
  f.box.switchTo('B');
  upload.resolve({ success: true });
  await drain();
  assert.ok(!f.requests.some(r => r.method === 'PUT' && r.url.includes('/B/')), 'A upload rewrites B');
  assert.equal((await f.box.DigitalHumanPanel.getOutputStatus()).enabled, false);

  f.box.switchTo('A');
  const reject = defer();
  f.routes.set('POST /api/projects/A/digital-human/upload', () => reject.promise);
  await f.pickVideo();
  f.box.switchTo('B');
  reject.reject(new Error('素材 A 失败'));
  await drain();
  assert.equal((await f.box.DigitalHumanPanel.getOutputStatus()).canRender, true);
  f.box.switchTo('A');
  await assert.rejects(f.box.DigitalHumanPanel.waitForPendingPersistence(), /素材 A 失败/);
  await f.box.DigitalHumanPanel.loadStep9Data();
  await f.listeners.get('dh-btn-generate-all:click')();
  assert.ok(f.toasts.some(s => s.includes('素材 A 失败')), 'original upload error is lost');
  f.routes.set('POST /api/projects/A/digital-human/upload', () => ({ success: true }));
  await f.pickVideo();
  await f.box.DigitalHumanPanel.waitForPendingPersistence();

  // Failed remote footage cannot poison the unrelated local upload branch.
  const avatar = f.elements.get('dh-comfyui-avatar-file');
  avatar.files = [{name: 'footage.mp4'}];
  const refusal = Object.assign(new Error('内部错误: [Errno 111] Connection refused'), {status: 500});
  const footage = 'POST /api/projects/A/digital-human/avatars';
  f.routes.set(footage, () => { throw refusal; });
  f.listeners.get('dh-comfyui-avatar-file:change')();
  await drain();
  const avatarStatus = f.elements.get('dh-comfyui-avatar-status');
  assert.match(avatarStatus.textContent, /启动对口型服务.*直接上传视频/);
  assert.doesNotMatch(avatarStatus.textContent, /Errno/);
  await assert.rejects(f.box.DigitalHumanPanel.waitForPendingPersistence(), /Connection refused/);
  const unsuitable = Object.assign(new Error('请上传 MP4 或 MOV 实拍底片'), {status: 422});
  f.routes.set(footage, () => { throw unsuitable; });
  f.listeners.get('dh-comfyui-avatar-file:change')();
  await drain();
  assert.match(avatarStatus.textContent, /请上传 MP4 或 MOV/);
  f.listeners.get('dh-tab-upload:click')();
  await f.box.DigitalHumanPanel.waitForPendingPersistence();
  await f.pickVideo();
  await f.box.DigitalHumanPanel.waitForPendingPersistence();

  // Confirmation before and after the Windows file-release wait is scoped.
  f.box.deleteStep8Video('out.mp4');
  f.box.switchTo('B');
  await f.box.confirmLatest();
  assert.ok(!f.requests.some(r => r.method === 'DELETE'));
  f.box.switchTo('A');
  f.box.deleteStep8Video('out.mp4');
  const result = f.box.confirmLatest();
  assert.equal(f.target.getAttribute('src'), undefined);
  assert.equal(f.unrelated.getAttribute('src'), 'A presenter');
  f.box.switchTo('B');
  f.timers.find(t => t.ms === 300).fn();
  await result;
  assert.ok(!f.requests.some(r => r.method === 'DELETE'));

  const speed = defer();
  f.box.switchTo('A');
  f.routes.set('POST /api/projects/A/videos/out.mp4/speed', () => speed.promise);
  const speedResult = f.box.generateStep8SpeedVideo('out.mp4', 1.25);
  f.box.switchTo('B');
  speed.resolve({ success: true, videos: [{ filename: 'speed-a.mp4' }] });
  await speedResult;
  assert.deepEqual(f.rendered, []);
  // A → B → A still invalidates the first A session's callbacks.
  f.box.switchTo('A');
  f.box.deleteStep8Pptx('pptx-a');
  f.box.switchTo('B');
  f.box.switchTo('A');
  await f.box.confirmLatest();
  assert.ok(!f.requests.some(r => r.method === 'DELETE'));
  // Old geometry is displayed as the actual rendered cover geometry.
  f.box.localStorage.setItem('PPT_DH_FIXED_LAYOUT', JSON.stringify({
    circle: { cx: 0.6, cy: 0.7, r: 0.2 }, video: { zoom: 2, ox: 1, oy: 0 }, shape: 'rect',
  }));
  f.routes.set('GET /api/projects/A/digital-human/config', () => ({
    success: true, upload_video_exists: true,
    config: {enabled: true, mode: 'upload', upload_start_sec: 2.5,
      circle: { cx: 0.5, cy: 0.5, r: 0.5 }, video: {zoom: .65, ox: 0, oy: 1}},
    output_readiness: {enabled: true, ready: false, message: '上传讲师视频短于课程'},
  }));
  await f.box.DigitalHumanPanel.loadStep9Data();
  f.video.onloadedmetadata();
  assert.equal(f.video.style.left, '0px', 'explicit zero panning becomes centering');
  assert.equal(f.video.style.width, '200px', 'saved zoom below cover must not shrink the playback');
  assert.equal(f.video.currentTime, 2.5);
  assert.equal((await f.box.DigitalHumanPanel.getOutputStatus()).canRender, false);
  assert.ok(!f.requests.some(r => r.method === 'PUT' && r.body?.video?.zoom === 2));
  f.listeners.get('dh-btn-save:click')();
  await f.box.DigitalHumanPanel.waitForPendingPersistence();
  const saved = f.requests.filter(r => r.method === 'PUT').at(-1).body;
  assert.equal(saved.circle.cx, 0.5, 'save must keep the current geometry');
  assert.equal(saved.shape, 'circle');
  assert.ok(!f.requests.some(r => r.method === 'PUT' && r.body?.video?.zoom === 2));
  f.listeners.get('dh-btn-apply-layout:click')();
  await f.box.DigitalHumanPanel.waitForPendingPersistence();
  assert.ok(f.requests.some(r => r.method === 'PUT' && r.body?.video?.zoom === 2 && r.body?.shape === 'rect'));
  console.log('output project scoping and presenter preview checks passed');
}

main().catch(error => { console.error(error); process.exitCode = 1; });
