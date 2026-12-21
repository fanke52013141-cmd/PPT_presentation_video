// 勾画标注工作区(可见步骤 6，内部 Step 10):项目/页面生命周期、三栏渲染、选中联动、
// 自动保存与冲突处理。纯逻辑在 annotations_core.js;画布交互与属性编辑在
// annotations_editor.js;本模块不实现业务算法,只做编排与渲染。

const ANNOTATIONS_WS = {
  projectId: '',
  slideIds: [],
  activeIndex: 0,
  summary: null,
  settingsRevision: 0,
  page: { slide_id: '', revision: 0, items: [] },
  pendingOps: [],
  saveTimer: null,
  saveInFlight: false,
  saveGeneration: 0,
  scopeGeneration: 0,
  pageGeneration: 0,
  histories: {},
  selectedAnnotationId: null,
  loading: false,
  // 422 被拒绝的操作:与待存队列隔离,由用户显式重试或丢弃
  failedOps: [],
  failedOpsMessage: '',
  // 409 冲突:保留被拒批次与服务端当前 revision,等待用户恢复
  conflict: null,
  // 跨项目/跨页暂存:`${projectId}::${slideId}` -> 未保存操作
  draftOps: {},
  deferredDrafts: {},
  // 讲稿文本选区暂存:先选旁白文字、再点文字候选时直接带上锚点
  pendingNarrationAnchor: null,
  // Cross-page review only records the item to focus after an explicit click.
  // It never changes the visible page while a summary refresh is in flight.
  reviewJump: null,
  reviewContinue: null,
  // Page transition/loading errors are independent of background AI jobs.
  pageLoadFailure: null,
  summaryUnavailable: false,
  pagePresentationBlocked: false,
  settingsPending: false,
};

// Small, browser-session result log keyed by project; never edits annotation data.
const ANNOTATION_APPLY_RESULTS = new Map();

function annotationsApiBase(projectId = ANNOTATIONS_WS.projectId) {
  return `/api/projects/${projectId}/annotations`;
}

// 本地临时条目 id:时间戳+自增序号,避免同一毫秒内的两条标注 id 碰撞。
function nextLocalAnnotationId() {
  ANNOTATIONS_WS.localSeq = (ANNOTATIONS_WS.localSeq || 0) + 1;
  return `local_${Date.now()}_${ANNOTATIONS_WS.localSeq}`;
}

// ------------------------------------------------------------ 项目生命周期

function resetAnnotationsProjectState() {
  window.AnnotationTimeline?.dispose();
  window.resetAnnotationDrawing?.();
  const strip = document.getElementById('annotation-thumb-strip');
  if (strip) strip.innerHTML = '';
  const body = document.getElementById('annotation-workspace-body');
  if (body) { body.inert = false; body.style.display = 'none'; }
  const root = document.getElementById('step-panel-10');
  if (root) root.inert = false;
  ANNOTATIONS_WS.switchingPage = false;
  ANNOTATIONS_WS.loading = false;
  ANNOTATIONS_WS.summaryUnavailable = false;
  ANNOTATIONS_WS.decisionPending = false;
  ANNOTATIONS_WS.settingsPending = false;
  ANNOTATIONS_WS.pagePresentationBlocked = false;
  ANNOTATIONS_WS.pageLoadFailure = null;
  renderAnnotationPageLoadFailure();
  ANNOTATIONS_WS.applying = false;
  ANNOTATIONS_WS.applyToken = null;
  window.cancelAnnotationRepair?.();
  stashAnnotationDeferredDrafts();
  stashAnnotationDraft(ANNOTATIONS_WS.projectId, ANNOTATIONS_WS.page.slide_id, [
    ...ANNOTATIONS_WS.pendingOps, ...ANNOTATIONS_WS.failedOps, ...(ANNOTATIONS_WS.conflict?.operations || []),
  ]);
  ++ANNOTATIONS_WS.saveGeneration;
  ++ANNOTATIONS_WS.scopeGeneration;
  ++ANNOTATIONS_WS.pageGeneration;
  clearTimeout(ANNOTATIONS_WS.saveTimer);
  ANNOTATIONS_WS.saveTimer = null;
  ANNOTATIONS_WS.pendingOps = [];
  ANNOTATIONS_WS.saveInFlight = false;
  ANNOTATIONS_WS.savePromise = null;
  ANNOTATIONS_WS.failedOps = [];
  ANNOTATIONS_WS.failedOpsMessage = '';
  ANNOTATIONS_WS.conflict = null;
  // draftOps 按 project+slide 键控,跨项目保留用户未保存工作
  ANNOTATIONS_WS.histories = {};
  ANNOTATIONS_WS.projectId = '';
  ANNOTATIONS_WS.slideIds = [];
  ANNOTATIONS_WS.summary = null;
  ANNOTATIONS_WS.page = { slide_id: '', revision: 0, items: [] };
  ANNOTATIONS_WS.selectedAnnotationId = null;
  ANNOTATIONS_WS.pendingNarrationAnchor = null;
  ANNOTATIONS_WS.reviewJump = null;
  ANNOTATIONS_WS.reviewContinue = null;
  ANNOTATIONS_WS.batchReview = null;
  window.stopAnnotationSyncPreview?.();
  window.__annotationsEnabled = false;
  window.__annotationModuleState = 'not_started';
  renderAnnotationSaveStatus('idle');
}

function annotationDraftKey(projectId, slideId) {
  return `${projectId || ''}::${slideId || ''}`;
}

function hasUnsavedAnnotationEdits() {
  return Boolean(ANNOTATIONS_WS.pendingOps.length || ANNOTATIONS_WS.failedOps.length
    || ANNOTATIONS_WS.conflict || ANNOTATIONS_WS.saveInFlight
    || (ANNOTATIONS_WS.page.items || []).some(item => item.__deferredAdd)
    || Object.values(ANNOTATIONS_WS.draftOps).some(ops => ops.length)
    || Object.values(ANNOTATIONS_WS.deferredDrafts).some(items => items.length)
    || window.hasAnnotationEditorEdits?.());
}
window.hasUnsavedAnnotationEdits = hasUnsavedAnnotationEdits;

function stashAnnotationDeferredDrafts() {
  if (!ANNOTATIONS_WS.projectId || !ANNOTATIONS_WS.page.slide_id) return;
  const key = annotationDraftKey(ANNOTATIONS_WS.projectId, ANNOTATIONS_WS.page.slide_id);
  const items = (ANNOTATIONS_WS.page.items || []).filter(item => item.__deferredAdd);
  if (items.length) ANNOTATIONS_WS.deferredDrafts[key] = JSON.parse(JSON.stringify(items));
  else delete ANNOTATIONS_WS.deferredDrafts[key];
}

function stashAnnotationDraft(projectId, slideId, operations) {
  const ops = (operations || []).filter(Boolean);
  if (!projectId || !slideId || !ops.length) return;
  const key = annotationDraftKey(projectId, slideId);
  ANNOTATIONS_WS.draftOps[key] = [...(ANNOTATIONS_WS.draftOps[key] || []), ...ops];
}

// 保存期间的上下文三重守卫:请求代次、项目、页面任一变化即视为过期。
function annotationContextChanged(generation, projectId, slideId) {
  return generation !== ANNOTATIONS_WS.saveGeneration
    || ANNOTATIONS_WS.projectId !== projectId
    || ANNOTATIONS_WS.page.slide_id !== slideId;
}

// local_ 临时 id 的目标内容指纹(与 operationAlreadyApplied 同一组字段,
// 不取整个 target:自由笔迹的 path_points 不会原样回到服务端响应)。
function annotationTargetFingerprint(item) {
  const target = item?.target || {};
  return JSON.stringify([
    target.kind ?? null,
    target.granularity ?? null,
    target.polygons ?? null,
    target.token_ids ?? null,
    target.quote ?? null,
  ]);
}

// 保存成功后本地临时 id 已在服务端定型。把仍在队列/隔离区里引用 local_ id
// 的操作重写到新服务端 id(在飞窗口内的撤销/编辑),否则下一轮 flush 必然
// 以 unknown_id 整批被拒。已定型的 add 直接撤下。
function remapAnnotationLocalOps(batchOperations, responseItems, existingIds = new Set()) {
  const map = new Map();
  const usedIds = new Set();
  (Array.isArray(batchOperations) ? batchOperations : []).forEach(op => {
    if (!op || op.op !== 'add' || typeof op.__local_id !== 'string') return;
    const fingerprint = annotationTargetFingerprint(op.item);
    const match = (responseItems || []).find(item => {
      if (usedIds.has(item.annotation_id) || existingIds.has(item.annotation_id)) return false;
      return annotationTargetFingerprint(item) === fingerprint;
    });
    if (match) {
      map.set(op.__local_id, match.annotation_id);
      usedIds.add(match.annotation_id);
    }
  });
  if (!map.size) return;
  const rewrite = operations => operations
    .filter(op => !(op && op.op === 'add' && typeof op.__local_id === 'string' && map.has(op.__local_id)))
    .map(op => {
      if (op && typeof op.annotation_id === 'string'
        && op.annotation_id.startsWith('local_') && map.has(op.annotation_id)) {
        return { ...op, annotation_id: map.get(op.annotation_id) };
      }
      return op;
    });
  ANNOTATIONS_WS.pendingOps = rewrite(ANNOTATIONS_WS.pendingOps);
  ANNOTATIONS_WS.failedOps = rewrite(ANNOTATIONS_WS.failedOps);
  ANNOTATIONS_WS.page.items = (ANNOTATIONS_WS.page.items || []).map(item => (
    map.has(item.annotation_id) ? { ...item, annotation_id: map.get(item.annotation_id) } : item
  ));
  if (map.has(ANNOTATIONS_WS.selectedAnnotationId)) ANNOTATIONS_WS.selectedAnnotationId = map.get(ANNOTATIONS_WS.selectedAnnotationId);
  window.AnnotationTimeline?.remap(map);
  window.remapAnnotationDrawing?.(map);
  ANNOTATIONS_WS.histories[ANNOTATIONS_WS.page.slide_id]?.remapIds(map);
}

function mergeAnnotationServerItems(items) {
  const deferred = (ANNOTATIONS_WS.page.items || []).filter(item => item.__deferredAdd);
  const merged = AnnotationsCore.replayPendingOperations(items, [...ANNOTATIONS_WS.failedOps, ...ANNOTATIONS_WS.pendingOps]);
  return [...merged, ...deferred.filter(item => !merged.some(entry => entry.annotation_id === item.annotation_id))];
}

async function flushAnnotationsSave() {
  window.flushAnnotationEditorEdits?.();
  const projectId = ANNOTATIONS_WS.projectId;
  const slideId = ANNOTATIONS_WS.page.slide_id;
  if (ANNOTATIONS_WS.savePromise) await ANNOTATIONS_WS.savePromise;
  while (projectId === ANNOTATIONS_WS.projectId && slideId === ANNOTATIONS_WS.page.slide_id) {
    if (ANNOTATIONS_WS.savePromise) {
      await ANNOTATIONS_WS.savePromise;
      continue;
    }
    window.flushAnnotationEditorEdits?.();
    window.finishAnnotationFreehand?.();
    if (!ANNOTATIONS_WS.pendingOps.length || ANNOTATIONS_WS.failedOps.length || ANNOTATIONS_WS.conflict) return;
    const promise = saveAnnotationBatch();
    ANNOTATIONS_WS.savePromise = promise;
    try { await promise; } finally {
      if (ANNOTATIONS_WS.savePromise === promise) ANNOTATIONS_WS.savePromise = null;
    }
  }
}

async function saveAnnotationBatch() {
  window.finishAnnotationFreehand?.();
  if (!ANNOTATIONS_WS.projectId || !ANNOTATIONS_WS.page.slide_id) return;
  if (ANNOTATIONS_WS.saveInFlight || !ANNOTATIONS_WS.pendingOps.length) {
    return;
  }
  clearTimeout(ANNOTATIONS_WS.saveTimer);
  ANNOTATIONS_WS.saveTimer = null;
  const generation = ++ANNOTATIONS_WS.saveGeneration;
  const projectId = ANNOTATIONS_WS.projectId;
  const slideId = ANNOTATIONS_WS.page.slide_id;
  // 本地条目的 update/delete 合并进对应 add,避免服务端 unknown_id 整批拒绝
  const coalesced = AnnotationsCore.coalesceLocalOperations(
    ANNOTATIONS_WS.pendingOps,
    ANNOTATIONS_WS.failedOps,
    null,
    localId => {
      const itemIndex = (ANNOTATIONS_WS.page.items || []).findIndex(item => item.annotation_id === localId);
      if (itemIndex >= 0) ANNOTATIONS_WS.page.items.splice(itemIndex, 1);
    }
  );
  const operations = coalesced.operations;
  ANNOTATIONS_WS.failedOps = coalesced.failedOps;
  ANNOTATIONS_WS.pendingOps = [];
  const expectedRevision = ANNOTATIONS_WS.page.revision;
  const existingIds = new Set((ANNOTATIONS_WS.page.items || []).map(item => item.annotation_id).filter(id => !String(id).startsWith('local_')));
  if (!operations.length) {
    renderAnnotationSaveStatus(ANNOTATIONS_WS.failedOps.length ? 'invalid' : 'idle');
    return;
  }
  ANNOTATIONS_WS.saveInFlight = true;
  renderAnnotationSaveStatus('saving');
  let res = null;
  let error = null;
  try {
    res = await API.patch(
      `${annotationsApiBase(projectId)}/slides/${encodeURIComponent(slideId)}`,
      { expected_revision: expectedRevision, operations },
      { silent: true }
    );
  } catch (err) {
    error = err;
  }

  // ---- 过期响应:绝不触碰当前(可能已属于其他项目/页面)的状态 ----
  if (annotationContextChanged(generation, projectId, slideId)) {
    // 代次仍归属本次请求(仅切页,未开新 flush)时必须复位在飞标志,
    // 否则自动保存永久停摆(B1);项目已切换时由新上下文自管标志。
    if (generation === ANNOTATIONS_WS.saveGeneration) {
      ANNOTATIONS_WS.saveInFlight = false;
    }
    if (error !== null) {
      // 旧上下文的失败批次:归属原页草稿,等待用户回到该页时恢复
      stashAnnotationDraft(projectId, slideId, operations);
    }
    // 旧上下文的成功响应:成果已在服务端,无需暂存(回页时重新加载即可)
    return;
  }

  // ---- 当前上下文:成功路径(状态更新与渲染分离,R4-002) ----
  if (error === null) {
    ANNOTATIONS_WS.page.revision = res.revision;
    // Rejected proposals are tied to the previous revision, not to saved ink.
    if (res.revision > expectedRevision && ANNOTATIONS_WS.page.aiSnapshot)
      delete ANNOTATIONS_WS.page.aiSnapshot.review_issues;
    remapAnnotationLocalOps(operations, res.items || [], existingIds);
    ANNOTATIONS_WS.page.items = mergeAnnotationServerItems(res.items || []);
    ANNOTATIONS_WS.saveInFlight = false;
    ANNOTATIONS_WS.conflict = null;
    delete ANNOTATIONS_WS.draftOps[annotationDraftKey(projectId, slideId)];
    // 服务端条目已替换本地临时 id;选中态失效时就近改选最后一项
    const selectionMissing = !ANNOTATIONS_WS.page.items.some(entry => entry.annotation_id === ANNOTATIONS_WS.selectedAnnotationId);
    if (selectionMissing && ANNOTATIONS_WS.selectedAnnotationId) {
      ANNOTATIONS_WS.selectedAnnotationId = ANNOTATIONS_WS.page.items.length
        ? ANNOTATIONS_WS.page.items[ANNOTATIONS_WS.page.items.length - 1].annotation_id
        : null;
    }
    renderAnnotationSaveStatus(ANNOTATIONS_WS.pendingOps.length || ANNOTATIONS_WS.failedOps.length ? 'pending' : 'saved');
    // UI 渲染故障绝不影响保存结果,也绝不触发操作重发(R4-002)
    try {
      renderAnnotationItems();
      renderAnnotationOverlay();
      renderAnnotationNarrationHighlights();
      if (typeof renderAnnotationItemEditor === 'function') renderAnnotationItemEditor();
      refreshAnnotationsStepFlag();
    } catch (renderError) {
      console.error('annotation render failed after save:', renderError);
    }
    return;
  }

  // ---- 当前上下文:失败路径(R4-003/R4-006) ----
  ANNOTATIONS_WS.saveInFlight = false;
  const failure = AnnotationsCore.classifyPatchFailure(error.status, error.body);
  if (failure.kind === 'revision_conflict') {
    ANNOTATIONS_WS.conflict = {
      projectId,
      slideId,
      operations,
      currentRevision: failure.currentRevision,
    };
    renderAnnotationSaveStatus('conflict', failure.message);
    showToast(`保存失败：${failure.message} 请点“载入并重试”以保留当前修改。`);
  } else if (failure.kind === 'validation_failed') {
    // 422:被拒操作隔离到失败草稿,不自动重试也不静默丢弃
    ANNOTATIONS_WS.failedOps = [...ANNOTATIONS_WS.failedOps, ...operations];
    const first = failure.issues?.[0];
    ANNOTATIONS_WS.failedOpsMessage = first ? `${first.path} ${first.message}` : failure.message;
    renderAnnotationSaveStatus('invalid', ANNOTATIONS_WS.failedOpsMessage);
    showToast(`保存被拒绝:${ANNOTATIONS_WS.failedOpsMessage}`);
  } else {
    // 网络/5xx:结果未知。重取服务端页面做内容去重:已生效的操作直接落账,
    // 未生效的放回队列等待显式重试(点击重试按钮或下一次编辑)。
    let remaining = operations;
    let appliedOnServer = false;
    try {
      const page = await API.get(`${annotationsApiBase(projectId)}/slides/${encodeURIComponent(slideId)}`, { silent: true });
      if (!annotationContextChanged(generation, projectId, slideId)) {
        const deduped = AnnotationsCore.dedupeOperationsAgainstPage(operations, page.items || []);
        remaining = deduped.remaining;
        appliedOnServer = deduped.applied.length > 0;
        // 服务端真值始终落账:重试以最新 revision 发起,避免必败的 409 循环(B3)
        ANNOTATIONS_WS.page.revision = page.revision || ANNOTATIONS_WS.page.revision;
        ANNOTATIONS_WS.page.aiSnapshot = page.ai_suggestion_snapshot || null;
        remapAnnotationLocalOps(deduped.applied, page.items || [], existingIds);
        ANNOTATIONS_WS.page.items = AnnotationsCore.replayPendingOperations(
          mergeAnnotationServerItems(page.items || []), remaining,
        );
        if (!remaining.length) {
          appliedOnServer = true;
        }
      }
    } catch (refetchError) {
      /* 服务端不可达:全部操作按未生效处理 */
    }
    if (remaining.length) {
      ANNOTATIONS_WS.pendingOps = [...remaining, ...ANNOTATIONS_WS.pendingOps];
      renderAnnotationSaveStatus(appliedOnServer ? 'pending' : 'error', failure.message);
      showToast('保存失败，修改已保留。请在页面上方重试。');
    } else {
      ANNOTATIONS_WS.saveInFlight = false;
      renderAnnotationSaveStatus('saved');
      try {
        renderAnnotationItems();
        renderAnnotationOverlay();
        renderAnnotationNarrationHighlights();
        if (typeof renderAnnotationItemEditor === 'function') renderAnnotationItemEditor();
      } catch (renderError) {
        console.error('annotation render failed after dedupe:', renderError);
      }
    }
  }
  throw error;
}

// 409 恢复:载入服务端版本,重放被拒批次;重放仍被拒的部分走 422 隔离。
async function resolveAnnotationConflict() {
  const conflict = ANNOTATIONS_WS.conflict;
  if (!conflict) return;
  const projectId = ANNOTATIONS_WS.projectId;
  const slideId = ANNOTATIONS_WS.page.slide_id;
  if (conflict.projectId !== projectId || conflict.slideId !== slideId) {
    ANNOTATIONS_WS.conflict = null;
    return;
  }
  let page;
  try {
    page = await API.get(`${annotationsApiBase(projectId)}/slides/${encodeURIComponent(slideId)}`);
  } catch (error) {
    showToast('载入服务端版本失败,请稍后重试。');
    return;
  }
  if (ANNOTATIONS_WS.conflict !== conflict
    || ANNOTATIONS_WS.projectId !== projectId
    || ANNOTATIONS_WS.page.slide_id !== slideId) {
    return;
  }
  ANNOTATIONS_WS.page.revision = page.revision || 0;
  ANNOTATIONS_WS.page.aiSnapshot = page.ai_suggestion_snapshot || null;
  ANNOTATIONS_WS.conflict = null;
  ANNOTATIONS_WS.pendingOps = [...(conflict.operations || []), ...ANNOTATIONS_WS.pendingOps];
  ANNOTATIONS_WS.page.items = mergeAnnotationServerItems(page.items || []);
  renderAnnotationSaveStatus('pending');
  try {
    renderAnnotationItems();
    renderAnnotationOverlay();
  } catch (renderError) {
    console.error('annotation render failed after conflict reload:', renderError);
  }
  await flushAnnotationsSave().catch(() => {});
}

// 422 隔离区重试:由用户显式触发(点击重试按钮),单次有界。
async function retryAnnotationFailedOps() {
  if (!ANNOTATIONS_WS.failedOps.length) return;
  ANNOTATIONS_WS.pendingOps = [...ANNOTATIONS_WS.failedOps, ...ANNOTATIONS_WS.pendingOps];
  ANNOTATIONS_WS.failedOps = [];
  ANNOTATIONS_WS.failedOpsMessage = '';
  await flushAnnotationsSave().catch(() => {});
}

// 422 隔离区丢弃:被拒操作在修正前会阻塞本页所有自动保存(flush 见
// failedOps 非空即返回)。当用户无法/不想修正时,显式丢弃被拒操作,
// 让 pendingOps 中的合法编辑恢复落盘,避免整页死锁与退出时静默丢失。
async function discardAnnotationFailedOps() {
  if (!ANNOTATIONS_WS.failedOps.length) return;
  const count = ANNOTATIONS_WS.failedOps.length;
  let confirmed = false;
  if (typeof window.showCustomConfirm === 'function') {
    confirmed = await new Promise(resolve => {
      window.showCustomConfirm(
        '丢弃被拒绝的修改',
        `有 ${count} 条修改因内容非法被服务端拒绝（${ANNOTATIONS_WS.failedOpsMessage || '原因见上方提示'}）。丢弃后这些修改将不可恢复，其余未保存的编辑会继续自动保存。`,
        () => resolve(true),
        () => resolve(false),
      );
    });
  } else {
    confirmed = window.confirm(`丢弃 ${count} 条被拒绝的修改？此操作不可恢复。`);
  }
  if (!confirmed) return;
  ANNOTATIONS_WS.failedOps = [];
  ANNOTATIONS_WS.failedOpsMessage = '';
  renderAnnotationSaveStatus(ANNOTATIONS_WS.pendingOps.length ? 'pending' : 'idle');
  await flushAnnotationsSave().catch(() => {});
}

function queueAnnotationSave(operationOrList) {
  const operations = Array.isArray(operationOrList) ? operationOrList : [operationOrList];
  if (!operations.length) return;
  ANNOTATIONS_WS.editGeneration = (ANNOTATIONS_WS.editGeneration || 0) + 1;
  ANNOTATIONS_WS.pendingOps.push(...operations.filter(Boolean));
  if (!ANNOTATIONS_WS.failedOps.length && !ANNOTATIONS_WS.conflict) renderAnnotationSaveStatus('pending');
  clearTimeout(ANNOTATIONS_WS.saveTimer);
  ANNOTATIONS_WS.saveTimer = setTimeout(() => {
    flushAnnotationsSave().catch(() => {});
  }, 700);
}

// ------------------------------------------------------------ 数据加载

function getAnnotationHandoffTarget() {
  const { projectId, page, selectedAnnotationId } = ANNOTATIONS_WS;
  if (projectId !== state.currentProject?.id || !page.slide_id) return { slideId: '', annotationId: '' };
  const selected = page.items.find(item => item.annotation_id === selectedAnnotationId);
  return { slideId: page.slide_id, annotationId: selected?.status?.content !== 'disabled' && selected
    ? selected.annotation_id : '' };
}

async function loadStep10Data(context = {}) {
  const projectId = state.currentProject?.id;
  if (!projectId) return;
  const remembered = getAnnotationHandoffTarget();
  const entry = (ANNOTATIONS_WS.entryRequest || 0) + 1;
  ANNOTATIONS_WS.entryRequest = entry;
  await flushAnnotationsSave().catch(() => {});
  if (state.currentProject?.id !== projectId || ANNOTATIONS_WS.entryRequest !== entry) return;
  // Returning from another step is not a new project. Preserve the original job
  // and its batch, including the later OCR -> plan -> alignment requests.
  if (ANNOTATIONS_WS.projectId !== projectId) {
    resetAnnotationsProjectState();
    ANNOTATIONS_WS.projectId = projectId;
  }
  const generation = ANNOTATIONS_WS.scopeGeneration;
  const active = () => state.currentProject?.id === projectId && ANNOTATIONS_WS.projectId === projectId
    && ANNOTATIONS_WS.scopeGeneration === generation && ANNOTATIONS_WS.entryRequest === entry;
  ANNOTATIONS_WS.loading = true;
  ANNOTATIONS_WS.runtimeBlocked = false;
  ANNOTATIONS_WS.summaryUnavailable = false;
  ANNOTATIONS_WS.pageLoadFailure = null;
  renderAnnotationPageLoadFailure();
  renderAnnotationActionButtons();
  try {
    const diagnostics = await API.get('/api/runtime/diagnostics', {silent: true});
    if (!active()) return;
    if (diagnostics.annotation_runtime?.version !== 'annotation_batch_bcd_v1'
        || !diagnostics.annotation_runtime?.ready) {
      ANNOTATIONS_WS.runtimeBlocked = true;
      renderAnnotationMissingState();
      return;
    }
    await reloadAnnotationsSummary();
    if (!active()) return;
    if (!ANNOTATIONS_WS.slideIds.length) {
      ANNOTATIONS_WS.activeIndex = 0;
      ANNOTATIONS_WS.page = { slide_id: '', revision: 0, items: [] };
      renderAnnotationThumbnails();
      renderAnnotationMissingState();
      return;
    }
    const issue = ANNOTATIONS_WS.summary?.readiness?.blocking?.[0];
    const firstBlocked = issue?.slide_id
      || ANNOTATIONS_WS.summary?.slides?.find(row => row.plan_review_issues?.length)?.slide_id;
    const explicit = Boolean(context?.slideId) && ANNOTATIONS_WS.slideIds.includes(context.slideId);
    if (context?.slideId && !explicit) showToast('无法定位原分镜页，已打开当前项目中的有效页面。');
    const keep = !explicit && !context?.slideId && ANNOTATIONS_WS.slideIds.includes(remembered.slideId);
    const preferred = explicit ? context.slideId : keep ? remembered.slideId : firstBlocked;
    const target = Math.max(0, ANNOTATIONS_WS.slideIds.indexOf(preferred));
    // While applying, the original page is the revision barrier for the write.
    // Re-enter the view without replacing its snapshot until that write ends.
    if (ANNOTATIONS_WS.applying && ANNOTATIONS_WS.page.slide_id) return;
    const loaded = await selectAnnotationPage(target);
    if (!active() || !loaded) return;
    const {page} = ANNOTATIONS_WS;
    const annotationId = explicit ? context.annotationId : keep ? remembered.annotationId
      : page.slide_id === issue?.slide_id ? issue.annotation_id : '';
    const item = page.items.find(row => row.annotation_id === annotationId && row.status?.content !== 'disabled');
    if (annotationId && !item && explicit) showToast('无法定位原批注，已打开对应分镜页。');
    if (item && !ANNOTATIONS_WS.selectedAnnotationId && !hasUnsavedAnnotationEdits()
        && !annotationPrerequisitesBlocked()) selectAnnotationItem(item.annotation_id);
  } catch (error) {
    if (!active()) return;
    ANNOTATIONS_WS.summaryUnavailable = true;
    renderAnnotationMissingState('无法读取勾画数据，请检查服务连接后重试。');
  } finally {
    if (active()) {
      ANNOTATIONS_WS.loading = false;
      renderAnnotationFlow();
    }
  }
}

async function reloadAnnotationsSummary(optional = false) {
  const projectId = ANNOTATIONS_WS.projectId;
  const generation = ANNOTATIONS_WS.scopeGeneration;
  const request = (ANNOTATIONS_WS.summaryRequest || 0) + 1;
  ANNOTATIONS_WS.summaryRequest = request;
  const summary = await (optional ? API.getOptional(annotationsApiBase(projectId)) : API.get(annotationsApiBase(projectId)));
  if (optional && summary?.success === false) return;
  if (!projectId || ANNOTATIONS_WS.projectId !== projectId || generation !== ANNOTATIONS_WS.scopeGeneration
      || request !== ANNOTATIONS_WS.summaryRequest) return;
  // A summary refresh racing a newer settings write must not flip the
  // checkbox back.
  if ((summary.settings?.revision ?? 0) < ANNOTATIONS_WS.settingsRevision && ANNOTATIONS_WS.summary?.settings)
    summary.settings = ANNOTATIONS_WS.summary.settings;
  ANNOTATIONS_WS.summary = summary;
  ANNOTATIONS_WS.settingsRevision = summary?.settings?.revision || 0;
  ANNOTATIONS_WS.slideIds = (summary?.slides || []).map(item => item.slide_id);
  const enabledToggle = document.getElementById('annotation-enabled-toggle');
  if (enabledToggle) enabledToggle.checked = summary?.settings?.enabled === true;
  const emphasis = document.getElementById('annotation-ai-emphasis');
  if (emphasis) emphasis.value = summary?.settings?.defaults?.emphasis || 'moderate';
  updateAnnotationDecisionButton();
  refreshAnnotationsStepFlag();
  return summary;
}

// Restore the saved decision even when reopening directly into Output.
async function loadAnnotationWorkflowState(projectId) {
  if (!projectId || state.currentProject?.id !== projectId) return;
  ANNOTATIONS_WS.projectId = projectId;
  await reloadAnnotationsSummary(true);
}

window.loadAnnotationWorkflowState = loadAnnotationWorkflowState;

function refreshAnnotationsStepFlag() {
  const enabled = ANNOTATIONS_WS.summary?.settings?.enabled === true;
  const moduleState = ANNOTATIONS_WS.summary?.module_state || 'not_started';
  const changed = window.__annotationsEnabled !== enabled || window.__annotationModuleState !== moduleState;
  window.__annotationsEnabled = enabled;
  window.__annotationModuleState = moduleState;
  if (changed && state.currentProject && typeof updateStepperUI === 'function') {
    updateStepperUI(state.currentStep, state.currentProject.step_status || {});
  }
}

function refreshAnnotationModuleState() {
  refreshAnnotationsStepFlag();
}

// ------------------------------------------------------------ 决策与逐页确认

function annotationDecisionNeeded() {
  const {settings,readiness} = ANNOTATIONS_WS.summary || {};
  return settings?.enabled === false && settings.decision !== 'no_annotations'
    && readiness?.can_render === false;
}

function updateAnnotationDecisionButton(unavailable = Boolean(ANNOTATIONS_WS.loading || ANNOTATIONS_WS.activeJob
    || ANNOTATIONS_WS.applying || ANNOTATIONS_WS.switchingPage || ANNOTATIONS_WS.decisionPending)) {
  // The switch already handles opting out when it is on. This recovery action
  // is only needed when an automatic pass blocks export with the switch off.
  let button = document.getElementById('annotation-btn-decision');
  if (!annotationDecisionNeeded()) {
    button?.remove?.();
    return;
  }
  if (!button) {
    const toggle = document.getElementById('annotation-enabled-toggle')?.closest?.('label');
    if (!toggle) return;
    button = document.createElement('button');
    button.id = 'annotation-btn-decision';
    button.type = 'button';
    button.className = 'secondary compact-action-btn';
    button.textContent = '本项目不使用勾画';
    button.onclick = requestAnnotationDecision;
    toggle.after(button);
  }
  button.disabled = unavailable;
}

async function requestAnnotationDecision() {
  const ws = ANNOTATIONS_WS;
  if (!annotationDecisionNeeded() || ws.decisionPending || ws.loading || ws.activeJob || ws.applying
      || window.AnnotationTimeline?.canLeave() === false) return false;
  const project = ws.projectId, scope = ws.scopeGeneration, revision = ws.settingsRevision;
  const current = () => ws.projectId === project && ws.scopeGeneration === scope;
  if (!project) return false;
  ws.decisionPending = true;
  renderAnnotationActionButtons();
  try {
    const ok = await showCustomConfirm('本项目不使用勾画？', '导出的视频不包含勾画，已有草稿会保留。',
      null, null, {confirm:'不使用勾画',cancel:'继续核对'});
    if (!ok || !current() || revision !== ws.settingsRevision) return false;
    return await setAnnotationsEnabled(false, {quiet:true});
  } finally {
    if (current()) {
      ws.decisionPending = false;
      renderAnnotationFlow();
    }
  }
}

function updateAnnotationConfirmButton(unavailable = false) {
  const button = document.getElementById('annotation-btn-confirm-page');
  if (!button) return;
  const items = ANNOTATIONS_WS.page.items || [];
  const active = items.filter(item => item.status?.content !== 'disabled');
  if (!active.length) {
    button.disabled = true;
    button.textContent = '应用本页批注';
    return;
  }
  const allConfirmed = active.every(item => item.status?.content === 'confirmed'
    && item.status.temporal !== 'stale' && item.status.spatial !== 'stale' && !item.timing?.calibration_stale
    && !(item.inputs?.image_hash && ANNOTATIONS_WS.page.imageHash && item.inputs.image_hash !== ANNOTATIONS_WS.page.imageHash));
  const continueReview = ANNOTATIONS_WS.reviewContinue?.slideId === ANNOTATIONS_WS.page.slide_id;
  const reviewBlocked = active.filter(item => item.status?.content !== 'confirmed'
    && (item.status?.spatial === 'needs_review' || item.review_issues?.length));
  const hardBlocked = (window.AnnotationReview?.blockingItems?.()?.length || 0) > 0;
  const reviewsReady = !hardBlocked && (!reviewBlocked.length || window.AnnotationReview?.readyToConfirm?.() === true);
  button.disabled = Boolean(unavailable || ANNOTATIONS_WS.loading || ANNOTATIONS_WS.summaryUnavailable || ANNOTATIONS_WS.activeJob || ANNOTATIONS_WS.applying || ANNOTATIONS_WS.switchingPage || annotationPrerequisitesBlocked()
    || (window.AnnotationTimeline?.active() && !window.AnnotationTimeline.ready()) || (continueReview && !reviewsReady));
  button.textContent = ANNOTATIONS_WS.applying ? '正在应用…' :
    (continueReview && !allConfirmed ? (reviewsReady ? '确认本页并继续' : '请先逐处核对') :
      (allConfirmed && ANNOTATIONS_WS.summary?.settings?.enabled ? '重新应用本页' : '应用本页批注'));
}

function annotationTimelineErrorText(error) {
  const text = String(error || '');
  if (text === 'audio_timeline_missing') return '该页还没有音频时间轴';
  if (text === 'text_layout_missing') return '文字布局缺失,请重新识别文字';
  if (text.startsWith('unconfirmed:')) return '仍有未确认条目';
  return '构建失败';
}

function annotationApplyNotice(message) {
  const hint = document.getElementById('annotation-confirm-hint');
  if (hint) hint.textContent = message;
  showToast(message);
}

function confirmAnnotationReview(entries, serverCheck = false) {
  const pageItems = ANNOTATIONS_WS.page.items || [];
  const numbers = entries.map(entry => pageItems.findIndex(item => item.annotation_id === entry.annotation_id) + 1)
    .filter(Boolean);
  const scope = numbers.length ? `（第 ${numbers.slice(0, 5).join('、')}${numbers.length > 5 ? ' 等' : ''} 条）` : '';
  const stale = entries.some(item => item.review_issues?.some(issue => issue.code === 'stale_plan'));
  const why = stale ? '原建议的讲稿或提示词已变化，或无法核实版本。'
    : serverCheck ? '检测到新的复核项，请检查讲稿、AI 提示词版本及画面位置。'
    : '请核对数字、画面位置和起笔时间。';
  return showCustomConfirm('确认待核对的批注',
    `有 ${entries.length} 条批注需核对${scope}。${why}确认后，这些批注会按当前效果进入视频。`,
    null, null, {confirm: '已核对并应用', cancel: '返回检查'});
}

async function submitAnnotationConfirm(apply, acceptedReviewIds) {
  const {projectId, page, slideId, editGeneration, enableAfter, settingsRevision} = apply;
  const current = () => ANNOTATIONS_WS.projectId === projectId && ANNOTATIONS_WS.page === page
    && ANNOTATIONS_WS.applyToken === apply && !ANNOTATIONS_WS.switchingPage;
  const unedited = () => editGeneration === (ANNOTATIONS_WS.editGeneration || 0);
  if (!current() || !unedited()) return;
  let res;
  try {
    res = await API.post(
      `${annotationsApiBase(projectId)}/slides/${encodeURIComponent(slideId)}/confirm`,
      { expected_revision: page.revision, accepted_review: acceptedReviewIds,
        prepared_build_id: typeof ANNOTATION_PREVIEW !== 'undefined'
          && ANNOTATION_PREVIEW.prepared?.projectId === projectId
          && ANNOTATION_PREVIEW.prepared?.slideId === slideId
          && ANNOTATION_PREVIEW.prepared?.pageGeneration === ANNOTATIONS_WS.pageGeneration
          && ANNOTATION_PREVIEW.prepared?.revision === page.revision
          && !ANNOTATION_PREVIEW.prepared.result?.skipped_ai_drafts
          ? ANNOTATION_PREVIEW.prepared.result.build_id : undefined },
      { silent: true }
    );
  } catch (error) {
    if (!current()) return;
    const detail = error?.body?.detail;
    if (error?.status === 409 && detail?.code === 'stale_preview') {
      if (typeof ANNOTATION_PREVIEW !== 'undefined') ANNOTATION_PREVIEW.prepared = null;
      annotationApplyNotice('本页预览已过期，请重新预览或再次应用。');
      return;
    }
    if (error?.status === 409) {
      await selectAnnotationPage(ANNOTATIONS_WS.activeIndex).catch(() => {});
      if (ANNOTATIONS_WS.projectId === projectId && ANNOTATIONS_WS.page.slide_id === slideId)
        annotationApplyNotice('本页已在别处更新，请检查后再应用。');
      return;
    }
    if (error?.status === 422 && detail?.code === 'review_required'
      && Array.isArray(detail.items) && detail.items.length && !acceptedReviewIds.length) {
      const allow = await confirmAnnotationReview(detail.items, true);
      if (allow && current() && unedited())
        await submitAnnotationConfirm(apply, detail.items.map(entry => entry.annotation_id));
      return;
    }
    const reason = typeof annotationPrepareError === 'function' ? annotationPrepareError(error) : error?.message || '未知错误';
    if (error?.status === 422 && unedited() && Array.isArray(detail?.items)
      && detail.items.some(item => ['stale_target', 'anchor_quote_mismatch'].includes(item.reason))) {
      await selectAnnotationPage(ANNOTATIONS_WS.activeIndex).catch(() => {});
      if (ANNOTATIONS_WS.projectId !== projectId || ANNOTATIONS_WS.page.slide_id !== slideId
          || ANNOTATIONS_WS.applyToken !== apply) return;
    }
    annotationApplyNotice(`应用失败：${reason}`);
    return;
  }
  if (!current()) return;
  window.flushAnnotationEditorEdits?.();
  page.revision = res.revision;
  if (!unedited()) {
    annotationApplyNotice('确认期间标注已修改，请保存并重新预览确认。');
    return;
  }
  for (const item of page.items || []) {
    if (item.status?.content !== 'disabled') item.status = {...item.status, content: 'confirmed'};
  }
  // A failed page never turns the project switch on. If another window
  // changed the settings while this page built, do not override its choice.
  let enabled = true;
  if (enableAfter && res.timeline_built && res.confirmed > 0 && ANNOTATIONS_WS.summary?.settings?.enabled !== true) {
    enabled = settingsRevision === ANNOTATIONS_WS.settingsRevision
      && await setAnnotationsEnabled(true, {quiet: true});
  }
  if (!current()) return;
  await selectAnnotationPage(ANNOTATIONS_WS.activeIndex, { keepReviewContinue: true }).catch(() => {});
  await reloadAnnotationsSummary(true).catch(() => {});
  if (ANNOTATIONS_WS.projectId !== projectId || ANNOTATIONS_WS.page.slide_id !== slideId
      || ANNOTATIONS_WS.applyToken !== apply) return;
  // The page can render before the refreshed summary arrives. Redraw the current
  // review queue from that summary so a resolved page cannot linger on screen.
  renderAnnotationFlow();
  if (!enabled) {
    annotationApplyNotice('本页已确认，但未启用视频勾画。请检查项目开关后手动启用。');
  } else if (res.timeline_built) {
    resolveAppliedAnnotationBatchPage(apply, res);
    recordSubsequentAnnotationApplication(projectId, slideId, res);
    showToast(`已应用本页 ${res.confirmed} 条批注。`);
  } else if (res.timeline_error) {
    annotationApplyNotice(`已确认本页 ${res.confirmed} 条标注，时间轴暂未生成（${annotationTimelineErrorText(res.timeline_error)}）。`);
  } else {
    showToast(`已确认本页 ${res.confirmed} 条标注。`);
  }
  if (enabled && res.timeline_built) await continueAnnotationProjectReview(projectId, slideId);
}

async function confirmAnnotationPage() {
  if (ANNOTATIONS_WS.loading || ANNOTATIONS_WS.summaryUnavailable || ANNOTATIONS_WS.activeJob
    || ANNOTATIONS_WS.applying || ANNOTATIONS_WS.switchingPage || window.AnnotationTimeline?.canLeave() === false) return;
  if (window.annotationRepairPending?.()) {
    annotationApplyNotice('请先完成重画，或取消重画，再确认本页。');
    return;
  }
  const {projectId, page} = ANNOTATIONS_WS;
  const slideId = page.slide_id;
  if (!projectId || !slideId || annotationPrerequisitesBlocked()) return;
  const apply = {projectId, page, slideId, batch: ANNOTATIONS_WS.batch};
  ANNOTATIONS_WS.applyToken = apply;
  ANNOTATIONS_WS.applying = true;
  renderAnnotationActionButtons();
  const current = () => ANNOTATIONS_WS.projectId === projectId && ANNOTATIONS_WS.page === page
    && ANNOTATIONS_WS.applyToken === apply && !ANNOTATIONS_WS.switchingPage;
  const unedited = () => apply.editGeneration === (ANNOTATIONS_WS.editGeneration || 0);
  try {
    window.AnnotationTimeline?.pause();
    await flushAnnotationsSave().catch(() => {});
    if (!current()) return;
    if (ANNOTATIONS_WS.conflict || ANNOTATIONS_WS.failedOps.length || ANNOTATIONS_WS.pendingOps.length) {
      annotationApplyNotice('当前页还有未保存或未解决的编辑，请先处理保存状态再确认。');
      return;
    }
    const active = (page.items || []).filter(item => item.status?.content !== 'disabled');
    if (active.some(item => item.status?.spatial === 'stale'
      || (item.inputs?.image_hash && item.inputs.image_hash !== page.imageHash))) {
      annotationApplyNotice('画面已变化，请用「重新框选范围」或「重画笔迹」更新旧批注。');
      return;
    }
    if (annotationTriggerNeedsSelection(active)) return;
    if (!active.length) {
      annotationApplyNotice('当前页没有可确认的标注。');
      return;
    }
    apply.enableAfter = ANNOTATIONS_WS.summary?.settings?.enabled === false;
    apply.settingsRevision = ANNOTATIONS_WS.settingsRevision;
    apply.editGeneration = ANNOTATIONS_WS.editGeneration || 0;
    if (apply.enableAfter) {
      const allow = await showCustomConfirm('在视频中启用批注？',
        '本页批注成功应用后，才会启用视频勾画。其他页的草稿仍需分别检查。',
        null, null, {confirm:'启用并应用本页', cancel:'保留草稿'});
      if (!allow || !current() || !unedited()) return;
    }
    const reviewBlocked = active.filter(item => item.status?.content !== 'confirmed'
      && (item.status?.spatial === 'needs_review' || item.review_issues?.length));
    const accepted = new Set(window.AnnotationReview?.acceptedIds?.() || []);
    const unresolvedReview = reviewBlocked.filter(item => !accepted.has(item.annotation_id));
    if (unresolvedReview.length) {
      const reviewFlow = ANNOTATIONS_WS.reviewContinue?.slideId === slideId;
      if (reviewFlow) {
        annotationApplyNotice('请先逐处核对本页问题，再确认并继续。');
        return;
      }
      const allow = await confirmAnnotationReview(unresolvedReview);
      if (!allow || !current() || !unedited()) return;
    }
    await submitAnnotationConfirm(apply, reviewBlocked.map(item => item.annotation_id));
  } finally {
    if (ANNOTATIONS_WS.applyToken === apply) {
      ANNOTATIONS_WS.applyToken = null;
      ANNOTATIONS_WS.applying = false;
      renderAnnotationActionButtons();
    }
  }
}

function annotationTriggerMissing(item) {
  return item.status?.content !== 'disabled'
    && !item.anchor && item.status?.content !== 'confirmed'
    && !(item.timing?.trigger_mode === 'manual' && item.timing.time_reference === 'audio'
      && Number.isFinite(item.timing.manual_start_sec) && (item.timing.hold_mode === 'duration'
        || (item.timing.hold_mode === 'slide_end' && Number.isFinite(item.timing.manual_end_sec)
          && item.timing.manual_end_sec > item.timing.manual_start_sec)))
    && !(item.protection?.modified_fields || []).includes('timing');
}

function annotationTriggerNeedsSelection(items = ANNOTATIONS_WS.page.items || []) {
  if (!items.some(annotationTriggerMissing)) return false;
  const message = '请为未关联标注选择讲稿，或明确设置指定起笔时间后再预览确认。';
  const hint = document.getElementById('annotation-confirm-hint');
  if (hint) hint.textContent = message;
  showToast(message);
  return true;
}

function renderAnnotationPageLoadFailure() {
  if (typeof document.createElement !== 'function') return;
  const host = document.querySelector?.('#step-panel-10 .annotation-page-status');
  if (!host) return;
  const failure = ANNOTATIONS_WS.pageLoadFailure;
  let notice = document.getElementById('annotation-page-load-message');
  let retry = document.getElementById('annotation-page-load-retry');
  if (!failure) {
    notice?.remove();
    retry?.remove();
    return;
  }
  if (!notice) {
    notice = document.createElement('span');
    notice.id = 'annotation-page-load-message';
    notice.setAttribute('role', 'alert');
    host.append(notice);
  }
  if (!retry) {
    retry = document.createElement('button');
    retry.id = 'annotation-page-load-retry';
    retry.type = 'button';
    retry.className = 'secondary compact-action-btn';
    host.append(retry);
  }
  notice.textContent = failure.message;
  retry.textContent = `重试第 ${failure.number} 页`;
  retry.onclick = () => {
    const index = ANNOTATIONS_WS.slideIds.indexOf(failure.slideId);
    if (index >= 0) selectAnnotationPage(index);
    else loadStep10Data();
  };
}

async function selectAnnotationPage(index, { keepReviewContinue = false } = {}) {
  if (window.AnnotationTimeline?.canLeave() === false) return false;
  const ws = ANNOTATIONS_WS;
  const slideId = ws.slideIds[index];
  if (!slideId) return false;
  if (!keepReviewContinue && ws.reviewContinue && ws.reviewContinue.slideId !== slideId) {
    ws.reviewContinue = null;
  }
  // Only explicit transitions/reloads cancel the sync player, never an
  // overlay paint after a timing patch or its save response.
  window.stopAnnotationSyncPreview?.();
  const request = (ws.pageRequest || 0) + 1;
  ws.pageRequest = request;
  const scope = ws.scopeGeneration;
  const previous = ws.page;
  const owned = () => request === ws.pageRequest && scope === ws.scopeGeneration;
  ws.pageLoadFailure = null;
  renderAnnotationPageLoadFailure();
  ws.switchingPage = true;
  renderAnnotationActionButtons();
  window.AnnotationTimeline?.pause();
  const body = document.getElementById('annotation-workspace-body');
  if (body) body.inert = true;
  try { return await loadAnnotationPage(index, request); }
  catch {
    if (!owned()) return false;
    const current = ws.slideIds.indexOf(previous.slide_id);
    // A failure before publication preserves the whole original view. If a
    // renderer itself failed after publication, hide its partial view until retry.
    ws.pagePresentationBlocked = ws.page !== previous;
    const message = current >= 0 && !ws.pagePresentationBlocked
      ? `第 ${index + 1} 页加载失败，当前仍在第 ${current + 1} 页。`
      : `第 ${index + 1} 页加载失败，请重试。`;
    ws.pageLoadFailure = {slideId, number:index + 1, message};
    if (current < 0 || ws.pagePresentationBlocked) renderAnnotationMissingState(message);
    renderAnnotationPageLoadFailure();
    return false;
  } finally {
    if (owned()) {
      if (body) body.inert = false;
      ws.switchingPage = false;
      window.AnnotationTimeline?.render();
      renderAnnotationFlow();
    }
  }
}

async function loadAnnotationPage(index, request) {
  const ws = ANNOTATIONS_WS;
  const {projectId, scopeGeneration} = ws;
  const slideId = ws.slideIds[index];
  const previousSlideId = ws.page.slide_id;
  const owned = () => request === ws.pageRequest && projectId === ws.projectId
    && scopeGeneration === ws.scopeGeneration && ws.slideIds[index] === slideId;
  // Don't clear the active page's edits or change any of its visual state until
  // the target page's data has arrived and is still the newest request.
  await flushAnnotationsSave().catch(() => {});
  if (!owned() || !slideId || (window.AnnotationTimeline?.active() && window.AnnotationTimeline.hasUnsaved())) return false;
  const page = await API.get(`${annotationsApiBase(projectId)}/slides/${encodeURIComponent(slideId)}`, {silent:true});
  if (!owned()) return false;
  if (!page || (page.slide_id && page.slide_id !== slideId) || !Array.isArray(page.items)
      || (previousSlideId === slideId && page.revision < ws.page.revision)) throw new Error('批注页响应已过期');
  stashAnnotationDeferredDrafts();
  const leftovers = [...ws.pendingOps, ...ws.failedOps];
  if (ws.conflict && ws.conflict.projectId === projectId && ws.conflict.slideId === previousSlideId) {
    leftovers.push(...ws.conflict.operations);
  }
  stashAnnotationDraft(projectId, previousSlideId, leftovers);
  ws.pendingOps = [];
  ws.failedOps = [];
  ws.failedOpsMessage = '';
  ws.conflict = null;
  ws.pageGeneration++;
  ws.candidates = [];
  ws.candidateSelection = [];
  ws.candidateSelectionAnchor = null;
  ws.layoutRevision = 0;
  ws.pagePresentationBlocked = false;
  window.AnnotationTimeline?.dispose();
  window.resetAnnotationDrawing?.();
  ANNOTATIONS_WS.activeIndex = index;
  ANNOTATIONS_WS.selectedAnnotationId = null;
  ANNOTATIONS_WS.pendingNarrationAnchor = null;
  renderAnnotationSaveStatus('idle');
  ANNOTATIONS_WS.page = {
    slide_id: slideId,
    revision: page.revision || 0,
    items: page.items || [],
    narration: page.narration || { beats: [] },
    mask_groups: page.mask_groups || [],
    audio_locator: page.audio_locator || {},
    audio_hash: page.audio_hash ?? null,
    narration_cues: Array.isArray(page.narration_cues) ? page.narration_cues : [],
    audio_content_duration_sec: page.audio_content_duration_sec ?? null,
    slide_duration_sec: page.slide_duration_sec ?? null,
    audio_start_sec: Number.isFinite(page.audio_start_sec) ? page.audio_start_sec : 0,
    imageHash: page.image?.hash || null,
    aiSnapshot: page.ai_suggestion_snapshot || null,
    aiSnapshotRevision: page.revision || 0,
  };
  if (!ANNOTATIONS_WS.histories[slideId]) {
    ANNOTATIONS_WS.histories[slideId] = AnnotationsCore.createPageHistory();
  }
  // 恢复该页此前暂存的未保存操作,等待下次 flush
  const draftKey = annotationDraftKey(projectId, slideId);
  if (ANNOTATIONS_WS.draftOps[draftKey]?.length) {
    // 恢复的暂存批次视为一次有界重放:重放仍被拒时走 422 隔离,不无限循环
    const restored = ANNOTATIONS_WS.draftOps[draftKey].map(op => ({
      ...op,
      __conflictAttempt: Math.max(op.__conflictAttempt || 0, 1),
    }));
    ANNOTATIONS_WS.pendingOps.push(...restored);
    ANNOTATIONS_WS.page.items = AnnotationsCore.replayPendingOperations(ANNOTATIONS_WS.page.items, restored);
    delete ANNOTATIONS_WS.draftOps[draftKey];
    renderAnnotationSaveStatus('pending');
  }
  const deferred = ANNOTATIONS_WS.deferredDrafts[draftKey] || [];
  ANNOTATIONS_WS.page.items.push(...deferred.filter(item => !ANNOTATIONS_WS.page.items.some(entry => entry.annotation_id === item.annotation_id)));
  delete ANNOTATIONS_WS.deferredDrafts[draftKey];
  renderAnnotationWorkspace();
  renderAnnotationCandidates();
  // Candidate retrieval is optional. It owns a separate page generation guard,
  // so a slow image recognizer can neither hold up navigation nor paint stale results.
  loadAnnotationCandidates().catch(() => {});
  return true;
}

// ------------------------------------------------------------ 渲染

function renderAnnotationWorkspace() {
  renderAnnotationThumbnails();
  renderAnnotationMissingState();
  if (annotationPrerequisitesBlocked()) return;
  renderAnnotationNarration();
  renderAnnotationItems();
  renderAnnotationOverlay();
  renderAnnotationItemEditor();
}

function annotationPrerequisitesBlocked() {
  const page = ANNOTATIONS_WS.page;
  return ANNOTATIONS_WS.runtimeBlocked === true || ANNOTATIONS_WS.pagePresentationBlocked === true || !page.imageHash || !(page.narration?.beats?.length);
}

function renderAnnotationMissingState(errorMessage = '') {
  const missing = document.getElementById('annotation-missing-state');
  const body = document.getElementById('annotation-workspace-body');
  if (!missing || !body) return;
  const blocked = Boolean(errorMessage || annotationPrerequisitesBlocked());
  const plan = document.getElementById('annotation-btn-ai-plan');
  if (plan) {
    plan.dataset.pageBlocked = String(blocked);
    plan.title = blocked ? '请先解决当前页的问题，再使用 AI 勾画。' : '';
    if (blocked) plan.textContent = 'AI 勾画本页';
  }
  missing.style.display = blocked ? 'block' : 'none';
  body.style.display = blocked ? 'none' : 'block';
  renderAnnotationActionButtons();
  if (!blocked) return;
  const serviceError = errorMessage || (ANNOTATIONS_WS.runtimeBlocked
    ? '勾画服务版本未就绪。请重启应用服务，再重新检查。' : '');
  const noPages = !ANNOTATIONS_WS.slideIds.length;
  const noImage = !ANNOTATIONS_WS.page.imageHash;
  const noScript = !ANNOTATIONS_WS.page.narration?.beats?.length;
  const reason = document.getElementById('annotation-missing-reason');
  if (reason) reason.textContent = serviceError || (noPages ? '还没有分镜。请先完成第 2 步分镜规划。'
    : `当前页面缺少${[noImage && '图片', noScript && '讲稿'].filter(Boolean).join('和')}，补齐后即可编辑勾画。`);
  const images = document.getElementById('annotation-btn-goto-images');
  const narration = document.getElementById('annotation-btn-goto-narration');
  const retry = document.getElementById('annotation-btn-check-page');
  if (images) images.hidden = !!serviceError || noPages || !noImage;
  if (narration) narration.hidden = !!serviceError || noPages || !noScript;
  if (retry) {
    retry.hidden = !serviceError && !noPages;
    retry.textContent = serviceError ? '重新检查' : '去分镜规划';
    retry.onclick = serviceError ? () => loadStep10Data().catch(() => {}) : () => navigateToStepForReview(2);
  }
}

function renderAnnotationThumbnails() {
  const strip = document.getElementById('annotation-thumb-strip');
  if (!strip) return;
  const pagination = document.getElementById('annotation-pagination');
  if (pagination) {
    const total = ANNOTATIONS_WS.slideIds.length;
    const index = ANNOTATIONS_WS.activeIndex;
    pagination.hidden = !total;
    document.getElementById('annotation-page-position').textContent = total ? `第 ${index + 1} / ${total} 页` : '';
    for (const [id, target] of [['annotation-page-prev', index - 1], ['annotation-page-next', index + 1]]) {
      const arrow = document.getElementById(id);
      arrow.disabled = target < 0 || target >= total;
      arrow.onclick = () => {
        if (!ANNOTATIONS_WS.switchingPage) selectAnnotationPage(target).catch(() => showToast('页面加载失败，请重试。'));
      };
    }
  }
  const focused = strip.contains(document.activeElement) ? document.activeElement.dataset.slideId : null;
  const reveal = tab => {
    if (!tab) return;
    const item = tab.getBoundingClientRect(), bounds = strip.getBoundingClientRect();
    if (item.left < bounds.left) strip.scrollLeft += item.left - bounds.left;
    else if (item.right > bounds.right) strip.scrollLeft += item.right - bounds.right;
  };
  const moveFocus = tab => {
    if (!tab) return;
    const previous = strip.querySelector('[tabindex="0"]');
    if (previous && previous !== tab) previous.tabIndex = -1;
    tab.tabIndex = 0;
    tab.focus({preventScroll:true});
    reveal(tab);
  };
  strip.innerHTML = '';
  const summarySlides = new Map((ANNOTATIONS_WS.summary?.slides || []).map(row => [row.slide_id, row]));
  const blockingSlides = new Set(
    (ANNOTATIONS_WS.summary?.readiness?.blocking || [])
      .filter(issue => issue?.reason && issue.reason !== 'unconfirmed')
      .map(issue => issue.slide_id)
  );
  ANNOTATIONS_WS.slideIds.forEach((slideId, index) => {
    const item = document.createElement('button');
    item.type = 'button';
    item.className = `annotation-page-tab${index === ANNOTATIONS_WS.activeIndex ? ' active' : ''}`;
    item.dataset.slideId = slideId;
    item.tabIndex = index === ANNOTATIONS_WS.activeIndex ? 0 : -1;
    if (index === ANNOTATIONS_WS.activeIndex) item.setAttribute('aria-current', 'page');
    item.setAttribute('aria-label', `切换到第 ${index + 1} 页`);
    const row = summarySlides.get(slideId);
    const counts = row?.counts || {};
    const draft = Number(counts.draft || 0);
    const confirmed = Number(counts.confirmed || 0);
    const reviewCount = Number(counts.needs_review || 0);
    const activeTotal = draft + confirmed;
    const needsAttention = blockingSlides.has(slideId) || reviewCount > 0 || Boolean(row?.plan_review_issues?.length);
    const statusClass = needsAttention
      ? 'status-review'
      : draft > 0
        ? 'status-draft'
        : confirmed > 0
          ? 'status-confirmed'
          : 'status-empty';
    const badge = document.createElement('span');
    badge.className = `annotation-tab-badge ${statusClass}`;
    badge.setAttribute('aria-hidden', 'true');
    if (activeTotal > 0) badge.textContent = String(activeTotal);
    const label = document.createElement('span');
    label.className = 'page-label';
    label.textContent = `第 ${index + 1} 页`;
    item.title = needsAttention
      ? `第 ${index + 1} 页：有需核对项`
      : draft > 0
        ? `第 ${index + 1} 页：${draft} 处待应用`
        : confirmed > 0
          ? `第 ${index + 1} 页：${confirmed} 处已确认`
          : `第 ${index + 1} 页：暂无批注`;
    item.appendChild(badge);
    item.appendChild(label);
    item.addEventListener('click', () => {
      if (index !== ANNOTATIONS_WS.activeIndex) {
        selectAnnotationPage(index).catch(() => showToast('页面加载失败,请重试。'));
      }
    });
    item.addEventListener('keydown', event => {
      const last = strip.childElementCount - 1;
      const target = {Home:0, End:last, ArrowLeft:index-1, ArrowRight:index+1}[event.key];
      if (!Number.isInteger(target)) return;
      event.preventDefault();
      moveFocus(strip.children[Math.min(last, Math.max(0, target))]);
    });
    strip.appendChild(item);
  });
  const active = strip.querySelector('[aria-current="page"]') || strip.firstElementChild;
  if (focused) moveFocus(Array.from(strip.children).find(tab => tab.dataset.slideId === focused) || active);
  else {
    if (active) active.tabIndex = 0;
    reveal(active);
  }
}

function annotationNarrationBeatHtml(beat) {
  const spoken = String(beat.spoken_text || '');
  return `<div class="annotation-beat" data-beat-id="${escHtml(beat.beat_id || '')}" data-spoken="${escHtml(spoken)}">
    <div class="annotation-beat-text">${escHtml(spoken)}</div>
  </div>`;
}

function renderAnnotationNarration() {
  const container = document.getElementById('annotation-narration-beats');
  if (!container) return;
  const beats = ANNOTATIONS_WS.page.narration?.beats || [];
  container.innerHTML = beats.map(annotationNarrationBeatHtml).join('');
  container.querySelectorAll('.annotation-beat').forEach(node => {
    node.addEventListener('mouseup', handleAnnotationNarrationSelection);
  });
  const bind = document.createElement('button');
  bind.type = 'button';
  bind.className = 'secondary compact-action-btn';
  bind.textContent = '将所选讲稿关联到当前标注';
  bind.addEventListener('mousedown', event => event.preventDefault());
  bind.addEventListener('click', () => {
    const anchor = ANNOTATIONS_WS.pendingNarrationAnchor;
    if (!anchor) { showToast('请先选中当前页讲稿中的触发内容。'); return; }
    window.annotationNarrationAnchorPicked?.(anchor);
  });
  const actions = document.getElementById('annotation-narration-actions');
  if (actions) actions.replaceChildren(bind);
  else container.appendChild(bind);
  renderAnnotationNarrationHighlights();
}

function renderAnnotationNarrationHighlights() {
  const container = document.getElementById('annotation-narration-beats');
  if (!container) return;
  const beats = ANNOTATIONS_WS.page.narration?.beats || [];
  const items = ANNOTATIONS_WS.page.items || [];
  container.querySelectorAll('.annotation-beat').forEach(node => {
    const beat = beats.find(entry => entry.beat_id === node.dataset.beatId);
    if (!beat) return;
    const spoken = String(beat.spoken_text || '');
    const marks = [];
    for (let i = 0; i < spoken.length; i += 1) {
      marks.push(null);
    }
    items.forEach((item, itemIndex) => {
      const anchor = item.anchor;
      if (!anchor || anchor.beat_id !== beat.beat_id || item.status?.content === 'disabled'
        || item.status?.temporal === 'stale') return;
      const utf16Start = AnnotationsCore.codepointIndexToUtf16Index(spoken, anchor.range?.[0] ?? 0);
      const utf16End = AnnotationsCore.codepointIndexToUtf16Index(spoken, anchor.range?.[1] ?? 0);
      if (spoken.slice(utf16Start, utf16End) !== anchor.quote) return;
      for (let i = utf16Start; i < utf16End && i < marks.length; i += 1) {
        if (marks[i] === null || item.annotation_id === ANNOTATIONS_WS.selectedAnnotationId) marks[i] = itemIndex;
      }
    });
    let html = '';
    let index = 0;
    while (index < marks.length) {
      const owner = marks[index];
      if (owner === null) {
        let end = index;
        while (end < marks.length && marks[end] === null) end += 1;
        html += escHtml(spoken.slice(index, end));
        index = end;
      } else {
        let end = index;
        while (end < marks.length && marks[end] === owner) end += 1;
        const selected = ANNOTATIONS_WS.selectedAnnotationId === items[owner].annotation_id;
        const id = items[owner].annotation_id;
        const number = window.AnnotationReview?.numberFor(id);
        html += `<mark class="annotation-anchor-mark${selected ? ' selected' : ''}" data-owner="${escHtml(id)}"${number ? ` data-review-number="${escHtml(number)}"` : ''}>${escHtml(spoken.slice(index, end))}</mark>`;
        index = end;
      }
    }
    node.querySelector('.annotation-beat-text').innerHTML = html || '<span class="annotation-beat-empty">(空语块)</span>';
  });
  container.querySelectorAll('.annotation-anchor-mark').forEach(mark => {
    mark.addEventListener('click', () => {
      selectAnnotationItem(mark.dataset.owner);
    });
  });
}

function handleAnnotationNarrationSelection(event) {
  const selection = window.getSelection();
  const node = event.currentTarget;
  const spoken = node.dataset.spoken || '';
  if (!selection || !selection.rangeCount || !spoken) return;
  const text = selection.toString();
  if (!text.trim()) return;
  const range = selection.getRangeAt(0);
  const measure = document.createElement('span');
  const host = node.querySelector('.annotation-beat-text');
  if (!host || !host.contains(range.commonAncestorContainer)) return;
  measure.innerHTML = '&nbsp;';
  const probeStart = document.createRange();
  probeStart.selectNodeContents(host);
  probeStart.setEnd(range.startContainer, range.startOffset);
  const utf16Start = probeStart.toString().length;
  const utf16End = utf16Start + text.length;
  // 前端预校验锚点长度:契约 quote 上限 200 字符(UTF-16),超限选区
  // 直接拒绝,避免 422 隔离区堵塞本页自动保存。
  if (text.length > 200) {
    ANNOTATIONS_WS.pendingNarrationAnchor = null;
    showToast(`选中的讲稿片段过长（${text.length} 字，上限 200 字），请缩短后再关联。`, 5000);
    return;
  }
  const anchor = AnnotationsCore.buildAnchor(node.dataset.beatId, spoken, utf16Start, utf16End);
  // 暂存选区:先选旁白文字、再点文字候选时直接带上锚点
  ANNOTATIONS_WS.pendingNarrationAnchor = anchor;
  // 选择文字只准备锚点：显式点击绑定按钮或选择新的画面文字后才写入。
}

// A word click is navigation only. This explicit edit uses an authoritative
// beat/word pair from the currently loaded audio revision, never its display text.
function annotationRebindToWord(word, cue) {
  const page = ANNOTATIONS_WS.page;
  const timeline = window.AnnotationTimeline;
  if (ANNOTATIONS_WS.switchingPage || ANNOTATIONS_WS.applying || page.clockStale || timeline?.canLeave() === false
    || window.annotationRepairPending?.() || !page.narration_cues?.includes(cue)
    || !cue?.words?.includes(word)) return false;
  const item = annotationSelectedItem();
  if (!item || item.status?.content === 'disabled' || item.__deferredAdd) return false;
  const spoken = page.narration?.beats?.find(beat => beat.beat_id === cue.beat_id)?.spoken_text;
  const [start, end] = word.range || [];
  const count = typeof spoken === 'string' ? Array.from(spoken).length : 0;
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end <= start || end > count
    || !Number.isFinite(word.start_sec) || !Number.isFinite(word.end_sec) || word.start_sec < 0
    || word.end_sec <= word.start_sec) return false;
  const anchor = AnnotationsCore.buildAnchor(cue.beat_id, spoken,
    AnnotationsCore.codepointIndexToUtf16Index(spoken, start),
    AnnotationsCore.codepointIndexToUtf16Index(spoken, end));
  if (!anchor?.quote || anchor.quote !== word.text || anchor.quote.length > 200) return false;
  const time = { ...item.timing };
  const draw = Number(time.draw_duration_sec || .6);
  const hold = time.hold_mode === 'duration' ? Number(time.hold_duration_sec || 0) : .2;
  const exit = time.hold_mode === 'duration' ? Number(time.exit_duration_sec || 0) : 0;
  const finish = word.start_sec + Number(page.audio_start_sec || 0) + draw + hold + exit;
  if (Number.isFinite(page.slide_duration_sec) && finish > page.slide_duration_sec + 1e-6) {
    timeline?.error?.('这个词太靠近页尾，来不及画完并显示。请选择更早的词，或缩短绘制时间。');
    return false;
  }
  timeline?.pause();
  window.flushAnnotationEditorEdits?.();
  pushAnnotationHistory();
  time.trigger_mode = 'anchor_start';
  time.offset_sec = 0;
  delete time.manual_start_sec;
  delete time.manual_end_sec;
  delete time.time_reference;
  delete time.calibration_stale;
  // The readable words and the renderer share the verified alignment index.
  // Cache this exact selection locally so the clip moves immediately; the
  // server independently validates the anchor during the usual save/build.
  const editedCues = page.editedWordCues || (page.editedWordCues = new Map());
  editedCues.set(annotationCueKey(anchor), {...anchor, start: word.start_sec, end: word.end_sec});
  queueAnnotationItemPatch(item.annotation_id, {anchor, timing: time});
  ANNOTATIONS_WS.pendingNarrationAnchor = null;
  renderAnnotationItemEditor();
  timeline?.seek?.(word.start_sec);
  return true;
}
window.annotationRebindToWord = annotationRebindToWord;

function annotationStatusChips(item) {
  const labels = AnnotationsCore.STATUS_LABELS;
  const chips = [`<span class="annotation-chip content-${escHtml(item.status?.content || 'draft')}">${escHtml(labels.content[item.status?.content] || '待确认')}</span>`];
  if (item.status?.spatial && item.status.spatial !== 'valid') chips.push(`<span class="annotation-chip spatial-${escHtml(item.status.spatial)}">${item.status.spatial === 'stale' ? '位置需更新' : '检查勾画范围'}</span>`);
  const temporal = {awaiting_audio: '语音待定位', sentence_fallback: '按整句起笔', failed: '语音定位失败', stale: '起笔时间需更新'};
  if (temporal[item.status?.temporal] && !(item.timing?.trigger_mode === 'manual' && item.status.temporal === 'awaiting_audio')) chips.push(`<span class="annotation-chip temporal-${escHtml(item.status.temporal)}">${temporal[item.status.temporal]}</span>`);
  return chips.join('');
}

function annotationReviewIssueLabel(code) {
  const labels = {
    quote_mismatch: '讲稿引文不匹配', unknown_beat: '未找到对应讲稿', unknown_token: '未找到画面文字',
    ambiguous_anchor: '讲稿有重复内容，无法定位起笔时间', ambiguous_target: '画面有重复内容，无法确定位置',
    invalid_occurrence: '重复词序号无效', target_text_not_found: '未匹配到画面文字',
    stale_plan: '上次建议已失效，请重新生成', page_item_limit: '本页勾画已达上限',
    discontinuous_target: '目标文字不连续', cross_mask_group_target: '目标跨越多个区域',
    title_target_for_body_beat: '正文误选了标题', future_mask_group_target: '目标尚未出现',
    limit_exceeded: '建议数量已按当前密度限制',
    missing_inputs: '缺少图片或讲稿', no_text_layout: '尚未识别画面文字',
    ocr_failed: '文字识别未完成', manual_draft: '有手工修改待确认',
    unconfirmed: '有勾画尚未确认', auto_pending: 'AI 正在处理',
    auto_not_completed: 'AI 处理尚未完成', review_required: '需要人工核对',
  };
  return labels[code] || '本页需要检查';
}

// The summary deliberately contains page-level counts instead of every mark.
// Keep one actionable row per page, merge all causes into it, and fetch/select
// the exact mark only after the user explicitly asks to open that page.
function annotationProjectReviewEntries() {
  const summary = ANNOTATIONS_WS.summary;
  const slides = Array.isArray(summary?.slides) ? summary.slides : [];
  const positions = new Map(slides.map((slide, index) => [slide.slide_id, index]));
  const batchable = new Set(annotationBatchCandidates(summary).map(row => row.slide_id));
  const excluded = ANNOTATIONS_WS.batchReview;
  const entries = new Map();
  if (excluded?.project === ANNOTATIONS_WS.projectId) {
    for (const row of slides) {
      if (excluded.pages.get(row.slide_id) === row.revision) {
        batchable.delete(row.slide_id);
        entries.set(row.slide_id, {slideId:row.slide_id,index:positions.get(row.slide_id),
          annotationId:'',reasons:new Set(['请单独核对并应用']),blocking:true});
      }
    }
  }
  const ensure = slideId => {
    if (!slideId || !positions.has(slideId)) return null;
    if (!entries.has(slideId)) entries.set(slideId, {
      slideId, index: positions.get(slideId), annotationId: '', reasons: new Set(), blocking: false,
    });
    return entries.get(slideId);
  };
  for (const issue of summary?.readiness?.blocking || []) {
    if (issue?.reason === 'unconfirmed' && batchable.has(issue.slide_id)) continue;
    const entry = ensure(issue?.slide_id);
    if (!entry) continue;
    entry.blocking = true;
    if (!entry.annotationId && issue.annotation_id) entry.annotationId = issue.annotation_id;
    entry.reasons.add(annotationReviewIssueLabel(issue.reason));
  }
  for (const slide of slides) {
    const entry = ensure(slide.slide_id);
    if (!entry) continue;
    const count = Number(slide.counts?.needs_review || 0);
    if (count > 0) entry.reasons.add(`本页有 ${count} 处需要核对`);
    for (const code of slide.plan_review_issues || []) entry.reasons.add(annotationReviewIssueLabel(code));
    if (!entry.blocking && !entry.reasons.size) entries.delete(slide.slide_id);
  }
  return [...entries.values()].filter(entry => entry.reasons.size).sort((left, right) =>
    Number(right.blocking) - Number(left.blocking) || left.index - right.index);
}

function annotationFocusReviewItem(annotationId = '') {
  const active = (ANNOTATIONS_WS.page.items || []).filter(item => item.status?.content !== 'disabled');
  const requested = active.find(item => item.annotation_id === annotationId);
  const fallback = active.find(item => window.AnnotationReview?.reasonsFor?.(item)?.length);
  const item = requested || fallback;
  if (item) selectAnnotationItem(item.annotation_id);
  return Boolean(item);
}

async function openAnnotationProjectReview(entry, {continueReview = true} = {}) {
  if (!entry || ANNOTATIONS_WS.switchingPage || ANNOTATIONS_WS.loading || ANNOTATIONS_WS.runtimeBlocked) return;
  const index = ANNOTATIONS_WS.slideIds.indexOf(entry.slideId);
  if (index < 0) return;
  ANNOTATIONS_WS.reviewJump = {slideId: entry.slideId, annotationId: entry.annotationId || ''};
  ANNOTATIONS_WS.reviewContinue = continueReview ? {projectId: ANNOTATIONS_WS.projectId, slideId: entry.slideId} : null;
  if (ANNOTATIONS_WS.page.slide_id !== entry.slideId) await selectAnnotationPage(index, { keepReviewContinue: continueReview });
  if (ANNOTATIONS_WS.page.slide_id !== entry.slideId) return;
  const jump = ANNOTATIONS_WS.reviewJump;
  ANNOTATIONS_WS.reviewJump = null;
  if (!annotationFocusReviewItem(jump?.annotationId) && continueReview && !annotationPrerequisitesBlocked()) {
    showToast('已打开本页，请选择需要调整的勾画。');
  }
}

async function continueAnnotationProjectReview(projectId, completedSlideId) {
  const intent = ANNOTATIONS_WS.reviewContinue;
  if (!intent || intent.projectId !== projectId || intent.slideId !== completedSlideId) return false;
  const next = annotationProjectReviewEntries().find(entry => entry.slideId !== completedSlideId);
  if (!next) { ANNOTATIONS_WS.reviewContinue = null; return false; }
  await openAnnotationProjectReview(next, {continueReview: true});
  return true;
}

function renderAnnotationProjectReview() {
  // Node-level workflow tests provide a deliberately tiny DOM. The production
  // panel is built only where DOM creation is available.
  if (typeof document.createElement !== 'function') return;
  const review = document.getElementById('annotation-review');
  if (!review?.parentNode) return;
  const existing = document.getElementById('annotation-project-review');
  const entries = annotationProjectReviewEntries();
  if (!entries.length) {
    existing?.remove();
    return;
  }
  const panel = existing || document.createElement('section');
  panel.id = 'annotation-project-review';
  panel.className = 'annotation-project-review';
  panel.replaceChildren();
  const header = document.createElement('div');
  header.className = 'annotation-inspector-header';
  const title = document.createElement('h3');
  title.className = 'annotation-section-title';
  title.textContent = '需要处理';
  const count = document.createElement('small');
  count.className = 'annotation-result-count';
  count.textContent = `${entries.length} 页`;
  header.append(title, count);
  const list = document.createElement('div');
  list.className = 'annotation-review-list';
  list.setAttribute('role', 'group');
  list.setAttribute('aria-label', '跨页勾画检查');
  for (const entry of entries) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'annotation-review-row secondary compact-action-btn';
    const detail = [...entry.reasons].join('；');
    const number = document.createElement('span');
    number.className = 'annotation-review-number';
    number.textContent = String(entry.index + 1).padStart(2, '0');
    const text = document.createElement('span');
    text.className = 'annotation-review-title';
    text.textContent = detail;
    button.append(number, text);
    button.title = `第 ${entry.index + 1} 页：${detail}`;
    button.setAttribute('aria-label', `打开第 ${entry.index + 1} 页，${detail}`);
    button.addEventListener('click', () => openAnnotationProjectReview(entry));
    list.append(button);
  }
  panel.append(header, list);
  if (!existing) {
    const rail = document.querySelector?.('#annotation-workspace-body .annotation-review-column');
    const inspector = review.closest?.('.annotation-inspector');
    if (rail) rail.insertBefore(panel, rail.firstElementChild);
    else inspector?.parentNode?.insertBefore(panel, inspector);
  }
  window.AnnotationTimeline?.layoutInspector?.();
}

function annotationJobBusy(task) {
  return Boolean(ANNOTATIONS_WS.activeJob || (task && ['queued', 'running'].includes(task.status)));
}

function renderAnnotationActionButtons(task) {
  const ws = ANNOTATIONS_WS;
  const busy = annotationJobBusy(task);
  const unavailable = Boolean(busy || ws.loading || ws.switchingPage || ws.applying || ws.decisionPending
    || ws.settingsPending || ws.runtimeBlocked || ws.summaryUnavailable);
  const all = document.getElementById('annotation-btn-ai-all');
  const plan = document.getElementById('annotation-btn-ai-plan');
  const toggle = document.getElementById('annotation-enabled-toggle');
  const emphasis = document.getElementById('annotation-ai-emphasis');
  if (all) all.disabled = unavailable || !ws.slideIds.length;
  if (plan) plan.disabled = unavailable || annotationPrerequisitesBlocked();
  if (toggle) {
    toggle.disabled = unavailable || !ws.summary;
    updateAnnotationDecisionButton(unavailable);
  }
  if (emphasis && emphasis.disabled !== (unavailable || !ws.summary)) {
    emphasis.disabled = unavailable || !ws.summary;
    window.refreshPptSelectMenus?.();
  }
  const ready = document.getElementById('annotation-apply-ready');
  if (ready) {
    const candidates = annotationBatchCandidates(ws.summary);
    ready.hidden = !candidates.length;
    ready.disabled = unavailable || !candidates.length || ANNOTATION_APPLY_RESULTS.get(ws.projectId)?.refreshBlocked === true;
    ready.onclick = () => applyReadyAnnotationPages();
  }
  const applyAllReady = document.getElementById('annotation-btn-apply-all-ready');
  if (applyAllReady) {
    const allReady = annotationReadyApplyCandidates(ws.summary);
    applyAllReady.hidden = !allReady.length;
    applyAllReady.textContent = allReady.length ? `应用全部就绪页 (${allReady.length})` : '应用全部就绪页';
    applyAllReady.disabled = unavailable || !allReady.length || ANNOTATION_APPLY_RESULTS.get(ws.projectId)?.refreshBlocked === true;
  }
  updateAnnotationConfirmButton(unavailable);
}

function renderAnnotationFlow(task) {
  renderAnnotationActionButtons(task);
  renderAnnotationBatchApplication();
  const items = (ANNOTATIONS_WS.page.items || []).filter(item => item.status?.content !== 'disabled');
  const invalid = items.filter(item => item.status?.temporal === 'stale' || item.status?.spatial === 'stale'
    || item.timing?.calibration_stale || (item.inputs?.image_hash && ANNOTATIONS_WS.page.imageHash
      && item.inputs.image_hash !== ANNOTATIONS_WS.page.imageHash));
  const confirmed = items.filter(item => item.status?.content === 'confirmed' && !invalid.includes(item)).length;
  const busy = annotationJobBusy(task);
  const phase = busy || !items.length ? 1 : confirmed === items.length ? 3 : 2;
  document.querySelectorAll('[data-annotation-phase]').forEach(node => {
    const step = Number(node.dataset.annotationPhase);
    node.classList.toggle('is-current', step === phase);
    node.classList.toggle('is-complete', step < phase || (step === 3 && items.length > 0 && confirmed === items.length));
    if (step === phase) node.setAttribute('aria-current', 'step'); else node.removeAttribute('aria-current');
  });
  const readiness = ANNOTATIONS_WS.summary?.readiness;
  const slideId = ANNOTATIONS_WS.page.slide_id;
  const blocked = readiness?.blocking?.find(row => row.slide_id === slideId);
  const scope = readiness?.auto_scope?.find(row => row.slide_id === slideId);
  const pending = blocked?.reason === 'auto_pending';
  const summarySlide = ANNOTATIONS_WS.summary?.slides?.find(row => row.slide_id === slideId);
  const revision = ANNOTATIONS_WS.page.revision;
  const sameRevision = !summarySlide || summarySlide.revision === revision;
  const skipped = sameRevision ? readiness?.skipped_by_slide?.[slideId] || 0 : 0;
  // Rejected suggestions have no ink. They are distinct from editable draft marks.
  const reasons = (ANNOTATIONS_WS.page.aiSnapshotRevision === revision
    && ANNOTATIONS_WS.page.aiSnapshot?.review_issues)
    || (sameRevision && summarySlide?.plan_review_issues);
  const explanation = Array.isArray(reasons) && reasons.length
    ? [...new Set(reasons.map(annotationReviewIssueLabel))].slice(0, 2).join('、')
    : '';
  const noMarks = scope?.state === 'empty' && !blocked;
  const emptyText = pending ? 'AI 处理中' : blocked ? '本页待处理'
    : explanation ? 'AI 建议待核对' : noMarks ? '本页无需勾画' : '尚未添加';
  const count = document.getElementById('annotation-result-count');
  if (count) count.textContent = items.length ? `${items.length} 处勾画 · ${confirmed}/${items.length} 已确认` : emptyText;
  const hint = document.getElementById('annotation-next-action');
  const recovery = {missing_inputs: '先补齐本页图片和讲稿，再用 AI 勾画本页。',
    no_text_layout: '请重新识别本页文字，再继续勾画。',
    ocr_failed: '请检查本页图片和识别服务，再用 AI 勾画本页。',
    manual_draft: '手工修改已保留，请核对后应用本页批注。',
    unconfirmed: '请核对标注位置和出现时间，再应用本页批注。'};
  if (hint) hint.textContent = busy || pending ? '正在处理本页批注。' : blocked
    ? recovery[blocked.reason] || '请检查本页后重试，已确认的页面会保留。'
    : items.length ? '' : '还没有批注。可用 AI 勾画全部，或先试画本页。';
  const confirmHint = document.getElementById('annotation-confirm-hint');
  if (confirmHint) {
    const enabled = ANNOTATIONS_WS.summary?.settings?.enabled === true;
    const status = invalid.length ? `有 ${invalid.length} 笔需重新核对，不能沿用旧批注。`
      : !items.length ? '有批注后再应用本页。' : confirmed === items.length
        ? (enabled ? '本页批注已应用。' : '本页已确认。')
        : skipped ? `预览和导出仅采用已确认批注，跳过 ${skipped} 条 AI 草稿。` : '草稿不会自动加入视频。';
    const omission = explanation && !busy && !pending ? `有 AI 建议未采用（${explanation}），请核对并按需补画。` : '';
    const gate = sameRevision && blocked && !pending && !busy ? '请先处理本页批注，再生成 MP4。' : '';
    const videoStatus = enabled ? '' : ANNOTATIONS_WS.summary?.settings?.decision === 'no_annotations'
      ? '本项目不使用勾画，已有草稿已保留。' : '视频中尚未启用批注。';
    confirmHint.textContent = omission + (omission && !items.length ? '' : status) + videoStatus + gate;
  }
  const generate = document.getElementById('annotation-btn-ai-plan');
  if (generate) {
    generate.dataset.hasItems = String(items.length > 0);
    generate.textContent = items.length ? 'AI 补画本页' : 'AI 勾画本页';
  }
  const preview = document.getElementById('annotation-btn-preview');
  if (preview) {
    preview.textContent = !skipped && confirmed < items.length ? '核对草稿' : '同步预览';
    preview.classList.toggle('annotation-recommended-action', !busy && items.length > 0 && confirmed < items.length);
  }
  const feedback = document.getElementById('annotation-stage-feedback');
  if (feedback) {
    feedback.hidden = !busy;
    const operation = ANNOTATIONS_WS.activeJob?.operation;
    feedback.textContent = busy ? (task?.label || ({detect_text: '正在识别画面文字', plan: '正在选择重点并生成勾画', align: '正在匹配语音与起笔时间'}[operation] || '正在处理勾画')) : '';
  }
  renderAnnotationProjectReview();
}

function renderAnnotationItems() {
  if (typeof renderAnnotationRange === 'function') renderAnnotationRange();
  const container = document.getElementById('annotation-items');
  if (!container) return;
  const items = ANNOTATIONS_WS.page.items || [];
  renderAnnotationFlow();
  if (!items.length) {
    container.innerHTML = '<div class="annotation-items-empty">在下方音频轨道拖选一段时间，再到画面上勾画。</div>';
    updateAnnotationConfirmButton();
    window.AnnotationReview?.render();
    return;
  }
  container.innerHTML = items.map((item, index) => {
    const selected = item.annotation_id === ANNOTATIONS_WS.selectedAnnotationId;
    const timing = item.timing || {};
    const start = Number(timing.manual_start_sec || 0);
    const end = start + Number(timing.draw_duration_sec || 0) + Number(timing.hold_duration_sec || 0);
    const quote = item.anchor?.quote || (timing.trigger_mode !== 'manual' ? '尚未绑定触发词' : Number.isFinite(timing.manual_end_sec)
      ? `${start.toFixed(2)}–${timing.manual_end_sec.toFixed(2)} 秒 · 到页尾`
      : timing.hold_mode === 'duration'
      ? `${start.toFixed(2)} – ${end.toFixed(2)} 秒` : `${start.toFixed(2)} 秒起笔`);
    const lockBadge = item.protection?.locked ? '<span class="annotation-chip locked">🔒 已锁定</span>' : '';
    const disabledBadge = item.status?.content === 'disabled' ? '<span class="annotation-chip disabled-chip">已禁用</span>' : '';
    const reason = item.recommendation?.reason
      ? `<div class="annotation-recommendation">AI 建议：${escHtml(item.recommendation.reason)}</div>`
      : '';
    return `<div class="annotation-card${selected ? ' selected' : ''}${item.status?.content === 'disabled' ? ' is-disabled' : ''}"
        data-annotation-id="${escHtml(item.annotation_id)}" tabindex="0" role="button">
      <div class="annotation-card-title">${escHtml(window.AnnotationReview?.numberFor(item.annotation_id) || String(index + 1).padStart(2, '0'))} · ${escHtml(AnnotationsCore.STATUS_LABELS.styleType[item.style?.type] || '勾画')}${lockBadge}${disabledBadge}</div>
      <div class="annotation-card-quote">"${escHtml(quote)}"</div>
      ${reason}
      <div class="annotation-card-status">${annotationStatusChips(item)}</div>
    </div>`;
  }).join('');
  container.querySelectorAll('.annotation-card').forEach(card => {
    card.addEventListener('click', () => selectAnnotationItem(card.dataset.annotationId));
    card.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        selectAnnotationItem(card.dataset.annotationId);
      }
    });
  });
  updateAnnotationConfirmButton();
  window.AnnotationReview?.render();
}

function selectAnnotationItem(annotationId) {
  if (window.AnnotationTimeline?.canLeave() === false) return;
  if (annotationId !== ANNOTATIONS_WS.selectedAnnotationId) window.cancelAnnotationRepair?.();
  // Revisiting the current number is a seek, not a request to close its pen group.
  if (annotationId !== ANNOTATIONS_WS.selectedAnnotationId || !window.annotationFreehandGroupActive?.()) {
    window.setAnnotationDrawMode?.(null);
  }
  window.AnnotationTimeline?.clearDraft();
  window.flushAnnotationEditorEdits?.();
  ANNOTATIONS_WS.selectedAnnotationId = annotationId;
  renderAnnotationItems();
  renderAnnotationOverlay();
  renderAnnotationNarrationHighlights();
  renderAnnotationItemEditor();
  if (typeof window.annotationSelectionChanged === 'function') {
    window.annotationSelectionChanged(annotationId);
  }
  window.AnnotationReview?.onSelect(annotationId);
}

function renderAnnotationSaveStatus(mode, message = '') {
  const node = document.getElementById('annotation-save-status');
  if (!node) return;
  const map = {
    idle: '',
    pending: '待保存…',
    saving: '保存中…',
    saved: '草稿已保存',
    conflict: '版本冲突,待处理',
    invalid: '内容被拒绝,待修改',
    error: '保存失败,待重试',
  };
  node.dataset.state = mode;
  node.textContent = message || map[mode] || '';
  node.style.display = mode === 'idle' ? 'none' : 'inline-block';
  const actions = {
    conflict: ['载入并重试', resolveAnnotationConflict],
    invalid: ['重试修改', retryAnnotationFailedOps],
    error: ['重试保存', flushAnnotationsSave],
  };
  const retry = actions[mode];
  node.onclick = null;
  node.title = '';
  if (!retry) return;
  // A real button exposes the recovery action to keyboards without making the
  // status container an interactive element containing other buttons.
  const addButton = (label, action, className) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = className + ' compact-action-btn';
    button.textContent = label;
    button.onclick = () => action().catch(() => {});
    node.appendChild(button);
    return button;
  };
  addButton(retry[0], retry[1], 'secondary annotation-save-retry');
  if (mode === 'invalid') {
    addButton('丢弃被拒修改', discardAnnotationFailedOps, 'danger annotation-failed-discard')
      .title = '丢弃被拒绝的修改，恢复其余编辑的自动保存';
  }
}

// ------------------------------------------------------------ 设置开关

async function setAnnotationsEnabled(enabled, {quiet = false} = {}) {
  const projectId = ANNOTATIONS_WS.projectId;
  if (!projectId) return false;
  try {
    const res = await API.put(`${annotationsApiBase(projectId)}/settings`, {
      expected_revision: ANNOTATIONS_WS.settingsRevision,
      enabled: enabled === true,
      decision: enabled ? 'none' : 'no_annotations',
    }, { silent: true });
    if (ANNOTATIONS_WS.projectId !== projectId) return false;
    ANNOTATIONS_WS.settingsRevision = res.revision;
    if (ANNOTATIONS_WS.summary?.settings) {
      ANNOTATIONS_WS.summary.settings.enabled = res.enabled;
      ANNOTATIONS_WS.summary.settings.decision = res.decision;
      ANNOTATIONS_WS.summary.settings.revision = res.revision;
    }
    const toggle = document.getElementById('annotation-enabled-toggle');
    if (toggle) toggle.checked = res.enabled;
    await reloadAnnotationsSummary(true).catch(() => {});
    if (ANNOTATIONS_WS.projectId !== projectId) return false;
    updateAnnotationDecisionButton();
    refreshAnnotationsStepFlag();
    renderAnnotationFlow();
    updateAnnotationConfirmButton();
    if (!quiet) showToast(enabled ? '已在视频中启用勾画;导出前需逐页确认标注。' : '已关闭视频勾画;草稿会保留。');
    return res.enabled === enabled;
  } catch (error) {
    if (ANNOTATIONS_WS.projectId !== projectId) return false;
    const failure = AnnotationsCore.classifyPatchFailure(error.status, error.body);
    if (failure.kind === 'revision_conflict') {
      showToast('设置已被其他窗口修改,正在重新加载。');
      await reloadAnnotationsSummary();
    } else {
      showToast(`设置保存失败：${failure.message}`);
    }
    const enabledToggle = document.getElementById('annotation-enabled-toggle');
    if (enabledToggle) enabledToggle.checked = ANNOTATIONS_WS.summary?.settings?.enabled === true;
    return false;
  }
}

async function setAnnotationEmphasis(emphasis) {
  if (!['weak', 'moderate', 'strong'].includes(emphasis)) return;
  const projectId = ANNOTATIONS_WS.projectId;
  const ws = ANNOTATIONS_WS;
  const scope = ws.scopeGeneration;
  if (!projectId || ws.settingsPending || ws.loading || ws.applying || ws.activeJob) return;
  const current = () => ws.projectId === projectId && ws.scopeGeneration === scope;
  const settings = ws.summary?.settings || {};
  const defaults = { ...(settings.defaults || {}), emphasis };
  ws.settingsPending = true;
  renderAnnotationActionButtons();
  try {
    const res = await API.put(`${annotationsApiBase(projectId)}/settings`, {
      expected_revision: ws.settingsRevision,
      enabled: settings.enabled === true,
      defaults,
    }, { silent: true });
    if (!current()) return;
    ws.settingsRevision = res.revision;
    if (ws.summary) {
      ws.summary.settings = {
        ...settings,
        revision: res.revision,
        enabled: res.enabled,
        decision: res.decision ?? settings.decision ?? 'none',
        defaults: res.defaults || defaults,
      };
    }
    showToast(`AI 重点密度已设为${{ weak: '少量', moderate: '标准', strong: '较多' }[emphasis]}。`);
  } catch (error) {
    if (!current()) return;
    showToast(`AI 重点密度保存失败：${error.message || '未知错误'}`);
    await reloadAnnotationsSummary(true).catch(() => {});
  } finally {
    if (current()) {
      ws.settingsPending = false;
      renderAnnotationFlow();
    }
  }
}

// ------------------------------------------------------------ 显式桥接

window.loadStep10Data = loadStep10Data;
window.getAnnotationHandoffTarget = getAnnotationHandoffTarget;
window.resetAnnotationsProjectState = resetAnnotationsProjectState;
window.flushAnnotationsSave = flushAnnotationsSave;
window.queueAnnotationSave = queueAnnotationSave;
window.reloadAnnotationsSummary = reloadAnnotationsSummary;
window.setAnnotationsEnabled = setAnnotationsEnabled;
window.setAnnotationEmphasis = setAnnotationEmphasis;
window.selectAnnotationPage = selectAnnotationPage;
window.selectAnnotationItem = selectAnnotationItem;
window.refreshAnnotationModuleState = refreshAnnotationModuleState;
window.requestAnnotationDecision = requestAnnotationDecision;
window.confirmAnnotationPage = confirmAnnotationPage;
window.resolveAnnotationConflict = resolveAnnotationConflict;
window.retryAnnotationFailedOps = retryAnnotationFailedOps;
window.discardAnnotationFailedOps = discardAnnotationFailedOps;
window.ANNOTATIONS_WS = ANNOTATIONS_WS;

// ------------------------------------------------------------ W3: 文字候选与 AI 规划

ANNOTATIONS_WS.jobTimer = null;
ANNOTATIONS_WS.candidates = [];

function stopAnnotationJobPolling() {
  ANNOTATIONS_WS.jobPollingGeneration = (ANNOTATIONS_WS.jobPollingGeneration || 0) + 1;
  clearTimeout(ANNOTATIONS_WS.jobTimer);
  ANNOTATIONS_WS.jobTimer = null;
}

// 重置项目状态时一并停止任务轮询(挂在既有复位函数之后)
const _resetAnnotationsBase = resetAnnotationsProjectState;
resetAnnotationsProjectState = function () {
  stopAnnotationJobPolling();
  ANNOTATIONS_WS.candidates = [];
  ANNOTATIONS_WS.candidateSelection = [];
  ANNOTATIONS_WS.candidateSelectionAnchor = null;
  ANNOTATIONS_WS.candidateMulti = false;
  ANNOTATIONS_WS.activeJob = null;
  ANNOTATIONS_WS.batch = null;
  renderAnnotationBatchDetails(null);
  const status = document.getElementById('annotation-job-status');
  if (status) status.style.display = 'none';
  const cancelButton = document.getElementById('annotation-btn-cancel-job');
  if (cancelButton) cancelButton.hidden = true;
  _resetAnnotationsBase();
};

window.resetAnnotationsProjectState = resetAnnotationsProjectState;

const ANNOTATION_JOB_LABELS = {detect_text: '文字识别', plan: 'AI 生成重点', align: '音频文字定位', auto: 'AI 勾画'};

async function submitAnnotationJob(operation, options = {}) {
  const {projectId, page} = ANNOTATIONS_WS;
  const batch = options.batch;
  if (!projectId || (batch && batch !== ANNOTATIONS_WS.batch)) return;
  if (ANNOTATIONS_WS.activeJob) {
    showToast('已有勾画任务在执行，请等待完成后再提交。');
    return;
  }
  const slideIds = options.slideIds || [page.slide_id];
  if (!slideIds.length || !slideIds.every(Boolean)) return;
  const slideId = page.slide_id;
  const request = {projectId, slideId, slideIds, operation, batch, startedAt: Date.now()};
  ANNOTATIONS_WS.activeJob = request;
  const current = () => ANNOTATIONS_WS.projectId === projectId && ANNOTATIONS_WS.activeJob === request;
  const fail = message => {
    if (!current()) return;
    ANNOTATIONS_WS.activeJob = null;
    if (batch) {
      for (const row of batch.pages) if (row.next && !row.error) row.error = message;
      finishAnnotationBatch(batch);
    } else renderAnnotationJobProgress(operation, '', 'error', 0, message);
  };
  // Only a user action may flush the editor. Later stages must not finish a
  // stroke or save an unrelated page that the user opened in the meantime.
  if (!batch || (options.start && batch.pages.some(row => row.id === slideId && row.next && !row.error))) {
    try { await flushAnnotationsSave(); } catch (error) {
      fail(`请先保存编辑：${error.message}`);
      return;
    }
    if (!current()) return;
    if (ANNOTATIONS_WS.page === page
        && (ANNOTATIONS_WS.failedOps.length || ANNOTATIONS_WS.conflict || ANNOTATIONS_WS.pendingOps.length)) {
      fail('请先处理未保存的修改，再重试。');
      return;
    }
  }
  const body = {
    operation, slide_ids: slideIds,
    request_key: `${operation}-${projectId}-${slideIds[0]}-${Date.now()}-${ANNOTATIONS_WS.jobPollingGeneration || 0}`,
  };
  const locatorTarget = operation === 'align' ? annotationLocatorTarget() : null;
  renderAnnotationJobProgress(operation, '', 'queued', 0);
  let res;
  try {
    res = await API.post(`${annotationsApiBase(projectId)}/jobs`, body, { silent: true });
    if (!res?.job_id) throw new Error('未收到任务编号');
  } catch (error) {
    fail(error.message || '提交失败');
    return;
  }
  if (!current()) return;
  request.jobId = res.job_id;
  renderAnnotationJobProgress(operation, res.job_id, 'queued', 0);
  pollAnnotationJob(res.job_id, operation, projectId, slideId, locatorTarget);
}

// 任务结束不代表各页已完成。优先读业务结果，兼容没有 outcome 的旧任务。
function annotationJobSlideFailure(job) {
  const pages = Array.isArray(job?.page_outcomes) ? job.page_outcomes : [];
  const pending = pages.filter(page => page.reason !== 'completed');
  if (pending.length) {
    const reason = ({review_required: '请核对候选勾画后确认', missing_inputs: '页面缺少图片或讲稿',
      stale_input: '输入已更新，请重试', not_run: '该页尚未执行'})[pending[0].reason] || '请检查未完成页面';
    return `${pending.length}/${pages.length} 页未完成：${reason}`;
  }
  const slides = Array.isArray(job?.result?.slides) ? job.result.slides : [];
  const failed = slides.filter(entry => ['failed', 'stale_input', 'skipped'].includes(entry?.status));
  if (!failed.length) return '';
  const first = failed[0];
  const error = first.status === 'stale_input' ? '输入已更新，请重试'
    : first.status === 'skipped' ? '页面缺少当前任务所需素材' : String(first.error || '未知错误');
  return failed.length === slides.length ? error : `${failed.length}/${slides.length} 页未完成：${error}`;
}

function annotationLocatorTarget() {
  const {page, pageGeneration, editGeneration} = ANNOTATIONS_WS;
  return {page, pageGeneration, editGeneration, revision: page.revision};
}

// 定位写入独立的字词时间文件，不会触发批注保存。只刷新时间索引，
// 不替换页面、音频播放器、选区或正在编辑的笔迹。
async function refreshAnnotationLocator(target, current, projectId, slideId) {
  const {page, pageGeneration, editGeneration, revision} = target;
  const samePage = () => current() && !ANNOTATIONS_WS.switchingPage
    && ANNOTATIONS_WS.pageGeneration === pageGeneration
    && ANNOTATIONS_WS.page === page && page.slide_id === slideId;
  const edited = () => ANNOTATIONS_WS.editGeneration !== editGeneration || page.revision !== revision;
  const changed = '批注已更新，请保存后重新打开本页查看定位。';
  const failed = '音频已定位，批注轨刷新失败，请重新打开本页。';
  if (!samePage()) return '';
  if (edited()) return changed;
  try {
    const result = await API.get(`${annotationsApiBase(projectId)}/slides/${encodeURIComponent(slideId)}`, {silent: true});
    if (!samePage()) return '';
    if (edited() || result?.revision !== revision || result?.slide_id !== slideId) return changed;
    if ((result.narration?.hash ?? null) !== (page.narration?.hash ?? null)
      || (result.audio_hash ?? null) !== (page.audio_hash ?? null)) {
      page.clockStale = true;
      page.audio_locator = {};
      page.narration_cues = [];
      page.editedWordCues?.clear();
      window.AnnotationReview?.render();
      if (window.AnnotationTimeline?.active()) window.AnnotationTimeline.render();
      return '旁白或讲稿已更新，请保存后重新打开本页，再调整时间。';
    }
    if (!result.audio_locator || typeof result.audio_locator !== 'object' || Array.isArray(result.audio_locator)) return failed;
    page.audio_locator = result.audio_locator;
    page.editedWordCues?.clear();
    page.narration_cues = Array.isArray(result.narration_cues) ? result.narration_cues : [];
    window.AnnotationReview?.render();
    if (window.AnnotationTimeline?.active()) window.AnnotationTimeline.render();
    return '';
  } catch {
    return samePage() ? failed : '';
  }
}

// A batch owns a snapshot of page IDs; the visible page only determines which
// newly published suggestions to paint. Never reload the whole editor on a job.
async function refreshPlannedAnnotations(projectId, current) {
  const {page, pageGeneration, editGeneration, revision} = annotationLocatorTarget();
  const same = () => current() && ANNOTATIONS_WS.page === page
    && ANNOTATIONS_WS.pageGeneration === pageGeneration && !ANNOTATIONS_WS.switchingPage;
  const editing = () => ANNOTATIONS_WS.editGeneration !== editGeneration || revision !== page.revision
    || ANNOTATIONS_WS.pendingOps.length || ANNOTATIONS_WS.failedOps.length || ANNOTATIONS_WS.conflict
    || ANNOTATIONS_WS.saveInFlight || page.items.some(item => item.__deferredAdd)
    || window.hasAnnotationEditorEdits?.() || (typeof ANNOTATIONS_ED !== 'undefined' && ANNOTATIONS_ED.regionStart)
    || window.AnnotationTimeline?.hasUnsaved?.();
  const deferred = '有本地编辑，保存后重新打开本页查看 AI 结果。';
  if (!same()) return '';
  if (editing()) return deferred;
  try {
    const result = await API.get(`${annotationsApiBase(projectId)}/slides/${encodeURIComponent(page.slide_id)}`, {silent: true});
    if (!same()) return '';
    if (editing()) return deferred;
    if (result.slide_id !== page.slide_id || !Array.isArray(result.items) || !(result.revision >= revision)
        || (result.image?.hash ?? null) !== (page.imageHash ?? null)
        || (result.narration?.hash ?? null) !== (page.narration?.hash ?? null)
        || (result.audio_hash ?? null) !== (page.audio_hash ?? null)) return '页面内容已变化，请重新打开本页。';
    page.items = result.items;
    page.revision = result.revision;
    page.aiSnapshot = result.ai_suggestion_snapshot || null;
    page.aiSnapshotRevision = result.revision;
    page.audio_locator = result.audio_locator || {};
    renderAnnotationItems();
    renderAnnotationOverlay();
    return '';
  } catch {
    return same() ? 'AI 结果已生成，本页刷新失败，请重新打开。' : '';
  }
}

// Reconcile a one-click run without switching pages, resetting history or
// flushing edits. The page fetch has a second generation and dirty-state gate.
async function refreshAutomaticAnnotationPage(status) {
  const ws = ANNOTATIONS_WS;
  const {projectId, page, scopeGeneration} = ws;
  const current = () => ws.projectId === projectId && ws.page === page && ws.scopeGeneration === scopeGeneration
    && !ws.activeJob && !ws.applying && !ws.loading && !ws.switchingPage;
  if (!projectId || !page.slide_id || !current() || (status?.project_id && status.project_id !== projectId)) return;
  await reloadAnnotationsSummary(true);
  if (!current()) return;
  const server = ws.summary?.slides?.find(row => row.slide_id === page.slide_id);
  let notice = '';
  const reviewChanged = server?.revision === page.revision
    && JSON.stringify(server?.plan_review_issues || []) !== JSON.stringify(page.aiSnapshot?.review_issues || []);
  if (server && (server.revision > page.revision || reviewChanged)) {
    notice = await refreshPlannedAnnotations(projectId, current);
    if (!current()) return;
    if (!notice) {
      window.AnnotationTimeline?.render();
      window.AnnotationReview?.render();
      updateAnnotationConfirmButton();
    }
  }
  renderAnnotationFlow();
  const hint = document.getElementById('annotation-next-action');
  if (hint && notice) hint.textContent = notice;
}
window.refreshAutomaticAnnotationPage = refreshAutomaticAnnotationPage;

function pollAnnotationJob(jobId, operation, projectId, slideId, locatorTarget = annotationLocatorTarget()) {
  stopAnnotationJobPolling();
  const generation = ANNOTATIONS_WS.jobPollingGeneration;
  const request = ANNOTATIONS_WS.activeJob;
  const batch = request?.batch;
  const scope = request?.slideIds || [slideId];
  let failures = 0;
  const current = () => ANNOTATIONS_WS.projectId === projectId && generation === ANNOTATIONS_WS.jobPollingGeneration
    && ANNOTATIONS_WS.activeJob === request;
  const tick = async () => {
    if (!current()) return;
    let job;
    try {
      job = await API.get(`${annotationsApiBase(projectId)}/jobs/${encodeURIComponent(jobId)}`, { silent: true });
    } catch (error) {
      if (!current()) return;
      if ([401, 403, 404].includes(error.status)) {
        job = {status: 'error', error: error.message || '无法读取任务'};
      } else {
        failures += 1;
        renderAnnotationJobProgress(operation, jobId, 'running', 0, '连接中断，正在重新获取进度');
        ANNOTATIONS_WS.jobTimer = setTimeout(tick, Math.min(10000, 1200 * 2 ** Math.min(failures, 3)));
        return;
      }
    }
    if (!current()) return;
    failures = 0;
    if (['queued', 'running'].includes(job.status)) {
      renderAnnotationJobProgress(operation, jobId, job.status, job.progress, job.error);
      ANNOTATIONS_WS.jobTimer = setTimeout(tick, 1200);
      return;
    }

    let notice = '';
    const slides = Array.isArray(job.result?.slides) ? job.result.slides : [];
    const visible = ANNOTATIONS_WS.page.slide_id;
    const row = slides.find(entry => entry?.slide_id === visible);
    if (batch && job.status !== 'cancelled') recordAnnotationBatch(batch, request, job);
    if (operation === 'plan') {
      // Even cancellation can leave already published pages in the store.
      const visibleChanged = scope.includes(visible) && (row?.added > 0 || row?.needs_review
        || ANNOTATIONS_WS.page.aiSnapshot?.review_issues?.length
        || job.review_slide_ids?.includes(visible) || job.status === 'cancelled');
      [, notice] = await Promise.all([reloadAnnotationsSummary(true).catch(() => {}),
        visibleChanged ? refreshPlannedAnnotations(projectId, current) : '']);
    } else if (job.status === 'succeeded' && operation === 'detect_text') {
      if (!batch || (scope.includes(visible) && ['detected', 'cached'].includes(row?.status)
          && !ANNOTATIONS_WS.candidateSelection?.length)) await loadAnnotationCandidates();
    } else if (job.status === 'succeeded' && operation === 'align') {
      const target = batch && locatorTarget.page !== ANNOTATIONS_WS.page ? annotationLocatorTarget() : locatorTarget;
      if (row?.status === 'aligned' && (batch ? scope.includes(visible) : slideId === visible)) {
        notice = await refreshAnnotationLocator(target, current, projectId, visible);
      }
      const failure = annotationJobSlideFailure(job);
      if (!batch && failure) notice = `音频定位未全部完成：${failure}。可人工试听校准。`;
    }
    if (!current()) return;
    ANNOTATIONS_WS.activeJob = null;
    if (batch) {
      if (notice) batch.notice = notice;
      if (request.cancelRequested || job.status === 'cancelled') {
        finishAnnotationBatch(batch, true);
        return;
      }
      if (job.status === 'error' || job.status === 'interrupted') {
        for (const page of batch.pages) if (page.next && !page.error) page.error = job.error || '任务已中断';
      }
      await advanceAnnotationBatch(batch);
      return;
    }
    if (operation === 'plan' && job.status === 'succeeded') {
      const failure = annotationJobSlideFailure(job);
      if (failure) notice = [notice, failure].filter(Boolean).join(' · ');
    }
    if (operation === 'detect_text' && job.status === 'succeeded') {
      const failure = annotationJobSlideFailure(job);
      if (failure) notice = `文字识别未完成：${failure}`;
      showToast(notice || '文字识别完成，可点选候选生成文字标注。');
    }
    renderAnnotationJobProgress(operation, jobId, job.status, job.progress, job.error, notice);
  };
  ANNOTATIONS_WS.jobTimer = setTimeout(tick, 800);
}

async function cancelCurrentAnnotationJob() {
  const job = ANNOTATIONS_WS.activeJob;
  if (!job?.jobId || job.cancelRequested) return;
  job.cancelRequested = true;
  renderAnnotationJobProgress(job.operation, job.jobId, 'running', 0);
  try {
    await API.post(`${annotationsApiBase(job.projectId)}/jobs/${encodeURIComponent(job.jobId)}/cancel`, {}, { silent: true });
  } catch (error) {
    if (ANNOTATIONS_WS.activeJob !== job) return;
    job.cancelRequested = false;
    renderAnnotationJobProgress(job.operation, job.jobId, 'running', 0, '取消未送达，可重试');
    showToast(`取消请求失败：${error.message}`);
  }
}

function renderAnnotationJobProgress(operation, jobId, status, progress, error, notice = '', completion = '') {
  const node = document.getElementById('annotation-job-status');
  if (!node) return;
  const label = ANNOTATION_JOB_LABELS[operation];
  const terminal = ['succeeded', 'failed', 'error', 'cancelled', 'interrupted'].includes(status);
  const cancel = document.getElementById('annotation-btn-cancel-job');
  if (cancel) {
    cancel.hidden = terminal;
    cancel.disabled = !ANNOTATIONS_WS.activeJob?.jobId || Boolean(ANNOTATIONS_WS.activeJob?.cancelRequested);
    cancel.textContent = ANNOTATIONS_WS.activeJob?.cancelRequested ? '正在取消…' : '取消任务';
    cancel.onclick = () => cancelCurrentAnnotationJob();
  }
  renderAnnotationFlow({status, label: status === 'queued' ? `${label}排队中` : `${label}中`});
  if (status === 'succeeded') {
    node.style.display = 'inline-flex';
    node.dataset.state = notice ? 'error' : 'saved';
    setUiTaskState(node, notice ? 'error' : 'done', notice || completion || `${label}完成`);
    return;
  }
  node.style.display = 'inline-flex';
  if (status === 'cancelled' || status === 'interrupted') {
    node.dataset.state = 'idle';
    setUiTaskState(node, 'idle', status === 'cancelled' ? `${label}已取消` : `${label}已中断，请重试`);
    renderAnnotationFlow();
    return;
  }
  if (status === 'failed' || status === 'error') {
    node.dataset.state = 'error';
    setUiTaskState(node, 'error', `${label}失败:${error || '请重试'}`);
    return;
  }
  node.dataset.state = 'saving';
  const elapsed = Math.max(0, Math.floor((Date.now() - (ANNOTATIONS_WS.activeJob?.startedAt || Date.now())) / 1000));
  const detail = ANNOTATIONS_WS.activeJob?.cancelRequested ? '正在取消，将在当前请求结束后停止' : error || `已用时 ${elapsed} 秒`;
  const batch = ANNOTATIONS_WS.activeJob?.batch;
  const count = batch?.pages.filter(row => row.error).length || 0;
  const suffix = count ? ` · ${count} 页未完成` : '';
  setUiTaskState(node, status === 'queued' ? 'queued' : 'running', `${label}${status === 'queued' ? '排队中' : '进行中'} · ${detail}${suffix}`);
}

async function loadAnnotationCandidates() {
  const projectId = ANNOTATIONS_WS.projectId;
  const slideId = ANNOTATIONS_WS.page.slide_id;
  const generation = ANNOTATIONS_WS.pageGeneration;
  if (!projectId || !slideId) return;
  try {
    const res = await API.get(`${annotationsApiBase(projectId)}/slides/${encodeURIComponent(slideId)}/text-layout`, { silent: true });
    // 响应返回时已切页/切项目:丢弃过期候选,防止 A 页几何落进 B 页(R4-005)
    if (ANNOTATIONS_WS.projectId !== projectId
      || generation !== ANNOTATIONS_WS.pageGeneration
      || ANNOTATIONS_WS.page.slide_id !== slideId) {
      return;
    }
    ANNOTATIONS_WS.candidates = res.candidates || [];
    ANNOTATIONS_WS.candidateSelection = [];
    ANNOTATIONS_WS.candidateSelectionAnchor = null;
    ANNOTATIONS_WS.layoutRevision = res.layout_revision || 0;
  } catch (error) {
    if (ANNOTATIONS_WS.projectId !== projectId
      || generation !== ANNOTATIONS_WS.pageGeneration
      || ANNOTATIONS_WS.page.slide_id !== slideId) {
      return;
    }
    ANNOTATIONS_WS.candidates = [];
  }
  renderAnnotationCandidates();
}

function renderAnnotationCandidates() {
  const container = document.getElementById('annotation-candidates');
  if (!container) return;
  const candidates = ANNOTATIONS_WS.candidates || [];
  if (!candidates.length) {
    container.innerHTML = '<div class="annotation-items-empty">尚未识别文字。点击"识别文字"后可点选候选。</div>';
    return;
  }
  const selected = new Set(ANNOTATIONS_WS.candidateSelection || []);
  container.innerHTML = `<div class="annotation-candidate-actions"><button type="button" id="annotation-candidate-multi" class="secondary compact-action-btn" aria-pressed="${Boolean(ANNOTATIONS_WS.candidateMulti)}">${ANNOTATIONS_WS.candidateMulti ? '退出多字选择' : '选择多个字'}</button>${ANNOTATIONS_WS.candidateMulti ? `<button type="button" id="annotation-candidate-add" class="secondary compact-action-btn" ${selected.size ? '' : 'disabled'}>合并添加（${selected.size}）</button><span>点选文字；Shift 点击可连续选择</span>` : ''}</div>` + candidates.map(candidate => {
    const granularityTag = candidate.granularity === 'line' ? '<span class="annotation-chip">整行</span>' : '';
    return `<button type="button" class="annotation-candidate${selected.has(candidate.token_id) ? ' is-selected' : ''}" aria-pressed="${selected.has(candidate.token_id)}" data-token-id="${escHtml(candidate.token_id)}" title="${escHtml(candidate.text)}">
      <span class="annotation-candidate-text">${escHtml(candidate.text)}</span>${granularityTag}
    </button>`;
  }).join('');
  container.querySelectorAll('.annotation-candidate').forEach(node => {
    node.addEventListener('click', event => {
      if (!ANNOTATIONS_WS.candidateMulti) return addAnnotationFromCandidate(node.dataset.tokenId);
      selectAnnotationCandidate(node.dataset.tokenId, event.shiftKey);
      renderAnnotationCandidates();
    });
  });
  container.querySelector('#annotation-candidate-multi')?.addEventListener('click', () => {
    ANNOTATIONS_WS.candidateMulti = !ANNOTATIONS_WS.candidateMulti;
    ANNOTATIONS_WS.candidateSelection = [];
    renderAnnotationCandidates();
  });
  container.querySelector('#annotation-candidate-add')?.addEventListener('click', () => {
    addAnnotationFromCandidate(ANNOTATIONS_WS.candidateSelection || []);
    ANNOTATIONS_WS.candidateSelection = [];
    renderAnnotationCandidates();
  });
}

function selectAnnotationCandidate(tokenId, range) {
  const candidates = ANNOTATIONS_WS.candidates || [];
  const selected = new Set(ANNOTATIONS_WS.candidateSelection || []);
  const last = candidates.findIndex(item => item.token_id === ANNOTATIONS_WS.candidateSelectionAnchor);
  const index = candidates.findIndex(item => item.token_id === tokenId);
  if (range && last >= 0 && index >= 0) {
    candidates.slice(Math.min(last, index), Math.max(last, index) + 1).forEach(item => selected.add(item.token_id));
  } else if (selected.has(tokenId)) selected.delete(tokenId);
  else selected.add(tokenId);
  ANNOTATIONS_WS.candidateSelection = candidates.filter(item => selected.has(item.token_id)).map(item => item.token_id);
  ANNOTATIONS_WS.candidateSelectionAnchor = tokenId;
}

function addAnnotationFromCandidate(tokenId) {
  const ids = new Set(Array.isArray(tokenId) ? tokenId : [tokenId]);
  const chosen = (ANNOTATIONS_WS.candidates || []).filter(entry => ids.has(entry.token_id));
  const candidate = chosen[0];
  if (!candidate) return;
  const defaults = ANNOTATIONS_WS.summary?.settings?.defaults || {};
  const polygons = chosen.map(entry => entry.polygon);
  const quote = chosen.map(entry => entry.text).join('');
  if (quote.length > 200) { showToast('所选文字超过 200 字，请缩短后再添加。'); return; }
  if (polygons.some(polygon => !polygon || polygon.length !== 4)) {
    showToast('该候选缺少有效几何,请重新识别文字。');
    return;
  }
  // 工具栏"新标注样式"对文字候选同样生效
  const styleType = document.getElementById('annotation-new-style')?.value || defaults.type || 'ellipse';
  const anchor = ANNOTATIONS_WS.pendingNarrationAnchor || null;
  const timing = {
    trigger_mode: anchor ? 'anchor_start' : 'manual',
    offset_sec: 0,
    draw_duration_sec: Number(defaults.draw_duration_sec || 0.6),
    hold_mode: defaults.hold_mode || 'slide_end',
    exit_duration_sec: defaults.exit_duration_sec != null ? Number(defaults.exit_duration_sec) : 0,
  };
  if (!anchor) {
    timing.manual_start_sec = 0;
  }
  pushAnnotationHistory();
  const item = {
    target: {
      kind: 'text',
      layout_revision: ANNOTATIONS_WS.layoutRevision || 1,
      token_ids: chosen.map(entry => entry.token_id),
      polygons,
      quote,
      granularity: chosen.length > 1 ? 'word' : candidate.granularity || 'char',
      mask_group_ids: [],
    },
    anchor,
    style: {
      type: styleType,
      color: document.getElementById('annotation-new-style')?.value === 'highlighter' ? '#F6CE46' : defaults.color || '#F46A38',
      opacity: document.getElementById('annotation-new-style')?.value === 'highlighter' ? 0.28 : Number(defaults.opacity ?? 0.85),
      width: Number(defaults.width || 5),
      padding: Number(defaults.padding ?? 8),
      seed: Math.floor(Math.random() * 2147483647),
    },
    timing,
  };
  const localId = nextLocalAnnotationId();
  const stored = { ...item, annotation_id: localId };
  if (!anchor) {
    // 服务端要求文字目标必须带讲稿锚点:先建本地草稿,选中短语后随 add 提交
    stored.__deferredAdd = true;
  }
  ANNOTATIONS_WS.page.items.push(stored);
  if (!stored.__deferredAdd) {
    // add 操作携带 local id(→ __local_id),保存前合并才能接住后续 update/delete
    queueAnnotationSave(AnnotationsCore.buildAddOperation(stored));
  }
  renderAnnotationItems();
  renderAnnotationOverlay();
  selectAnnotationItem(localId);
  showToast(anchor
    ? '已添加文字标注并关联讲稿。'
    : '已添加文字标注;到讲稿中选中短语完成关联后自动保存。');
}

window.submitAnnotationJob = submitAnnotationJob;
window.loadAnnotationCandidates = loadAnnotationCandidates;

// Each row retains its last unsuccessful stage. A locator retry must not
// re-plan already added suggestions, and a valid sibling is never retried.
function recordAnnotationBatch(batch, request, job) {
  const results = new Map((Array.isArray(job.result?.slides) ? job.result.slides : []).map(r => [r?.slide_id, r]));
  const reviews = new Set(Array.isArray(job.review_slide_ids) ? job.review_slide_ids : []);
  const blocked = new Set(Array.isArray(job.blocked_slide_ids) ? job.blocked_slide_ids : []);
  const details = job.error_detail?.items;
  const errors = new Map((Array.isArray(details) ? details : []).map(r => [r?.slide_id, r?.reason]));
  for (const row of batch.pages) {
    if (!request.slideIds.includes(row.id)) continue;
    const result = results.get(row.id);
    row.blocked = blocked.has(row.id) || Boolean(result?.missing?.length);
    const status = job.status === 'succeeded' ? result?.status : null;
    if (row.next === 'detect_text' && ['detected', 'cached'].includes(status)) {
      row.next = 'plan';
    } else if (row.next === 'plan' && status === 'planned' && Number.isInteger(result.added) && result.added >= 0) {
      row.added = result.added;
      if (reviews.has(row.id) || result.needs_review || result.review_issues?.length) {
        const reasons = {quote_mismatch: '引用文字与讲稿不符', unknown_beat: '找不到对应语句',
          ambiguous_target: '画面上有多处相同文字，请确认位置', invalid_occurrence: '指定的文字序号不存在，请确认位置',
          ambiguous_anchor: '讲稿中有多处相同文字，请确认起笔时间',
          unknown_token: '找不到画面文字', page_item_limit: '已达到本页批注上限'};
        row.review = reasons[result.review_issues?.[0]] || (row.added
          ? '部分建议需要核对，请在本页确认' : '没有可直接应用的建议，请手动核对');
      }
      // Keep the useful timing data, but never plan this page again on a sibling's retry.
      row.next = row.added ? 'align' : null;
    } else if (row.next === 'align' && status === 'aligned') {
      row.next = null;
    } else {
      const reason = errors.get(row.id) || result?.reason || status;
      row.repeatOcr = row.next === 'plan' && ['stale_input', 'no_text_layout'].includes(reason);
      row.error = ({stale_input: '输入已更新，请重试', missing_inputs: '缺少图片或讲稿',
        no_text_layout: '缺少文字识别结果', skipped: '缺少所需素材', interrupted: '任务已中断'})[reason]
        || errors.get(row.id) || result?.error || job.error || (result ? '未完成，请重试' : '未返回该页结果');
    }
  }
}

function annotationBatchLine(row) {
  const result = row.applied ? '已人工应用'
    : row.blocked ? `需补充素材：${row.error}`
    : row.next === 'align' && row.error === 'alignment_worker_unavailable' ? '自动定位不可用，请试听后手动起笔'
    : row.error ? `${ANNOTATION_JOB_LABELS[row.next]}失败：${row.error}`
    : row.next ? `等待${ANNOTATION_JOB_LABELS[row.next]}` : row.review ? `待核对：${row.review}` : row.added ? `新增 ${row.added} 处，已定位` : '无新增，保留已有编辑';
  return `第 ${row.number} 页 · ${result}`;
}

// A user-confirmed, freshly built timeline resolves this page only. Do not
// rewrite server job history, hide unrelated failures or replay AI over it.
function resolveAppliedAnnotationBatchPage({batch, projectId, slideId}, result) {
  const ws = ANNOTATIONS_WS;
  if (!batch || batch !== ws.batch || projectId !== ws.projectId || batch.cancelled || ws.activeJob
      || !result.timeline_built || !(result.confirmed > 0) || ws.page.slide_id !== slideId
      || ws.page.revision !== result.revision || !ws.summary?.settings?.enabled) return;
  const current = ws.summary.slides?.find(slide => slide.slide_id === slideId);
  const blocking = ws.summary.readiness?.blocking;
  if (current?.revision !== result.revision || !Array.isArray(blocking)
      || blocking.some(issue => issue.slide_id === slideId) || current.plan_review_issues?.length) return;
  const row = batch.pages.find(page => page.id === slideId);
  if (!row || !(row.review || row.error)) return;
  Object.assign(row, {applied: true, next: null, error: '', review: '', blocked: false});
  finishAnnotationBatch(batch);
}

function renderAnnotationBatchDetails(batch, finished = false) {
  const details = document.getElementById('annotation-batch-details');
  const list = document.getElementById('annotation-batch-pages');
  const retry = document.getElementById('annotation-btn-retry-job');
  const hasFailures = batch?.pages.some(row => row.error);
  if (details) {
    details.hidden = !batch || (!hasFailures && !batch.pages.some(row => row.review) && batch.pages.length === 1);
    if (!batch) details.open = false;
  }
  if (list) list.textContent = batch ? batch.pages.map(annotationBatchLine).join('\n') : '';
  if (retry) {
    retry.hidden = !finished || !batch?.pages.some(row => row.error && !row.blocked);
    retry.onclick = retry.hidden ? null : () => {
      if (ANNOTATIONS_WS.activeJob || batch !== ANNOTATIONS_WS.batch || batch.projectId !== ANNOTATIONS_WS.projectId) return;
      for (const row of batch.pages) {
        if (!row.error || row.blocked) continue;
        if (row.repeatOcr) row.next = 'detect_text';
        row.error = '';
        row.repeatOcr = false;
      }
      batch.notice = '';
      return advanceAnnotationBatch(batch, true);
    };
  }
}

function finishAnnotationBatch(batch, cancelled = false) {
  if (batch !== ANNOTATIONS_WS.batch || batch.projectId !== ANNOTATIONS_WS.projectId) return;
  if (cancelled) {
    batch.cancelled = true;
    renderAnnotationBatchDetails(null);
    renderAnnotationJobProgress('auto', '', 'cancelled', 0);
    return;
  }
  const failed = batch.pages.filter(row => row.error);
  const review = batch.pages.filter(row => !row.error && row.review);
  const manual = batch.pages.filter(row => row.applied).length;
  const empty = batch.pages.filter(row => !row.applied && !row.next && !row.added && !row.review && !row.error).length;
  const done = batch.pages.length - failed.length - review.length;
  const summary = [`${manual ? '' : 'AI '}勾画完成 ${done}/${batch.pages.length} 页`,
    manual ? `已人工应用 ${manual} 页` : '', empty ? `${empty} 页无新增` : '',
    failed.length > 1 ? `${failed.length} 页未完成` : '',
    failed.length ? annotationBatchLine(failed[0]) : '',
    review.length > 1 ? `${review.length} 页待核对` : '',
    review.length ? annotationBatchLine(review[0]) : '', batch.notice].filter(Boolean).join(' · ');
  renderAnnotationBatchDetails(batch, true);
  renderAnnotationJobProgress('auto', '', 'succeeded', 100, '', failed.length || review.length || batch.notice ? summary : '', summary);
}

async function advanceAnnotationBatch(batch, start = false) {
  if (batch !== ANNOTATIONS_WS.batch || batch.projectId !== ANNOTATIONS_WS.projectId) return;
  renderAnnotationBatchDetails(batch);
  for (const operation of ['detect_text', 'plan', 'align']) {
    // The service accepts at most 40 pages in a job.
    const slideIds = batch.pages.filter(row => row.next === operation && !row.error).slice(0, 40).map(row => row.id);
    if (slideIds.length) return submitAnnotationJob(operation, {slideIds, batch, start});
  }
  finishAnnotationBatch(batch);
}

async function autoAnnotateCurrentPage(allPages = false) {
  const ws = ANNOTATIONS_WS;
  if (ws.activeJob) { showToast('当前任务仍在执行，请等待完成。'); return; }
  if (ws.loading || ws.summaryUnavailable || ws.runtimeBlocked || ws.switchingPage || ws.applying
      || (!allPages && annotationPrerequisitesBlocked())) return;
  const {projectId, page, slideIds, activeIndex} = ws;
  const ids = allPages ? [...slideIds] : [page.slide_id];
  if (!projectId || !ids.length || !ids.every(Boolean)) return;
  ANNOTATIONS_WS.batch = {projectId, pages: ids.map((id, index) => ({
    id, number: (allPages ? index : activeIndex) + 1, next: 'detect_text', error: '',
  }))};
  await advanceAnnotationBatch(ANNOTATIONS_WS.batch, true);
}
window.autoAnnotateCurrentPage = autoAnnotateCurrentPage;

function annotationBatchCandidates(summary) {
  const known = ANNOTATIONS_WS.batchReview;
  const excluded = known?.project === ANNOTATIONS_WS.projectId ? known.pages : null;
  return (summary?.slides || []).filter(row => {
    const counts = row.counts || {};
    const draft = Number(counts.draft || 0);
    const hasServerSplit = typeof counts.batch_eligible_draft === 'number';
    const eligible = hasServerSplit
      ? counts.batch_eligible_draft > 0 && counts.batch_eligible_draft === draft && !(counts.manual_draft > 0)
      : draft > 0 && !(counts.manual_draft > 0);
    return eligible && Number(counts.needs_review || 0) === 0
      && !(excluded?.has(row.slide_id) && excluded.get(row.slide_id) === row.revision)
      && !row.plan_review_issues?.length && !summary.readiness?.blocking?.some(issue =>
        issue.slide_id === row.slide_id && issue.reason !== 'unconfirmed');
  });
}

function annotationReadyApplyCandidates(summary) {
  return (summary?.slides || []).filter(row => {
    const counts = row.counts || {};
    const draft = Number(counts.draft || 0);
    return draft > 0
      && Number(counts.needs_review || 0) === 0
      && !row.plan_review_issues?.length
      && !summary.readiness?.blocking?.some(issue =>
        issue.slide_id === row.slide_id && issue.reason !== 'unconfirmed');
  });
}

function annotationUntouchedDrafts(row, page) {
  const drafts = (page.items || []).filter(item => item.status?.content === 'draft');
  return row.revision === page.revision && drafts.length === row.counts.draft
    && !page.ai_suggestion_snapshot?.review_issues?.length
    && drafts.every(item => item.protection?.source === 'ai' && !item.protection.locked
      && !item.protection.modified_fields?.length && !item.review_issues?.length
      && item.status.spatial === 'valid' && !item.timing?.calibration_stale);
}

function annotationCleanReadyDrafts(row, page) {
  const drafts = (page.items || []).filter(item => item.status?.content === 'draft');
  return row.revision === page.revision && drafts.length === Number(row.counts?.draft || 0)
    && !page.ai_suggestion_snapshot?.review_issues?.length
    && drafts.every(item => !item.review_issues?.length
      && item.status?.spatial === 'valid' && !item.timing?.calibration_stale);
}

const ANNOTATION_APPLY_LABELS = Object.freeze({
  pending:'尚未检查',
  manual:'手动修改或锁定，已保留',
  review:'需要单独核对并应用',
  stale:'页面已更新，请按当前版本核对',
  applied:'已确认并生成批注时间轴',
  failed:'暂未应用，请核对后重试',
  unknown:'结果未确认，请打开页面核实',
});

function annotationBatchResultText(result) {
  const outcomes = [...result.pages.values()];
  const counts = Object.fromEntries(Object.keys(ANNOTATION_APPLY_LABELS).map(state =>
    [state, outcomes.filter(page => page.state === state && !page.subsequentlyApplied).length]));
  const subsequentlyApplied = outcomes.filter(page => page.subsequentlyApplied).length;
  if (result.running) return `正在检查批注：${result.checked} / ${result.candidates} 页`;
  const applied = counts.applied ? (result.enabled ? `已应用 ${counts.applied} 页`
    : `已确认 ${counts.applied} 页，尚未启用视频勾画`) : '已应用 0 页';
  const details = [applied];
  if (counts.manual) details.push(`保留手改 ${counts.manual} 页`);
  if (counts.review + counts.stale) details.push(`待核对 ${counts.review + counts.stale} 页`);
  if (counts.failed) details.push(`未应用 ${counts.failed} 页`);
  if (counts.unknown) details.push(`${counts.unknown} 页结果未确认`);
  if (counts.pending) details.push(`${counts.pending} 页尚未检查`);
  if (subsequentlyApplied) details.push(`后续单页已应用 ${subsequentlyApplied} 页`);
  if (result.needsRefresh) details.push('请刷新核实结果');
  return '上次批量：' + details.join(' · ');
}

function recordSubsequentAnnotationApplication(project, slideId, response) {
  const result = ANNOTATION_APPLY_RESULTS.get(project);
  const outcome = result?.pages.get(slideId);
  if (!outcome || outcome.state === 'applied' || !response.timeline_built || !response.confirmed) return;
  outcome.subsequentlyApplied = true;
  outcome.confirmedRevision = response.revision;
  result.detailRevision = (result.detailRevision || 0) + 1;
  renderAnnotationBatchApplication();
}

function renderAnnotationBatchApplication() {
  if (typeof document.createElement !== 'function') return;
  const anchor = document.getElementById('annotation-apply-ready');
  if (!anchor?.parentNode) return;
  const result = ANNOTATION_APPLY_RESULTS.get(ANNOTATIONS_WS.projectId);
  let section = document.getElementById('annotation-apply-summary');
  if (!result) {
    section?.remove();
    return;
  }
  if (!section) {
    section = document.createElement('section');
    section.id = 'annotation-apply-summary';
    section.setAttribute('aria-label', '上次批量应用结果');
    const heading = document.createElement('p');
    heading.className = 'annotation-confirm-hint';
    heading.setAttribute('role', 'status');
    section.append(heading);
    const detail = document.createElement('details');
    detail.append(document.createElement('summary'), document.createElement('div'));
    detail.firstChild.textContent = '查看逐页结果';
    const refresh = document.createElement('button');
    refresh.id = 'annotation-apply-refresh';
    refresh.type = 'button';
    refresh.className = 'secondary compact-action-btn';
    refresh.textContent = '刷新批注状态';
    section.append(detail, refresh);
    anchor.after(section);
  }
  const [heading, detail, refresh] = section.children;
  refresh.hidden = !(result.refreshBlocked || result.needsRefresh);
  refresh.onclick = async () => {
    const ws = ANNOTATIONS_WS;
    const project = ws.projectId, scope = ws.scopeGeneration;
    refresh.disabled = true;
    try {
      const summary = await reloadAnnotationsSummary();
      if (!summary || ws.projectId !== project || ws.scopeGeneration !== scope) return;
      result.refreshBlocked = false;
      result.needsRefresh = false;
      if (!ws.switchingPage && !ws.applying) await selectAnnotationPage(ws.activeIndex);
      renderAnnotationFlow();
    } catch {
      annotationApplyNotice('无法读取最新批注状态，请检查连接后刷新。');
    } finally {
      if (ws.projectId === project && ws.scopeGeneration === scope) refresh.disabled = false;
    }
  };
  const label = annotationBatchResultText(result);
  if (heading.textContent !== label) heading.textContent = label;
  detail.hidden = result.running;
  const renderKey = `${result.id}:${result.detailRevision || 0}`;
  if (result.running || detail.dataset.rendered === renderKey) return;
  const newRun = detail.dataset.run !== result.id;
  detail.dataset.run = result.id;
  detail.dataset.rendered = renderKey;
  if (newRun) detail.open = [...result.pages.values()].some(row => row.state !== 'applied' && !row.subsequentlyApplied);
  const list = detail.lastElementChild;
  list.replaceChildren();
  for (const [slideId, row] of result.pages) {
    const currentIndex = ANNOTATIONS_WS.slideIds.indexOf(slideId);
    if (currentIndex < 0) continue;
    const button = document.createElement('button');
    button.className = 'secondary compact-action-btn annotation-review-row';
    button.type = 'button';
    const label = row.subsequentlyApplied ? '批量时未纳入，后续已单页应用' : ANNOTATION_APPLY_LABELS[row.state];
    button.textContent = `第 ${currentIndex + 1} 页 · ${label}`;
    button.onclick = () => openAnnotationProjectReview({slideId}, {continueReview:false});
    list.append(button);
  }
}

async function applyReadyAnnotationPages(options = {}) {
  const includeManualClean = Boolean(options && options.includeManualClean === true);
  const ws = ANNOTATIONS_WS;
  if (ws.applying || ws.loading || ws.runtimeBlocked || ws.summaryUnavailable || ws.switchingPage || ws.activeJob
      || !ws.projectId || ANNOTATION_APPLY_RESULTS.get(ws.projectId)?.refreshBlocked === true
      || window.AnnotationTimeline?.canLeave() === false) return;
  const project = ws.projectId, scope = ws.scopeGeneration, original = ws.page;
  const base = annotationsApiBase(project);
  const root = document.getElementById('step-panel-10');
  const token = {};
  ws.applyToken = token;
  ws.applying = true;
  renderAnnotationActionButtons();
  const current = () => ws.applyToken === token && ws.projectId === project && ws.scopeGeneration === scope;
  let result;
  let applied = 0;
  let notice = '';
  try {
    window.AnnotationTimeline?.pause();
    await flushAnnotationsSave();
    if (!current() || ws.page !== original || ws.conflict || ws.pendingOps.length || ws.failedOps.length) return;
    const editGeneration = ws.editGeneration;
    const summary = await API.get(base);
    if (!current() || ws.page !== original || editGeneration !== ws.editGeneration) return;
    if (Number.isInteger(summary?.settings?.revision) && summary.settings.revision > ws.settingsRevision) {
      ws.settingsRevision = summary.settings.revision;
      if (ws.summary) ws.summary.settings = summary.settings;
      const toggle = document.getElementById('annotation-enabled-toggle');
      if (toggle) toggle.checked = summary.settings.enabled === true;
    }
    const rows = includeManualClean ? annotationReadyApplyCandidates(summary) : annotationBatchCandidates(summary);
    if (!rows.length) {
      notice = includeManualClean
        ? '暂无可批量应用的就绪页。请先处理需要核对的页面。'
        : '暂无可批量应用的 AI 草稿。请先处理需要核对的页面。';
      return;
    }
    const enable = !summary.settings.enabled;
    const ok = await showCustomConfirm(
      includeManualClean ? '应用全部就绪页' : '批量应用 AI 批注',
      (includeManualClean
        ? `将确认 ${rows.length} 页无异常批注（含已手工微调的就绪页）。`
        : `检查 ${rows.length} 页，跳过手改和待核对的草稿。`) + (enable ? '成功后启用视频勾画。' : ''),
      null, null, {confirm: includeManualClean ? '全部应用' : '批量应用', cancel:'取消'});
    if (!ok || !current() || ws.page !== original || editGeneration !== ws.editGeneration || ws.activeJob) return;
    if (ws.settingsRevision !== summary.settings.revision) {
      notice = '批注设置已更新，已重新加载最新状态，请再点一次批量应用。';
      await reloadAnnotationsSummary(true).catch(() => {});
      return;
    }

    root.inert = true;
    const rowIds = new Set(rows.map(row => row.slide_id));
    result = {id:`${Date.now()}-${(ws.batchApplySeq = (ws.batchApplySeq || 0) + 1)}`,
      running:true, checked:0, candidates:rows.length, enabled:!enable, needsRefresh:false,
      pages:new Map(summary.slides.filter(row => row.counts?.draft > 0 || row.plan_review_issues?.length)
        .map(row => [row.slide_id, {state:rowIds.has(row.slide_id) ? 'pending' : 'review'}]))};
    ANNOTATION_APPLY_RESULTS.set(project, result);
    if (ANNOTATION_APPLY_RESULTS.size > 32) ANNOTATION_APPLY_RESULTS.delete(ANNOTATION_APPLY_RESULTS.keys().next().value);
    if (ws.batchReview?.project !== project) ws.batchReview = {project,pages:new Map()};
    renderAnnotationBatchApplication();
    for (const row of rows) {
      if (!current()) return;
      const outcome = result.pages.get(row.slide_id);
      const url = base + '/slides/' + encodeURIComponent(row.slide_id);
      let page;
      try { page = await API.get(url, {silent:true}); }
      catch {
        if (!current()) return;
        outcome.state = 'failed';
        result.checked++;
        continue;
      }
      if (!current()) return;
      const eligibleDrafts = includeManualClean
        ? annotationCleanReadyDrafts(row, page)
        : annotationUntouchedDrafts(row, page);
      if (!eligibleDrafts) {
        const handled = (page.items || []).some(item => item.status?.content === 'draft'
          && (item.protection?.source !== 'ai' || item.protection?.locked || item.protection?.modified_fields?.length));
        outcome.state = row.revision !== page.revision ? 'stale' : handled ? 'manual' : 'review';
        ws.batchReview.pages.set(row.slide_id, row.revision);
      } else {
        try {
          const response = await API.post(url + '/confirm', {expected_revision:row.revision, accepted_review:[]}, {silent:true});
          if (!current()) return;
          if (response?.timeline_built) {
            outcome.state = 'applied';
            applied++;
          } else {
            outcome.state = 'unknown';
            result.needsRefresh = result.refreshBlocked = true;
            break;
          }
        } catch (error) {
          if (!current()) return;
          if (![409,422].includes(error?.status)) {
            // A lost response may already have committed this page. Keep it
            // unknown, stop writes, and reload service state before allowing retry.
            outcome.state = 'unknown';
            result.needsRefresh = result.refreshBlocked = true;
            break;
          }
          outcome.state = error.status === 409 ? 'stale' : 'review';
          ws.batchReview.pages.set(row.slide_id, row.revision);
        }
      }
      result.checked++;
      renderAnnotationBatchApplication();
    }
    if (current() && enable && applied && !result.needsRefresh && ws.settingsRevision === summary.settings.revision) {
      result.enabled = await setAnnotationsEnabled(true, {quiet:true});
      if (!result.enabled) result.needsRefresh = true;
    }
  } catch {
    if (result) result.needsRefresh = true;
    else if (current()) notice = '无法读取最新草稿，请检查连接后再批量应用。';
  } finally {
    if (result) result.running = false;
    if (current()) {
      root.inert = false;
      ws.applying = false;
      ws.applyToken = null;
      if (result) {
        const hadUnknown = [...result.pages.values()].some(row => row.state === 'unknown');
        try {
          const latest = await reloadAnnotationsSummary();
          if (latest) {
            result.refreshBlocked = false;
            if (!hadUnknown && result.enabled) result.needsRefresh = false;
          }
          const currentIndex = ws.slideIds.indexOf(original.slide_id);
          if (ws.projectId === project && ws.scopeGeneration === scope && ws.page === original
              && !ws.loading && !ws.switchingPage && currentIndex >= 0) {
            await selectAnnotationPage(currentIndex);
          }
        } catch {
          result.needsRefresh = true;
          result.refreshBlocked = true;
        }
      }
      if (ws.projectId === project && ws.scopeGeneration === scope) {
        renderAnnotationFlow();
        if (notice) annotationApplyNotice(notice);
      }
    } else if (result) {
      result.needsRefresh = true;
    }
  }
}

function applyAllReadyAnnotationPages() {
  return applyReadyAnnotationPages({ includeManualClean: true });
}
window.applyAllReadyAnnotationPages = applyAllReadyAnnotationPages;
