// Real mask workspace/editor scripts with a small, deterministic browser shell.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const makeContext = () => {
  const ctx = vm.createContext({
    AbortController, console,
    document: { getElementById: () => null, addEventListener() {} },
    state: {
      currentProject: { id: 'p1' }, activeSlideIndex: 0,
      canvasState: { boxes: [], selectedBoxIndex: 0, smartSelect: { active: false } },
    },
    workspaceNavigationVersion: 1,
    normalizeMaskReveal: () => ({ type: 'fade_in', duration: 0.5 }),
    showToast() {},
  });
  ctx.window = ctx;
  for (const file of ['mask_workspace.js', 'mask_editor.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'static', file), 'utf8'), ctx);
  }
  let saved = 0;
  ctx.scheduleStep5Autosave = () => { saved += 1; };
  ctx.appliedSaves = () => saved;
  for (const method of [
    'renderStep5BoxesForm', 'renderStep5NarrationPanel', 'updateMaskBoxFromManualMask',
    'invalidateStep5ExactPreview', 'selectStep5MaskBox', 'ensureSmartActionBar',
    'updateSmartActionBar', 'removeSmartActionBar', 'redrawCanvas',
  ]) ctx[method] = () => {};
  ctx.maskPixelBounds = () => ({ x: 0, y: 0, w: 9, h: 8 });
  ctx.isCurrentWorkspaceProject = (id, rev) => id === ctx.state.currentProject.id && rev === ctx.workspaceNavigationVersion;
  return ctx;
};
const rle = { encoding: 'row_runs_v1', width: 100, height: 100, runs: [[2, 1, 9]] };
const makeGroup = id => ({
  id, box: { x: 0, y: 0, w: 10, h: 10 }, visual_group_id: 'g1',
  narration_beat_id: 'b1', narration_beat_ids: ['b1'],
  narration_group_id: 'g1', linked_segment_id: 'b1', spoken_text: '甲',
  narration_fragments: [{ id: 'b1::1', beat_id: 'b1', group_id: 'g1', text: '甲' }],
  source: 'ai_auto_mask', manual_mask: { source: 'ai_auto_mask_v3_exact_rle', rle, strokes: [] },
});
const run = (ctx, source) => vm.runInContext(source, ctx);

async function testSmartLastResponse() {
  const ctx = makeContext();
  ctx.fixture = [makeGroup('g1'), makeGroup('g2')];
  run(ctx, 'manifestData = { slides: [{slide_id:"s1", groups:[fixture[0]]}, {slide_id:"s2", groups:[fixture[1]]}] };');
  ctx.state.canvasState.boxes = [ctx.groupToMaskBox(ctx.fixture[0])];
  let respond;
  let signal;
  ctx.API = { post(url, _body, options) {
    assert.ok(url.includes('p1/steps/5/slides/s1/'));
    signal = options?.signal;
    return new Promise(resolve => { respond = resolve; });
  } };

  ctx.startSmartSelection(0);
  ctx.state.canvasState.smartSelect.positive = [{ x: 1, y: 2 }];
  const pending = ctx.generateSmartSelection();
  const p2 = ctx.groupToMaskBox(ctx.fixture[1]);
  ctx.state.activeSlideIndex = 1;
  ctx.state.canvasState.boxes = [p2];
  ctx.cancelSmartSelection();
  respond({ rle: { ...rle, runs: [[7, 2, 20]] } });
  await pending;
  assert.equal(ctx.appliedSaves(), 0);
  assert.equal(p2.manual_mask.rle.runs[0][0], 2);
  assert.equal(signal.aborted, true);

  // Result ownership survives index changes of *other* boxes, not deletion
  // or starting a second selection.
  ctx.state.activeSlideIndex = 0;
  const first = ctx.groupToMaskBox(ctx.fixture[0]);
  ctx.state.canvasState.boxes = [p2, first];
  ctx.startSmartSelection(1);
  ctx.state.canvasState.smartSelect.positive = [{ x: 1, y: 2 }];
  const reordered = ctx.generateSmartSelection();
  ctx.state.canvasState.boxes.shift();
  respond({ rle: { ...rle, runs: [[7, 2, 20]] } });
  await reordered;
  assert.equal(first.manual_mask.source, 'manual_smart_selection');
  assert.equal(first.manual_mask.rle.runs[0][0], 7);
  assert.equal(ctx.appliedSaves(), 1);
}

function testExplicitUnlink() {
  const ctx = makeContext();
  ctx.slide = { slide_id: 's1', groups: [makeGroup('g1')] };
  ctx.scriptSlide = { slide_id: 's1', narration_beats: [{id: 'b1', group_id: 'g1', spoken_text: '甲'}] };
  run(ctx, 'manifestData = { slides: [slide] }; step2Contract = { slides: [scriptSlide] };');
  ctx.state.canvasState.boxes = [ctx.groupToMaskBox(ctx.slide.groups[0])];
  ctx.toggleStep5FragmentLink('b1::1');
  ctx.syncMaskBoxesToSlide(ctx.slide, ctx.state.canvasState.boxes);
  ctx.normalizeManifestNarrationFragments();
  const group = ctx.slide.groups[0];
  assert.equal(group.narration_binding_mode, 'manual');
  assert.equal(group.link_to_narration, false);
  assert.equal(group.narration_beat_id, '');
  assert.equal(group.spoken_text, '');
  assert.equal(group.linked_segment_id, undefined);
  assert.equal(group.narration_fragments.length, 0);
  const reloaded = ctx.getSlideMaskBoxes(ctx.slide);
  assert.equal(reloaded.length, 1);
  assert.equal(reloaded[0].narration_beat_id, '');
  ctx.state.canvasState.boxes = reloaded;
  ctx.toggleStep5FragmentLink('b1::1');
  ctx.syncMaskBoxesToSlide(ctx.slide, ctx.state.canvasState.boxes);
  assert.equal(ctx.slide.groups[0].link_to_narration, true);
  assert.equal(ctx.slide.groups[0].narration_beat_id, 'b1');
}

async function testRetryFailedDraftBeforeNavigation() {
  const ctx = makeContext();
  ctx.fixture = { slides: [{ slide_id: 's1', groups: [makeGroup('g1')] }] };
  run(ctx, 'manifestData = fixture; manifestProjectId = "p1"; manifestVersion = "saved-before";');
  ctx.state.canvasState.boxes = ctx.getSlideMaskBoxes(ctx.fixture.slides[0]);
  ctx.state.canvasState.boxes[0].text_label = '重要草稿';
  ctx.state.step5DraftRevision = 1;
  let writes = 0;
  ctx.API = { async put(url, payload) {
    assert.ok(url.endsWith('p1/steps/5/draft'));
    assert.equal(payload.expected_manifest_sha256, 'saved-before');
    assert.equal(payload.slides[0].groups[0].visible_text, '重要草稿');
    if (++writes === 1) throw new Error('offline network failure');
    return { success: true, manifest_sha256: 'saved-after' };
  } };
  assert.equal(await ctx.PPTStudio.flushStep5PendingEdits(), false);
  assert.equal(ctx.hasStep5PendingEdits(), true);
  assert.equal(await ctx.PPTStudio.flushStep5PendingEdits(), true);
  assert.equal(ctx.hasStep5PendingEdits(), false);
  assert.equal(ctx.PPTStudio.getMaskManifestVersion(), 'saved-after');
  assert.equal(writes, 2);
}

async function testDraftOwnershipAcrossProjects() {
  const ctx = makeContext();
  ctx.renderPageTaskState = () => {};
  ctx.firstManifest = { slides: [{ slide_id: 's1', groups: [makeGroup('old')] }] };
  ctx.secondManifest = { slides: [{ slide_id: 's2', groups: [makeGroup('new')] }] };
  run(ctx, 'manifestData = firstManifest; manifestProjectId = "p1"; manifestVersion = "old-v1";');
  ctx.state.canvasState.boxes = ctx.getSlideMaskBoxes(ctx.firstManifest.slides[0]);
  ctx.state.step5DraftRevision = 3;
  const requests = [];
  ctx.API = { put(url, payload) {
    return new Promise(resolve => requests.push({url, payload, resolve}));
  } };
  const oldSave = ctx.saveStep5Draft();
  assert.equal(requests.length, 1);
  assert.ok(requests[0].url.endsWith('/p1/steps/5/draft'));

  ctx.state.currentProject = {id: 'p2'};
  ctx.workspaceNavigationVersion += 1;
  // Even if the old manifest still exists briefly, no request can use it in p2.
  const stale = await ctx.saveStep5Draft();
  assert.equal(stale.success, false);
  assert.equal(requests.length, 1);
  ctx.resetStep5ProjectState();
  assert.equal(ctx.PPTStudio.getMaskManifestVersion(), null);
  assert.equal(ctx.hasStep5PendingEdits(), false);

  run(ctx, 'manifestData = secondManifest; manifestProjectId = "p2"; manifestVersion = "new-v1";');
  ctx.state.canvasState.boxes = ctx.getSlideMaskBoxes(ctx.secondManifest.slides[0]);
  ctx.state.step5DraftRevision = 1;
  const newSave = ctx.saveStep5Draft();
  assert.equal(requests.length, 2);
  assert.ok(requests[1].url.endsWith('/p2/steps/5/draft'));
  assert.deepEqual(requests.map(r => r.payload.slides[0].slide_id), ['s1', 's2']);

  requests[0].resolve({success: true, manifest_sha256: 'old-v2'});
  await oldSave;
  assert.equal(ctx.PPTStudio.getMaskManifestVersion(), 'new-v1');
  assert.equal(ctx.state.step5SavedRevision, 0);
  assert.equal(ctx.hasStep5PendingEdits(), true);

  requests[1].resolve({success: true, manifest_sha256: 'new-v2'});
  await newSave;
  assert.equal(ctx.PPTStudio.getMaskManifestVersion(), 'new-v2');
  assert.equal(ctx.state.step5SavedRevision, 1);
  assert.equal(ctx.hasStep5PendingEdits(), false);
}

async function testMaskConfirmationGuard() {
  const ctx = makeContext();
  ctx.state.currentProject.audio_confirmed = true;
  ctx.fixture = { slides: [{ slide_id: 's1', groups: [makeGroup('g1')] }] };
  run(ctx, 'manifestData = fixture; manifestProjectId = "p1"; manifestVersion = "draft";');
  ctx.state.canvasState.boxes = ctx.getSlideMaskBoxes(ctx.fixture.slides[0]);
  ctx.refreshCurrentProjectStatus = async () => {};
  ctx.renderStep5Workspace = () => {};
  const dialogs = [], writes = [];
  ctx.showCustomConfirm = (...params) => dialogs.push(params);
  ctx.API = { async put(url, payload) {
    writes.push({url, payload});
    return {success: true, manifest_sha256: 'confirmed'};
  } };
  const cancelled = ctx.saveStep5Masks();
  assert.equal(await ctx.saveStep5Masks(), false);
  assert.equal(dialogs.length, 1);
  dialogs[0][3]();
  assert.equal(await cancelled, false);
  assert.deepEqual(writes, []);
  assert.equal(ctx.state.canvasState.confirmingMasks, false);

  const old = ctx.saveStep5Masks();
  ctx.state.currentProject.id = 'p2';
  ctx.workspaceNavigationVersion += 1;
  dialogs[1][2]();
  assert.equal(await old, false);
  assert.deepEqual(writes, []);

  ctx.state.currentProject.id = 'p1';
  const approved = ctx.saveStep5Masks();
  assert.match(dialogs[2][1], /音频和已有成片会保留/);
  dialogs[2][2]();
  assert.equal(await approved, true);
  assert.equal(writes.length, 1);
  assert.ok(writes[0].url.endsWith('/p1/steps/5/result'));
  assert.equal(writes[0].payload.expected_manifest_sha256, 'draft');
  assert.equal(ctx.state.canvasState.confirmingMasks, false);
}

async function testMaskWarningAndEmptyHandoff() {
  const ctx = makeContext();
  ctx.fixture = {
    slides: [{slide_id: 's1', groups: [makeGroup('g1')]}, {slide_id: 's2', groups: []}],
    ai_mask_annotation: {
      quality_status: 'needs_review', fallback_slide_ids: ['s1'],
      review_issues: [{slide_id: 's1', severity: 'warning', message: '复核'}],
    },
  };
  run(ctx, 'manifestData = fixture; manifestProjectId = "p1"; manifestVersion = "v1";');
  ctx.state.canvasState.boxes = ctx.getSlideMaskBoxes(ctx.fixture.slides[0]);
  const dialogs = [], writes = [], focused = [];
  ctx.showCustomConfirm = (...params) => dialogs.push(params);
  ctx.focusAiMaskIssue = issue => focused.push(issue.slide_id);
  ctx.API = { async put(url) { writes.push(url); return {success: true, manifest_sha256: 'v2'}; } };
  ctx.refreshCurrentProjectStatus = async () => {};
  ctx.renderStep5Workspace = () => {};
  const first = ctx.saveStep5Masks();
  assert.match(dialogs[0][1], /第 2 页没有有效标注/);
  assert.match(dialogs[0][1], /本地规则初标/);
  assert.match(dialogs[0][1], /1 个问题/);
  assert.equal(dialogs[0][4].cancel, '返回补标');
  dialogs[0][3]();
  assert.equal(await first, false);
  assert.deepEqual(focused, ['s2']);
  assert.equal(writes.length, 0);
  ctx.fixture.slides[1].groups.push(makeGroup('g2'));
  const second = ctx.saveStep5Masks();
  assert.doesNotMatch(dialogs[1][1], /没有有效标注/);
  assert.equal(dialogs[1][4].confirm, '已复核，继续');
  dialogs[1][2]();
  assert.equal(await second, true);
  assert.equal(writes.length, 1);
}

async function testClearAndSemanticControls() {
  const ctx = makeContext();
  const clear = {}, semantic = { classList: { toggle() {} } }, confirm = { classList: { toggle() {} } };
  ctx.document.getElementById = id => ({
    'step5-btn-clear-current': clear, 'step5-btn-semantic-blocks': semantic, 'step5-btn-confirm-next': confirm,
  })[id];
  ctx.updateStep5ClearButton();
  assert.equal(clear.disabled, true);
  assert.match(clear.title, /没有可清除/);
  ctx.state.canvasState.boxes.push(makeGroup('g1'));
  ctx.updateStep5ClearButton();
  assert.equal(clear.disabled, false);
  ctx.renderPageTaskState = () => {};
  ctx.resetStep5ProjectState();
  assert.equal(clear.disabled, true);

  const writes = [], warnings = [];
  ctx.console = { warn: (...args) => warnings.push(args) };
  ctx.API = { post: (url, body) => new Promise((resolve, reject) => writes.push({ url, body, resolve, reject })) };
  const open = () => run(ctx, 'manifestData = {slides:[{slide_id:"s1"}]}; manifestProjectId = "p1"; manifestVersion = "v1";');
  open();
  const first = ctx.runStep5SemanticBlocks();
  assert.equal(await ctx.runStep5SemanticBlocks(), false);
  assert.equal(writes.length, 1);
  assert.equal(writes[0].body.expected_manifest_sha256, 'v1');
  assert.ok(semantic.disabled && confirm.disabled);
  // Reopening the same project must not let an obsolete finally release a newer request.
  ctx.workspaceNavigationVersion++;
  ctx.resetStep5ProjectState();
  open();
  const next = ctx.runStep5SemanticBlocks();
  await Promise.resolve();
  writes[0].reject(new Error('old 409'));
  assert.equal(await first, false);
  assert.ok(semantic.disabled && confirm.disabled);
  assert.equal(warnings.length, 0);
  writes[1].reject(Object.assign(new Error('conflict'), { status: 409 }));
  assert.equal(await next, false);
  assert.ok(!semantic.disabled && !confirm.disabled);
  const retry = ctx.runStep5SemanticBlocks();
  await Promise.resolve();
  writes[2].reject(Object.assign(new Error('timed out'), { name: 'TimeoutError' }));
  assert.equal(await retry, false);
  assert.ok(!semantic.disabled && !confirm.disabled);
  ctx.loadStep5Data = async () => true;
  const recovered = ctx.runStep5SemanticBlocks();
  await Promise.resolve();
  writes[3].resolve({ success: true });
  assert.equal(await recovered, true);
  assert.ok(!semantic.disabled && !confirm.disabled);
}

(async () => {
  await testSmartLastResponse();
  testExplicitUnlink();
  await testRetryFailedDraftBeforeNavigation();
  await testMaskConfirmationGuard();
  await testDraftOwnershipAcrossProjects();
  await testMaskWarningAndEmptyHandoff();
  await testClearAndSemanticControls();
  console.log('Middle Mask checks passed: 7');
})().catch(error => { console.error(error); process.exitCode = 1; });
