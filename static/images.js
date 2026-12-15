// Step 3 image state, grid/preview rendering, upload, generation, ordering, and confirmation.
// Prompt settings and global style management remain separate from this workflow module.


let slidePrompts = [];
let step3BatchPrompt = '';
// 固定分镜槽位；拖拽只改变槽位中的图片，不改变 slide_id 或分镜顺序。
let step3ImageOrder = []; // [{slide_id, exists, url}]
let step3OrderVersion = '';
// 所有会改动图片槽位的操作共用一把 UI 锁。文件选择器返回时还要核对打开时的工作区。
let step3ImageWrite = null;
let step3BatchSelection = null;
let step3DraggedIndex = -1;
let step3CandidateReady = false;
let step3CandidateSlideId = '';
let step3RepairRegion = null;
let step3CandidateVersions = null;
const step3CandidateRequests = new Map();
const step3GeneratingSlides = new Map(); // slide_id → 发起生图的工作区，避免旧请求解锁同名新页
const step3UploadingSlides = new Set();
let step3BatchGenerating = false;
let step3BatchCompleted = 0;
let step3BatchTotal = 0;
const step3RunningBatchSlides = new Set();
let step3CurrentUploading = null;
let step3VideoBackground = '#FEFDF9';
let step3LoadState = 'idle';
let step3LoadError = '';
let step3BatchStopRequested = false;
let step3BatchJobId = null;
const step3QueuedBatchSlides = new Set();
let step3BatchPollTimer = null;
let step3PendingBatchRequest = null;
let step3UploadReport = null;

function resetStep3ProjectState() {
  resetStep3CandidateRepair();
  document.querySelector('dialog.step3-review[open]')?.close();
  step3GeneratingSlides.clear();
  step3UploadingSlides.clear();
  step3BatchGenerating = false;
  step3BatchCompleted = 0;
  step3BatchTotal = 0;
  step3RunningBatchSlides.clear();
  step3QueuedBatchSlides.clear();
  step3BatchJobId = null;
  step3PendingBatchRequest = null;
  step3UploadReport = null;
  clearTimeout(step3BatchPollTimer);
  step3CurrentUploading = null;
  step3ImageWrite = null;
  for (const id of ['step3-btn-apply-candidate', 'step3-btn-generate', 'step3-repair-only-region', 'step3-repair-clear']) {
    const control = document.getElementById(id);
    if (control) control.disabled = false;
  }
  step3ImageOrder = [];
  slidePrompts = [];
  step3BatchPrompt = '';
  step3LoadState = 'idle';
  step3LoadError = '';
  step3BatchStopRequested = false;
}

window.resetStep3ProjectState = resetStep3ProjectState;

function step3GeneratingPreviewHtml(message = '生成中', subtitle = '正在生成图片') {
  const queued = message.includes('排队') || message.includes('等待');
  return `<div class="step3-generating-preview" role="status" aria-live="polite" aria-label="${escHtml(subtitle)}" aria-busy="${!queued}" data-task-state="${queued ? 'queued' : 'running'}">
    ${queued ? `<span class="page-task-waiting">${escHtml(message)}</span>` : '<span class="loading-spinner" aria-hidden="true"></span>'}
  </div>`;
}

// 标题栏排序规则（2026-10-06 用户裁决）：所有按钮从左到右按工作流排列，
// 主 CTA「进入 AI Mask 标注」固定最右；动态插入的视频背景/批量下载/批量删除
// 无论何时创建，统一由这里归位。
function normalizeStep3ToolbarOrder() {
  const toolbar = document.querySelector('#step-panel-3 .workflow-toolbar');
  if (!toolbar) return;
  const order = [
    'step3-btn-style',
    'step3-btn-image-style-panel',
    'step3-btn-ip-character',
    'step3-btn-background-settings',
    'step3-batch-upload-label',
    'step3-btn-copy-prompts',
    'step3-btn-batch-generate',
    'step3-btn-stop-queue',
    'step3-btn-download-all-images',
    'step3-btn-delete-all-images',
    'step3-btn-confirm',
  ];
  order.forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    toolbar.appendChild(el);
  });
}

function step3WorkspaceOperation() {
  return { projectId: state.currentProject?.id, sessionVersion: workspaceNavigationVersion };
}

function step3OperationIsCurrent(operation) {
  return isCurrentWorkspaceProject(operation.projectId, operation.sessionVersion);
}

function step3ImageManagementBusy() {
  return Boolean(step3ImageWrite) || step3BatchGenerating || step3GeneratingSlides.size > 0
    || step3UploadingSlides.size > 0 || step3ImageOrder.some(item => item.generating);
}

function step3WriteLabel(slideId, action) {
  const index = step3ImageOrder.findIndex(item => item.slide_id === slideId);
  return index < 0 ? action : `第 ${index + 1} 页${action}`;
}

function step3BusyLabel() {
  if (step3CurrentUploading) return step3WriteLabel(step3CurrentUploading, '上传中');
  if (step3ImageWrite) return step3ImageWrite.label;
  if (step3BatchGenerating) return '批量生图中';
  const current = step3ImageOrder.find(item => item.generating || step3GeneratingSlides.has(item.slide_id));
  return current ? step3WriteLabel(current.slide_id, '生成中') : '正在处理图片';
}

function rememberStep3BatchSelection() {
  step3BatchSelection = step3WorkspaceOperation();
}

function step3CanUseSelection(operation) {
  if (!step3OperationIsCurrent(operation)) {
    if (state.currentStep === 3) showInlineNotice('页面已切换，未上传所选图片，请重新选择。');
    return false;
  }
  if (step3ImageManagementBusy()) {
    showInlineNotice(`选图时${step3BusyLabel()}，本次选择未上传，请在处理完成后重新选择。`);
    return false;
  }
  return true;
}

// 在第一个 change-preview 请求之前同步占位，直到写入和刷新都结束。
// 切换项目会清空旧 owner；旧请求的 finally 不能解除新工作区的锁或替换其图片。
async function runStep3ImageWrite(operation, label, action) {
  if (!step3OperationIsCurrent(operation) || step3ImageManagementBusy()) return;
  const owner = { operation, label };
  step3ImageWrite = owner;
  try {
    renderStep3Grid();
    await action();
  } catch (error) {
    // 非静默 API 在 api_client.js 已统一提示，避免再次弹窗或泄漏 rejected Promise。
    if (!error?.status && !['TimeoutError', 'AbortError', 'TypeError'].includes(error?.name)) throw error;
  } finally {
    if (step3ImageWrite === owner) {
      step3ImageWrite = null;
      step3UploadingSlides.clear();
      step3CurrentUploading = null;
      if (step3OperationIsCurrent(operation)) {
        renderStep3Grid();
      } else if (state.currentStep === 3 && isCurrentWorkspaceProject(operation.projectId, workspaceNavigationVersion)) {
        // 同项目离开后又回来：只读新会话的权威数据，不使用迟到的写入响应。
        renderStep3Grid();
        await refreshStep3Images(operation.projectId, workspaceNavigationVersion).catch(() => {});
      }
    }
  }
}

function updateStep3BatchButton() {
  const button = document.getElementById('step3-btn-batch-generate');
  if (!button) return;
  const stop = document.getElementById('step3-btn-stop-queue');
  if (stop) {
    stop.hidden = !step3BatchGenerating;
    stop.disabled = step3BatchStopRequested || !step3BatchJobId;
    stop.textContent = step3BatchStopRequested ? '正在停止…' : '停止后续排队';
  }
  const hasSlides = step3ImageOrder.length > 0 && step3LoadState !== 'loading' && step3LoadState !== 'error';
  ['step3-btn-batch-generate', 'step3-batch-upload-label', 'step3-btn-copy-prompts', 'step3-btn-download-all-images', 'step3-btn-delete-all-images'].forEach(id => {
    const control = document.getElementById(id);
    if (control) control.hidden = !hasSlides;
  });
  const busy = step3ImageManagementBusy();
  setDisabledReason(button, !hasSlides || busy);
  button.classList.toggle('is-loading', step3BatchGenerating);
  const uploadLabel = document.getElementById('step3-batch-upload-label');
  const uploadInput = document.getElementById('step3-batch-upload');
  uploadLabel?.classList.toggle('is-disabled', !hasSlides || busy);
  uploadLabel?.setAttribute('aria-disabled', String(!hasSlides || busy));
  if (uploadInput) {
    uploadInput.disabled = !hasSlides || busy;
    uploadInput.addEventListener('click', rememberStep3BatchSelection);
  }
  const deleteAllButton = document.getElementById('step3-btn-delete-all-images');
  if (deleteAllButton) {
    setDisabledReason(deleteAllButton, busy || !step3ImageOrder.some(item => item.exists));
    ensureStep3BatchDownloadButton();
    const download = document.getElementById('step3-btn-download-all-images');
    if (download) download.hidden = !hasSlides;
  }
  button.innerHTML = step3BatchGenerating
    ? `<span class="step3-button-spinner" aria-hidden="true"></span> 批量生图中 ${step3BatchCompleted}/${step3BatchTotal}`
    : `批量生图`;
  normalizeStep3ToolbarOrder();
}

async function loadStep3Data() {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  if (!projectId) return;
  document.querySelector('#step-panel-3 .inline-validation-notice')?.remove();
  step3LoadState = 'loading';
  step3LoadError = '';
  renderStep3Grid();
  try {
  // 优先加载分镜数据，保证即使无图片也能渲染占位卡
  if (!state.slides || state.slides.length === 0) {
    const contractRes = await API.getOptional(`/api/projects/${projectId}/steps/2/result`);
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (contractRes.success && contractRes.contract) {
      state.slides = contractRes.contract.slides || [];
    }
  }

  if (!state.slides?.length) {
    step3ImageOrder = [];
    slidePrompts = [];
    step3LoadState = 'ready';
    renderStep3Grid();
    return;
  }

  await loadStep3VisualSettings(projectId, sessionVersion);
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;

  // 获取每个 slide 拼接的 Prompt
  try {
    const promptRes = await API.getOptional(`/api/projects/${projectId}/steps/3/prompts`);
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (promptRes.success) {
      slidePrompts = promptRes.prompts || [];
      step3BatchPrompt = promptRes.batch_prompt || '';
    }
  } catch(e) { throw e; }
  
  // 获取生成的图片文件状态
  await refreshStep3Images(projectId, sessionVersion);
  if (isCurrentWorkspaceProject(projectId, sessionVersion)) {
    await pollStep3Batch(projectId, sessionVersion);
  }
  } catch (error) {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    step3LoadState = 'error';
    step3LoadError = error?.message || '无法加载图片';
  } finally {
    if (isCurrentWorkspaceProject(projectId, sessionVersion)) {
      if (step3LoadState === 'loading') step3LoadState = 'ready';
      renderStep3Grid();
    }
  }
}

function normalizeStep3BackgroundColor(value) {
  const color = String(value || '').trim().toUpperCase();
  return /^#[0-9A-F]{6}$/.test(color) ? color : '';
}

async function loadStep3VisualSettings(
  projectId = state.currentProject?.id,
  sessionVersion = workspaceNavigationVersion,
) {
  if (!projectId) return;
  const res = await API.get(`/api/projects/${projectId}/steps/3/visual-settings`);
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  step3VideoBackground = normalizeStep3BackgroundColor(res.video_background) || '#FEFDF9';
}

async function refreshStep3Images(
  projectId = state.currentProject?.id,
  sessionVersion = workspaceNavigationVersion,
) {
  if (!projectId) return;
  let images = [];
  try {
    const res = await API.get(`/api/projects/${projectId}/steps/3/images`);
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (res.success) {
      images = (res.images || []).map(image => ({...image, generating: (res.active_slide_ids || []).includes(image.slide_id)}));
      step3OrderVersion = String(res.order_version || '');
    }
  } catch(e) { throw e; }

  // 如果后端返回空列表但分镜数据已有，自动生成占位展示
  if (images.length === 0 && state.slides && state.slides.length > 0) {
    images = state.slides.map(s => ({ slide_id: s.slide_id, exists: false, url: '' }));
  }
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  step3ImageOrder = images;
  reconcileStep3UploadReport();
  syncStep3ActiveSlideIndex();
  renderStep3Grid();
  if (step3ImageOrder.length > 0 && step3ImageOrder.every(img => img.exists)) {
    refreshCurrentProjectStatus(3).catch(() => {});
  }
}

function step3PortraitColumnCount(width) {
  return Math.max(1, Math.min(6, Math.floor((width + 16) / 256)));
}
let step3GridResizeObserver;
function updateStep3GridColumns(grid) {
  grid.style.setProperty('--step3-portrait-columns', step3PortraitColumnCount(grid.clientWidth));
}
function renderStep3Grid() {
  const grid = document.getElementById('step3-images-grid');
  if (!grid) return;
  const geometry = getProjectCanvasGeometry();
  grid.dataset.canvasOrientation = geometry.orientation;
  updateStep3GridColumns(grid);
  if (!step3GridResizeObserver && typeof ResizeObserver !== 'undefined') {
    step3GridResizeObserver = new ResizeObserver(() => updateStep3GridColumns(grid));
    step3GridResizeObserver.observe(grid);
  }
  const previousCards = new Map(Array.from(grid.children).map(card => [card.dataset.slideId, card]));
  const retainedCards = new Set();
  let cursor = grid.firstElementChild;

  if (step3LoadState === 'loading' || step3LoadState === 'error' || !step3ImageOrder.length) {
    grid.replaceChildren();
    const empty = document.createElement('div');
    empty.className = 'ws-empty step3-empty';
    empty.setAttribute('role', 'status');
    const message = document.createElement('p');
    message.textContent = step3LoadState === 'loading' ? '正在加载分镜与图片…'
      : step3LoadState === 'error' ? `图片加载失败：${step3LoadError}`
        : '还没有可生成的画面。请先完成第 2 步分镜规划。';
    setUiTaskState(message, step3LoadState === 'loading' ? 'loading' : step3LoadState === 'error' ? 'error' : 'pending', message.textContent);
    empty.appendChild(message);
    if (step3LoadState !== 'loading') {
      const action = document.createElement('button');
      action.type = 'button';
      action.className = 'secondary';
      action.textContent = step3LoadState === 'error' ? '重新加载' : '返回分镜规划';
      action.addEventListener('click', () => step3LoadState === 'error' ? loadStep3Data() : navigateToStep(2));
      empty.appendChild(action);
    }
    grid.appendChild(empty);
  }

  const hasSlides = step3ImageOrder.length > 0;
  const missingCount = step3ImageOrder.filter(img => !img.exists).length;
  const staleProvenanceCount = step3ImageOrder.filter(img => img.exists && img.provenance?.valid !== true).length;
  const allImagesReady = hasSlides && missingCount === 0 && staleProvenanceCount === 0
    && !step3ImageManagementBusy();
  updateStep3BatchButton();
  const confirmBtn = document.getElementById('step3-btn-confirm');
  if (confirmBtn) {
    confirmBtn.style.display = hasSlides ? 'inline-flex' : 'none';
    setDisabledReason(confirmBtn, !allImagesReady);
  }

  if (step3LoadState === 'loading' || step3LoadState === 'error') return;
  const operation = step3WorkspaceOperation();
  const managementBusy = step3ImageManagementBusy();
  const busyLabel = managementBusy ? step3BusyLabel() : '';
  step3ImageOrder.forEach((img, idx) => {
    const card = document.createElement('div');
    card.className = 'card soft-elevation slide-card-draggable step3-image-card';
    card.style.cssText = 'position: relative; margin-bottom: 0;';

    card.addEventListener('dragover', (e) => {
      if (step3DraggedIndex < 0 || step3DraggedIndex === idx) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      card.classList.add('drag-over');
    });

    card.addEventListener('dragleave', (e) => {
      if (!card.contains(e.relatedTarget)) card.classList.remove('drag-over');
    });

    card.addEventListener('drop', async (e) => {
      e.preventDefault();
      card.classList.remove('drag-over');
      const draggedIdx = Number.parseInt(e.dataTransfer.getData('text/plain'), 10);
      step3DraggedIndex = -1;
      if (!Number.isNaN(draggedIdx)) {
        await reorderStep3Images(draggedIdx, idx);
      }
    });

    const promptInfo = slidePrompts.find(item => item.slide_id === img.slide_id);
    const slideInfo = state.slides.find(item => item.slide_id === img.slide_id);
    const slideTitle = promptInfo?.title || slideInfo?.main_title || '未命名 Slide';
    const isGenerating = img.generating || step3GeneratingSlides.has(img.slide_id) || step3QueuedBatchSlides.has(img.slide_id);
    const isUploading = step3UploadingSlides.has(img.slide_id);
    const isBusy = managementBusy || isGenerating || isUploading;
    const canMoveImage = img.exists && !isBusy;
    const isCurrentGenerating = img.generating || step3RunningBatchSlides.has(img.slide_id);  // 当前正在生成的卡片
    const isQueued = isGenerating && !isCurrentGenerating;  // 排队等待中的卡片
    const isCurrentUploading = step3CurrentUploading === img.slide_id;
    const isUploadQueued = isUploading && !isCurrentUploading;
    if (isCurrentGenerating) {
      card.classList.add('is-current-generating');
    }
    const provenanceReady = img.provenance?.valid === true;
    // 三态（2026-10-06 用户裁决 + Stitch 参考稿）：生成中 / 完成 / 待生成；
    // 排队与上传并入「生成中」，来源过期并入「待生成」，差异只留在 title。
    const statusBusy = img.generating || isGenerating || isUploading;
    const statusDone = !statusBusy && img.exists && provenanceReady;
    const statusClass = statusBusy ? 'is-generating' : (statusDone ? 'is-done' : 'is-pending');
    const imageConfirmed = state.currentProject?.step_status?.['4'] === 'completed';
    const statusLabel = statusBusy ? (isQueued || isUploadQueued ? '排队中' : isUploading ? '上传中' : '生成中') : (statusDone ? imageConfirmed ? '完成' : '已有图片' : img.exists ? '待更新' : '待生成');
    const canReview = img.exists && img.provenance?.reason === 'contract_hash_changed';
    const statusTitle = !statusBusy && img.exists && !provenanceReady
      ? (canReview ? '分镜有改动，请核对后沿用此图或更换图片' : '图片来源已过期，需重新生成或上传') : '';
    const previewHtml = isCurrentUploading
      ? step3GeneratingPreviewHtml('上传中', '正在适配图片，保留原件…')
      : isUploadQueued
      ? step3GeneratingPreviewHtml('等待上传', '图片已加入上传队列...')
      : isCurrentGenerating
      ? step3GeneratingPreviewHtml('生成中', 'AI 正在绘制图片，请稍候...')
      : isQueued
      ? step3GeneratingPreviewHtml('排队中', '等待上一张生成完成...')
      : img.exists
      ? `<img src="${escHtml(img.url)}" style="width: 100%; height: 100%; object-fit: contain; display: block;" alt="${escHtml(slideTitle)}">`
      : `<button type="button" class="step3-empty-image-upload" aria-label="上传第 ${idx + 1} 页图片" ${isBusy ? 'disabled' : ''}>
           <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M17 8l-5-5-5 5M12 3v12"></path></svg>
           <span>${isBusy ? escHtml(busyLabel) : '上传本页图片'}</span>
         </button>`;

    const previous = previousCards.get(String(img.slide_id));
    const previewKey = JSON.stringify([previewHtml, geometry.aspectRatio]);
    const renderKey = JSON.stringify([operation.projectId, operation.sessionVersion, idx, slideTitle, previewKey,
      canMoveImage, isBusy, isGenerating, isUploading, statusClass, statusLabel, statusTitle, canReview, img.has_history]);
    if (previous?.dataset.renderKey === renderKey) {
      retainedCards.add(previous);
      if (previous !== cursor) grid.insertBefore(previous, cursor);
      cursor = previous.nextElementSibling;
      return;
    }
    card.dataset.slideId = img.slide_id;
    card.dataset.renderKey = renderKey;
    card.dataset.previewKey = previewKey;
    card.innerHTML = `
      <div class="step3-card-header">
        <div class="step3-card-identity">
          <button class="slide-drag-handle" type="button" draggable="${canMoveImage ? 'true' : 'false'}" ${canMoveImage ? '' : 'disabled'} title="拖动当前图片，调整它与 Slide 标题的对应关系" aria-label="移动第 ${idx + 1} 页当前图片，分镜顺序保持不变">
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <circle cx="9" cy="5" r="1.4"></circle><circle cx="15" cy="5" r="1.4"></circle>
              <circle cx="9" cy="12" r="1.4"></circle><circle cx="15" cy="12" r="1.4"></circle>
              <circle cx="9" cy="19" r="1.4"></circle><circle cx="15" cy="19" r="1.4"></circle>
            </svg>
          </button>
          <span class="step3-card-status ${statusClass} ui-task-state" role="status" aria-live="polite" aria-busy="${statusBusy}" data-task-state="${statusBusy ? isQueued || isUploadQueued ? 'queued' : 'running' : statusDone ? 'done' : 'pending'}"${statusTitle ? ` title="${escHtml(statusTitle)}"` : ''}>${statusLabel}</span>
        </div>
        <div class="step3-card-actions">
          ${img.exists ? `<button type="button" class="danger step3-card-action step3-delete-action" aria-label="删除第 ${idx + 1} 页图片" data-slide-id="${escHtml(img.slide_id)}" ${isBusy ? 'disabled' : ''}>删除</button>` : ''}
          <label class="btn secondary step3-card-action step3-upload-action ${isBusy ? 'is-disabled' : ''}" aria-disabled="${isBusy}">
            ${isUploading ? '上传中' : '上传'}
            <input class="step3-upload-input" aria-label="上传第 ${idx + 1} 页图片" data-slide-id="${escHtml(img.slide_id)}" type="file" accept="image/*" ${isBusy ? 'disabled' : ''} style="display: none;">
          </label>
          <button class="success step3-card-action step3-ai-action" aria-label="AI 生成第 ${idx + 1} 页图片" data-slide-id="${escHtml(img.slide_id)}" ${isBusy ? 'disabled' : ''}>
            ${isGenerating ? '生成中' : 'AI生成'}
          </button>
        </div>
      </div>
      <div class="step3-card-heading">
        <span class="step3-card-position">第 ${idx + 1} 页</span>
        <strong class="step3-card-title" title="${escHtml(slideTitle)}" data-slide-id="${escHtml(img.slide_id)}">${escHtml(slideTitle)}</strong>
      </div>

      <div class="img-preview-container" style="width: 100%; aspect-ratio: ${(typeof getProjectCanvasGeometry === 'function' ? getProjectCanvasGeometry().aspectRatio : '16 / 9')}; position: relative; border: 2px solid var(--ink-color); border-radius: 6px; overflow: hidden; background: #fffdf5;">
        ${previewHtml}
      </div>
      ${img.exists || img.has_history ? `<div class="step3-file-actions">
        <button type="button" class="secondary step3-history-action" aria-label="第 ${idx + 1} 页原图与历史" ${isBusy ? 'disabled' : ''}>原图与历史</button>
        ${canReview ? `<button type="button" class="secondary step3-review-action" aria-label="核对沿用第 ${idx + 1} 页图片" ${isBusy ? 'disabled' : ''}>核对沿用</button>` : ''}
      </div>` : ''}
    `;
    if (previous?.dataset.previewKey === previewKey) {
      card.querySelector('.img-preview-container').replaceWith(previous.querySelector('.img-preview-container'));
    }
    const emptyUpload = card.querySelector('.step3-empty-image-upload');
    if (emptyUpload && !emptyUpload.dataset.bound) {
      emptyUpload.dataset.bound = 'true';
      emptyUpload.addEventListener('click', event => event.currentTarget.closest('.step3-image-card')?.querySelector('.step3-upload-input')?.click());
    }
    card.querySelector('.step3-review-action')?.addEventListener('click', () => reviewStep3ExistingImage(img.slide_id, operation));
    card.querySelector('.step3-history-action')?.addEventListener('click', () => openStep3ImageHistory(img.slide_id, operation));
    const dragHandle = card.querySelector('.slide-drag-handle');
    card.querySelector('.step3-ai-action')?.addEventListener('click', (event) => {
      event.stopPropagation();
      openStep3AI(img.slide_id);
    });
    card.querySelector('.step3-upload-input')?.addEventListener('change', (event) => {
      uploadStep3ImageById(img.slide_id, event.currentTarget, operation);
    });
    card.querySelector('.step3-delete-action')?.addEventListener('click', (event) => {
      event.stopPropagation();
      deleteStep3Image(img.slide_id);
    });
    dragHandle.addEventListener('click', (e) => e.stopPropagation());
    dragHandle.addEventListener('dragstart', (e) => {
      step3DraggedIndex = idx;
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', String(idx));
      card.classList.add('is-dragging');
    });
    dragHandle.addEventListener('dragend', () => {
      step3DraggedIndex = -1;
      document.querySelectorAll('.slide-card-draggable').forEach(item => {
        item.classList.remove('is-dragging', 'drag-over');
      });
    });
    dragHandle.addEventListener('keydown', async (e) => {
      if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) return;
      e.preventDefault();
      const direction = ['ArrowLeft', 'ArrowUp'].includes(e.key) ? -1 : 1;
      await reorderStep3Images(idx, idx + direction);
    });
    retainedCards.add(card);
    grid.insertBefore(card, cursor);
    cursor = card.nextElementSibling;
  });
  if (step3ImageOrder.length) {
    Array.from(grid.children).forEach(card => { if (!retainedCards.has(card)) card.remove(); });
  }
}

function syncStep3ActiveSlideIndex() {
  const openSlideId = document.getElementById('step3-slide-id-label')?.innerText;
  if (openSlideId && openSlideId !== '--') {
    state.activeSlideIndex = state.slides.findIndex(slide => slide.slide_id === openSlideId);
  }
}

async function reorderStep3Images(draggedIdx, targetIdx) {
  const operation = step3WorkspaceOperation();
  const { projectId, sessionVersion } = operation;
  const orderVersion = step3OrderVersion;
  if (
    !step3OperationIsCurrent(operation) ||
    draggedIdx < 0 ||
    targetIdx < 0 ||
    draggedIdx >= step3ImageOrder.length ||
    targetIdx >= step3ImageOrder.length ||
    draggedIdx === targetIdx ||
    step3ImageManagementBusy()
  ) return;

  if (!step3ImageOrder[draggedIdx]?.exists) {
    showToast('当前位置没有图片，无法移动', 'error');
    return;
  }

  const affected = step3ImageOrder.slice(Math.min(draggedIdx, targetIdx), Math.max(draggedIdx, targetIdx) + 1);
  await runStep3ImageWrite(operation, '正在移动图片', async () => {
    const changes = [];
    for (const image of affected) {
      const choice = await getStep3ReplacementVersion(image.slide_id, operation);
      if (!choice) return;
      changes.push({ slide_id: image.slide_id, ...choice });
    }
    if (!step3OperationIsCurrent(operation)) return;
    // slide_id 是固定分镜槽位，只对图片数据做插入式移动。
    step3ImageOrder = moveStep3ImageAssignment(step3ImageOrder, draggedIdx, targetIdx);
    renderStep3Grid();
    try {
      const res = await API.put(`/api/projects/${projectId}/steps/3/image-order`, {
        from_index: draggedIdx,
        to_index: targetIdx,
        order_version: orderVersion,
        changes,
      });
      if (!step3OperationIsCurrent(operation)) return;
      step3OrderVersion = String(res.order_version || orderVersion);
      await refreshCurrentProjectStatus(3);
    } finally {
      if (step3OperationIsCurrent(operation)) await refreshStep3Images(projectId, sessionVersion);
    }
  });
}

function prepareStep3ImageEditor() {
  const original = document.getElementById('step3-prompt-input');
  const box = document.getElementById('step3-preview-box');
  if (!original || document.getElementById('step3-prompt-additions')) return;
  const heading = original.previousElementSibling;
  const additions = document.createElement('textarea');
  additions.id = 'step3-prompt-additions';
  additions.rows = 4;
  additions.placeholder = '例如：增大标题字号，保留插图和颜色。';
  const details = document.createElement('details');
  details.id = 'step3-prompt-details';
  details.className = 'early-prompt-section';
  details.innerHTML = '<summary>查看或编辑完整提示词</summary>';
  heading.querySelector('label').htmlFor = additions.id;
  heading.querySelector('label').textContent = '本次修改要求（可选）';
  original.before(additions, details);
  original.setAttribute('aria-label', '完整生图提示词');
  details.append(original);

  const repair = document.createElement('div');
  repair.id = 'step3-repair-instructions';
  repair.hidden = true;
  repair.innerHTML = '<p id="step3-repair-hint" role="status" aria-live="polite"></p><button id="step3-repair-clear" type="button" class="secondary" hidden>清除选区</button>';
  box.after(repair);
}

function refreshStep3RepairControls() {
  const wrapper = document.getElementById('step3-repair-instructions');
  const check = document.getElementById('step3-repair-only-region');
  const apply = document.getElementById('step3-btn-apply-candidate');
  if (!wrapper || !apply) return;
  const active = step3CandidateReady && !!check?.checked;
  const img = document.querySelector('#step3-preview-box img');
  wrapper.hidden = !active;
  wrapper.querySelector('#step3-repair-clear').hidden = !step3RepairRegion;
  wrapper.querySelector('#step3-repair-hint').textContent = step3RepairRegion
    ? '已框选，框外保留原图。'
    : '拖动框选替换范围';
  apply.disabled = Boolean(step3ImageWrite) || !step3CandidateReady || !img?.complete || !img.naturalWidth || (active && !step3RepairRegion);
}

function renderStep3EditorPreview(url, alt, onReady = null) {
  const box = document.getElementById('step3-preview-box');
  if (!url) {
    box.innerHTML = '<span class="step3-editor-preview-state">暂无图片</span>';
    return null;
  }
  const img = document.createElement('img');
  const progress = document.createElement('div');
  progress.className = 'step3-editor-preview-state';
  progress.setAttribute('role', 'status');
  img.alt = alt;
  img.hidden = true;
  const load = () => {
    img.hidden = true;
    progress.hidden = false;
    progress.textContent = '图片加载中…';
    img.src = url;
  };
  img.addEventListener('load', () => {
    img.hidden = false;
    progress.hidden = true;
    onReady?.();
  });
  img.addEventListener('error', () => {
    img.hidden = true;
    progress.hidden = false;
    progress.textContent = '图片加载失败。';
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'secondary';
    retry.textContent = '重试';
    retry.addEventListener('click', load);
    progress.append(retry);
    onReady?.();
  });
  box.replaceChildren(progress, img);
  load();
  return img;
}

function openStep3AI(slideId) {
  if (step3ImageManagementBusy()) return;
  prepareStep3ImageEditor();
  resetStep3CandidateRepair();
  state.activeSlideIndex = step3ImageOrder.findIndex(img => img.slide_id === slideId);
  step3CandidateReady = false;
  step3CandidateSlideId = '';
  // 隐藏 span 承载 slide_id（syncStep3ActiveSlideIndex/generateStep3Image 读取），
  // 标题展示改用「第 N 页 · 页面标题」，不把内部 ID 暴露给用户。
  document.getElementById('step3-slide-id-label').innerText = slideId;
  const pInfo = slidePrompts.find(p => p.slide_id === slideId);
  const slideInfo = state.slides.find(item => item.slide_id === slideId);
  const slideTitle = pInfo?.title || slideInfo?.main_title || '';
  const slideDisplay = `第 ${state.activeSlideIndex + 1} 页${slideTitle ? ` · ${slideTitle}` : ''}`;
  document.getElementById('step3-slide-display-label').innerText = slideDisplay;
  document.getElementById('step3-prompt-input').value = pInfo ? pInfo.prompt : '';
  document.getElementById('step3-prompt-details').open = false;
  document.getElementById('step3-prompt-additions').value = '';
  const imgInfo = step3ImageOrder.find(img => img.slide_id === slideId);
  document.getElementById('step3-preview-label').innerText = '当前图片预览';
  document.getElementById('step3-candidate-status').style.display = 'none';
  document.getElementById('step3-btn-apply-candidate').style.display = 'none';
  renderStep3EditorPreview(imgInfo?.exists ? imgInfo.url : '', `${slideDisplay} · 当前图片`);
  document.getElementById('modal-step3-ai').style.display = 'flex';
  updateStep3CandidateGenerateLabel(state.currentProject?.id, slideId);
  document.getElementById('step3-prompt-additions').focus({ preventScroll: true });
}

window.openStep3AI = openStep3AI;

function closeStep3AIModal() {
  resetStep3CandidateRepair();
  document.getElementById('modal-step3-ai').style.display = 'none';
  step3CandidateReady = false;
  step3CandidateSlideId = '';
}

window.closeStep3AIModal = closeStep3AIModal;

async function getStep3ReplacementVersion(slideId, operation) {
  if (!step3OperationIsCurrent(operation)) return null;
  const preview = await API.get(
    `/api/projects/${operation.projectId}/steps/3/images/${encodeURIComponent(slideId)}/change-preview`
  );
  // Keep recoverable source assets; the version still prevents a stale write.
  return step3OperationIsCurrent(operation) && preview.version
    ? { disposition: 'keep', expected_version: preview.version, hasImage: preview.has_image } : null;
}

async function uploadStep3ImageById(slideId, input, operation = step3WorkspaceOperation()) {
  const file = input.files[0];
  input.value = '';
  if (!file || !step3CanUseSelection(operation)) return;
  if (file.size > 20 * 1024 * 1024) {
    showInlineNotice('图片超过 20MB 限制，请压缩后重试');
    return;
  }
  await uploadStep3Files(operation, [slideId], [file]);
}

window.uploadStep3ImageById = uploadStep3ImageById;

function step3SlideLabel(slideId) {
  const index = state.slides.findIndex(slide => slide.slide_id === slideId);
  const slide = state.slides[index];
  return index >= 0 ? `第 ${index + 1} 页《${slide.main_title || slide.slide_title || '未命名'}》` : '当前页';
}

async function stopStep3GenerationQueue() {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  const jobId = step3BatchJobId;
  if (!projectId || !jobId || step3BatchStopRequested) return;
  step3BatchStopRequested = true;
  updateStep3BatchButton();
  try {
    await API.post(`/api/projects/${projectId}/steps/3/image-batch/${jobId}/stop`, {});
  } catch (_) {
    if (isCurrentWorkspaceProject(projectId, sessionVersion)) {
      step3BatchStopRequested = false;
      updateStep3BatchButton();
    }
  }
}

async function deleteStep3Image(slideId) {
  const operation = step3WorkspaceOperation();
  await runStep3ImageWrite(operation, step3WriteLabel(slideId, '移除中'), async () => {
    const impactChoice = await getStep3ReplacementVersion(slideId, operation);
    if (!impactChoice || !await confirmAction('移除图片', `确定移除${step3SlideLabel(slideId)}的图片吗？旧图会存入“原图与历史”。恢复图片后，请重新核对本页标注。`, { danger: true, confirm: '移除图片' })) return;
    if (!step3OperationIsCurrent(operation)) return;
    const params = new URLSearchParams(impactChoice);
    const res = await API.delete(
      `/api/projects/${operation.projectId}/steps/3/images/${encodeURIComponent(slideId)}?${params}`
    );
    if (res.success && step3OperationIsCurrent(operation)) {
      await refreshStep3Images(operation.projectId, operation.sessionVersion);
      if (step3OperationIsCurrent(operation)) await refreshCurrentProjectStatus(3);
    }
  });
}

window.deleteStep3Image = deleteStep3Image;

async function deleteAllStep3Images() {
  const operation = step3WorkspaceOperation();
  const slideIds = step3ImageOrder.filter(item => item.exists).map(item => item.slide_id);
  if (!slideIds.length) return;
  const orderVersion = step3OrderVersion;
  await runStep3ImageWrite(operation, '正在批量移除图片', async () => {
    const changes = [];
    for (const slideId of slideIds) {
      const choice = await getStep3ReplacementVersion(slideId, operation);
      if (!choice) return;
      changes.push({ slide_id: slideId, ...choice });
    }
    if (!await confirmAction('批量移除图片', `确定移除当前项目的 ${slideIds.length} 张图片吗？旧图会存入“原图与历史”。恢复图片后，请重新核对本页标注。`, { danger: true, confirm: '移除图片' })) return;
    if (!step3OperationIsCurrent(operation)) return;
    const res = await API.delete(`/api/projects/${operation.projectId}/steps/3/images`, { changes, order_version: orderVersion });
    if (res.success && step3OperationIsCurrent(operation)) {
      await refreshStep3Images(operation.projectId, operation.sessionVersion);
      if (step3OperationIsCurrent(operation)) await refreshCurrentProjectStatus(3);
    }
  });
}

window.deleteAllStep3Images = deleteAllStep3Images;

function ensureStep3BatchDownloadButton() {
  const disabled = step3ImageManagementBusy() || !step3ImageOrder.some(item => item.exists);
  let button = document.getElementById('step3-btn-download-all-images');
  if (!button) {
    button = document.createElement('button');
    button.id = 'step3-btn-download-all-images';
    button.type = 'button';
    button.className = 'secondary step3-download-all-images';
    button.innerHTML = `<svg class="icon" viewBox="0 0 24 24" style="width:14px;height:14px;"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 3v12"></path></svg> 批量下载`;
    button.addEventListener('click', downloadAllStep3Images);
    document.querySelector('#step-panel-3 .workflow-toolbar')?.appendChild(button);
  }
  button.disabled = disabled;
  normalizeStep3ToolbarOrder();
}

window.normalizeStep3ToolbarOrder = normalizeStep3ToolbarOrder;

async function downloadAllStep3Images() {
  const projectId = state.currentProject?.id;
  const imageCount = step3ImageOrder.filter(item => item.exists).length;
  if (!projectId || imageCount === 0) return;

  const button = document.getElementById('step3-btn-download-all-images');
  const originalHtml = button?.innerHTML;
  if (button) {
    button.disabled = true;
    button.innerHTML = '<span class="button-spinner" aria-hidden="true"></span> 正在打包…';
  }
  try {
    const blob = await API.getBinary(`/api/projects/${encodeURIComponent(projectId)}/steps/3/images/download`);
    const objectUrl = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = objectUrl;
    const projectName = String(state.currentProject?.name || '项目')
      .replace(/[\\/:*?"<>|\u0000-\u001f]/g, '_')
      .replace(/[ .]+$/g, '')
      .slice(0, 120)
      .replace(/[ .]+$/g, '') || '项目';
    anchor.download = `${projectName}.zip`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
  } finally {
    if (button) {
      button.innerHTML = originalHtml;
      updateStep3BatchButton();
    }
  }
}

window.downloadAllStep3Images = downloadAllStep3Images;

function installStep3BatchDownloadButton() {
  const toolbar = document.querySelector('#step-panel-3 .step3-toolbar-row');
  if (!toolbar) return;
  const placeButton = () => {
    const deleteAllButton = document.getElementById('step3-btn-delete-all-images');
    if (!deleteAllButton) return false;
    ensureStep3BatchDownloadButton();
    return true;
  };
  if (placeButton()) return;

  const observer = new MutationObserver(() => {
    if (placeButton()) observer.disconnect();
  });
  observer.observe(toolbar, { childList: true });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', installStep3BatchDownloadButton);
} else {
  installStep3BatchDownloadButton();
}

function step3ImageFileUrl(operation, slideId, variant, archiveId = '') {
  const params = new URLSearchParams({ variant, t: String(Date.now()) });
  if (archiveId) params.set('archive_id', archiveId);
  return `/api/projects/${encodeURIComponent(operation.projectId)}/slides/${encodeURIComponent(slideId)}/image?${params}`;
}

// A provenance mismatch is reviewable only if the recorded bitmap and
// provider are intact. Show the actual file being adopted and the new text.
async function reviewStep3ExistingImage(slideId, operation) {
  await runStep3ImageWrite(operation, '核对当前图', async () => {
    const [preview, blob] = await Promise.all([
      API.get(`/api/projects/${operation.projectId}/steps/3/images/${encodeURIComponent(slideId)}/change-preview`),
      API.getBinary(step3ImageFileUrl(operation, slideId, 'working')),
    ]);
    if (!step3OperationIsCurrent(operation) || !preview.version) return;
    const {dialog, body, result, submit, note} = createStep3Review('核对后沿用此图', '确认沿用此图');
    dialog.id = 'step3-reconfirm';
    const url = URL.createObjectURL(blob);
    try {
      body.innerHTML = '<img class="step3-review-current" alt="当前工作图"><strong></strong><p></p>';
      body.querySelector('strong').textContent = preview.review_title || step3SlideLabel(slideId);
      body.querySelector('p').textContent = [...new Set(preview.review_text || [])]
        .filter(text => text && text !== preview.review_title).join('  ·  ');
      const image = body.querySelector('img');
      submit.disabled = true;
      image.onload = () => { submit.disabled = false; };
      image.onerror = () => { note.textContent = '无法读取当前图片，请重新上传原图。'; };
      image.src = url;
      dialog.showModal();
      if (!await result || !step3OperationIsCurrent(operation)) return;
      const data = new FormData();
      data.append('slide_id', slideId);
      data.append('file', blob, 'reviewed.png');
      data.append('expected_version', preview.version);
      data.append('disposition', 'reconfirm');
      await API.post(`/api/projects/${operation.projectId}/steps/3/upload`, data);
      if (step3OperationIsCurrent(operation)) await refreshStep3Images(operation.projectId, operation.sessionVersion);
    } finally {
      URL.revokeObjectURL(url);
      dialog.remove();
    }
  });
}

async function openStep3ImageHistory(slideId, operation) {
  await runStep3ImageWrite(operation, '查看原图', async () => {
    const data = await API.get(`/api/projects/${operation.projectId}/steps/3/images/${encodeURIComponent(slideId)}/recovery`);
    if (!step3OperationIsCurrent(operation)) return;
    const { dialog, body, result } = createStep3Review('原图与历史');
    dialog.id = 'step3-image-history';
    const entries = data.current_image_sha256 ? [{ original: data.original }, ...data.items] : data.items;
    let selected = null;
    if (!entries.length) body.textContent = '暂无可用图片，请上传原图。';
    entries.forEach(entry => {
      const archive = entry.archive_id || '';
      const title = archive ? `历史版本 · ${String(entry.created_at || '').replace('T', ' ').slice(0, 19)}` : '当前图片';
      const row = document.createElement('div');
      row.className = 'step3-history-row';
      const working = step3ImageFileUrl(operation, slideId, 'working', archive);
      const original = entry.original && step3ImageFileUrl(operation, slideId, 'original', archive);
      const filename = `${slideId}-${archive ? archive.slice(-6) : 'current'}.${entry.original?.extension || 'png'}`;
      row.innerHTML = `
        <img loading="lazy" alt="工作图">
        <div><strong></strong><small></small></div>
        <a></a>
        ${original ? '<button type="button" class="secondary"></button>' : ''}`;
      row.querySelector('img').src = working;
      row.querySelector('strong').textContent = title;
      row.querySelector('small').textContent = original
        ? `可下载原件 · ${entry.original.width} × ${entry.original.height}`
        : '仅有处理版，无法还原已清除的内容，请重新上传原图。';
      if (archive && (entry.mask_groups || entry.annotation_items)) {
        const saved = document.createElement('small');
        saved.textContent = `已归档：${entry.mask_groups || 0} 组 Mask，${entry.annotation_items || 0} 条勾画。恢复原图不会自动恢复标注。`;
        row.querySelector('div').appendChild(saved);
      }
      const link = row.querySelector('a');
      link.textContent = original ? '下载原图' : '下载处理版';
      link.href = original || working;
      link.download = filename;
      if (original) {
        const button = row.querySelector('button');
        button.textContent = archive ? '从原图恢复' : '重新适配';
        button.onclick = () => {
          selected = {original, filename};
          dialog.close('confirm');
        };
      }
      body.appendChild(row);
    });
    dialog.showModal();
    if (!await result || !selected || !step3OperationIsCurrent(operation)) return;
    const ok = await confirmAction('用原图重新适配',
      `按当前字幕设置将原图放到${step3SlideLabel(slideId)}。如有旧图将存入历史，请重新核对本页标注。`,
      {confirm: '确认适配'});
    if (!ok || !step3OperationIsCurrent(operation)) return;
    const blob = await API.getBinary(selected.original);
    if (!step3OperationIsCurrent(operation)) return;
    const file = new File([blob], selected.filename, {type: 'application/octet-stream'});
    await submitStep3Uploads(operation, [slideId], [file], [{ disposition: 'keep', expected_version: data.version }]);
  });
}

// File modification time is unrelated to a storyboard. Only a visible page
// number is authoritative; ambiguous rows require an explicit user decision.
function step3PageNumber(filename) {
  const stem = String(filename || '').normalize('NFKC').replace(/\.[^.]+$/, '').trim();
  const labelled = stem.match(/(?:^|[\s_.-])第\s*(\d+)\s*页/i)
    || stem.match(/^(?:slide|page|p|幻灯片|图片)[\s_.-]*(\d+)(?!\d)/i)
    || stem.match(/^(\d+)(?=$|[\s_.-]|页)/);
  return labelled ? Number(labelled[1]) : null;
}

function planStep3Upload(files, slots) {
  const missing = slots.flatMap((slot, i) => slot.exists ? [] : [i + 1]);
  return Array.from(files, file => {
    const number = step3PageNumber(file.name);
    const problem = file.size > 20 * 1024 * 1024 ? '超过 20 MB' : !file.size ? '空文件' : '';
    const uniqueGap = number === null && files.length === 1 && missing.length === 1;
    const page = uniqueGap ? missing[0] : number && number <= slots.length ? number : null;
    return {
      file, page: problem ? null : page, problem,
      hint: problem || (uniqueGap ? '仅缺这一页' : number === null ? '未识别页码' : page ? '' : '页码超出范围'),
    };
  }).sort((a, b) => (a.page || Infinity) - (b.page || Infinity)
    || a.file.name.localeCompare(b.file.name, 'zh-CN', { numeric: true }));
}

function step3UploadSummary(rows, slots) {
  const counts = new Map();
  const targets = [];
  const replace = [];
  const pending = rows.filter(row => row.page !== 0 && (!slots[row.page - 1] || row.problem));
  for (const row of rows) {
    const slot = slots[row.page - 1];
    if (!slot || row.problem) continue;
    counts.set(row.page, (counts.get(row.page) || 0) + 1);
    targets.push({file: row.file, slideId: slot.slide_id, overwrite: slot.exists});
    if (slot.exists) replace.push(row.page);
  }
  const duplicates = [...counts.keys()].filter(page => counts.get(page) > 1);
  const missing = slots.flatMap((slot, i) => !slot.exists && !counts.has(i + 1) ? [i + 1] : []);
  return { pending, targets, replace, duplicates, missing };
}

function createStep3Review(title, action) {
  const dialog = document.createElement('dialog');
  dialog.className = 'step3-review';
  dialog.setAttribute('aria-labelledby', 'step3-review-title');
  dialog.innerHTML = `
    <header data-dialog-header>
      <h3 id="step3-review-title"></h3>
      <button type="button" class="icon-button" data-review-close aria-label="关闭">×</button>
    </header>
    <div class="step3-review-body" data-dialog-body></div>
    <footer data-dialog-footer>
      <div class="step3-review-note" role="status" aria-live="polite"></div>
      <button type="button" class="secondary" data-dismiss>${action ? '取消' : '关闭'}</button>
      ${action ? '<button type="button" class="success" data-confirm></button>' : ''}
    </footer>`;
  dialog.querySelector('h3').textContent = title;
  const submit = dialog.querySelector('[data-confirm]');
  if (submit) submit.textContent = action;
  dialog.querySelector('[data-review-close]').onclick = () => dialog.close();
  dialog.querySelector('[data-dismiss]').onclick = () => dialog.close();
  const result = new Promise(resolve => dialog.addEventListener('close', () => {
    dialog.remove();
    resolve(dialog.returnValue === 'confirm');
  }, { once: true }));
  if (submit) submit.onclick = () => dialog.close('confirm');
  document.body.appendChild(dialog);
  return { dialog, result, submit,
    body: dialog.querySelector('.step3-review-body'), note: dialog.querySelector('[role="status"]') };
}

async function reviewStep3BatchUpload(files, slots) {
  const rows = planStep3Upload(files, slots);
  const { dialog, result, body, note, submit } = createStep3Review('核对图片与页码', '确认上传');
  dialog.id = 'step3-upload-review';
  const urls = [];
  const options = slots.map((slot, i) => {
    const title = slidePrompts.find(item => item.slide_id === slot.slide_id)?.title
      || state.slides.find(item => item.slide_id === slot.slide_id)?.main_title || '';
    return `<option value="${i + 1}">第 ${i + 1} 页 · ${escHtml(title)}${slot.exists ? '（已有图）' : ''}</option>`;
  }).join('');
  const list = document.createElement('div');
  list.className = 'step3-review-list';
  body.appendChild(list);
  const controls = rows.map((row, index) => {
    const item = document.createElement('div');
    item.className = 'step3-review-row';
    item.innerHTML = `
      <img alt="" loading="lazy">
      <div class="step3-file-name"><strong></strong><small></small></div>
      <select aria-label="第 ${index + 1} 个文件的目标页">
        <option value="">选择目标页</option><option value="0">跳过此文件</option>
        ${row.problem ? '' : options}
      </select>
      <div class="step3-review-target"></div>`;
    item.querySelector('strong').textContent = row.file.name;
    item.querySelector('small').textContent = row.hint;
    if (!row.problem) {
      const url = URL.createObjectURL(row.file);
      urls.push(url);
      item.querySelector('img').src = url;
    }
    const select = item.querySelector('select');
    select.value = row.page === null ? '' : String(row.page);
    select.onchange = () => {
      row.page = select.value === '' ? null : Number(select.value);
      overwrite.checked = false;
      update();
    };
    list.appendChild(item);
    return { item, select, status: item.querySelector('.step3-review-target') };
  });
  const decisions = document.createElement('div');
  decisions.className = 'step3-review-decisions';
  decisions.innerHTML = `
    <button type="button" class="secondary" data-fill>按文件名顺序补空页</button>
    <label hidden><input type="checkbox" id="step3-allow-overwrite"><span></span></label>`;
  body.after(decisions);
  const fill = decisions.querySelector('[data-fill]');
  const overwrite = decisions.querySelector('input');
  const label = decisions.querySelector('label');
  const names = pages => pages.slice(0, 8).join('、') + (pages.length > 8 ? ' 等' : '');
  let summary;
  function update() {
    summary = step3UploadSummary(rows, slots);
    const { pending, targets, replace, duplicates, missing } = summary;
    rows.forEach((row, i) => {
      const { item, status } = controls[i];
      const duplicate = duplicates.includes(row.page);
      const slot = slots[row.page - 1];
      const warning = duplicate || row.page === null;
      item.dataset.warning = String(warning);
      status.textContent = duplicate ? '页码重复' : row.page === 0 ? '已跳过' : !slot ? '待指定' : slot.exists ? '将覆盖' : '补空页';
      if (slot?.exists && slot.url && !duplicate) {
        const old = document.createElement('img');
        old.src = slot.url;
        old.alt = '将被替换的旧图';
        old.loading = 'lazy';
        status.prepend(old);
      }
    });
    fill.hidden = !pending.some(row => !row.problem) || missing.length === 0;
    label.hidden = replace.length === 0 || duplicates.length > 0;
    label.querySelector('span').textContent = `确认覆盖第 ${names(replace)} 页，旧图存入历史`;
    note.textContent = duplicates.length ? `第 ${names(duplicates)} 页重复，请改页码或跳过。`
      : pending.length ? `还有 ${pending.length} 个文件待指定或跳过。`
      : !targets.length ? '请选择至少一个目标页。'
      : `共 ${targets.length} 张` + (missing.length ? `，仍缺第 ${names(missing)} 页` : '，上传后无缺页');
    submit.disabled = !targets.length || !!pending.length || !!duplicates.length || (replace.length > 0 && !overwrite.checked);
  }
  overwrite.onchange = update;
  fill.onclick = () => {
    const free = [...summary.missing];
    rows.forEach((row, i) => {
      if (row.page !== null || row.problem || !free.length) return;
      row.page = free.shift();
      controls[i].select.value = String(row.page);
    });
    overwrite.checked = false;
    update();
  };
  try {
    update();
    dialog.showModal();
    return await result ? summary.targets : [];
  } finally {
    urls.forEach(url => URL.revokeObjectURL(url));
    dialog.remove();
  }
}

// Preview every mapping before any write. Freeze the reviewed slot versions
// before posting so a later conflict cannot silently redirect the next file.
async function handleStep3BatchUpload(e) {
  const operation = step3BatchSelection ?? step3WorkspaceOperation();
  step3BatchSelection = null;
  const files = Array.from(e.target.files);
  e.target.value = '';
  if (!files.length || !step3CanUseSelection(operation) || !step3ImageOrder.length) return;
  const slots = step3ImageOrder.map(img => ({ ...img }));
  const orderVersion = step3OrderVersion;
  await runStep3ImageWrite(operation, '核对批量图片', async () => {
    const plan = await reviewStep3BatchUpload(files, slots);
    if (!plan.length || !step3OperationIsCurrent(operation)) return;
    const prepared = [];
    for (let start = 0; start < plan.length; start += 4) {
      const part = plan.slice(start, start + 4);
      const checks = await Promise.all(part.map(item => getStep3ReplacementVersion(item.slideId, operation)));
      if (!step3OperationIsCurrent(operation)) return;
      for (const [i, choice] of checks.entries()) {
        if (!choice || choice.hasImage !== part[i].overwrite) {
          showInlineNotice('图片已变化，本次尚未写入。请重新核对目标页。');
          await refreshStep3Images(operation.projectId, operation.sessionVersion);
          return;
        }
        prepared.push(choice);
      }
    }
    if (orderVersion) {
      const latest = await API.get(`/api/projects/${operation.projectId}/steps/3/images`);
      if (!step3OperationIsCurrent(operation)) return;
      if (latest.order_version !== orderVersion) {
        showInlineNotice('分镜或图片已变化，本次尚未写入。请重新核对目标页。');
        await refreshStep3Images(operation.projectId, operation.sessionVersion);
        return;
      }
    }
    await submitStep3Uploads(operation, plan.map(item => item.slideId), plan.map(item => item.file), prepared);
  });
}

async function uploadStep3Files(operation, slideIds, files) {
  await runStep3ImageWrite(operation, step3WriteLabel(slideIds[0], '上传中'), () =>
    submitStep3Uploads(operation, slideIds, files));
}

async function submitStep3Uploads(operation, slideIds, files, prepared = null) {
  const { projectId, sessionVersion } = operation;
  document.querySelector('#step-panel-3 .inline-validation-notice')?.remove();
  step3UploadReport = null;
  const failed = [], fitted = [];
  slideIds.forEach(id => step3UploadingSlides.add(id));
  for (const [index, slideId] of slideIds.entries()) {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) break;
    step3CurrentUploading = slideId;
    renderStep3Grid();
    try {
      const choice = prepared ? prepared[index] : await getStep3ReplacementVersion(slideId, operation);
      if (!step3OperationIsCurrent(operation)) return;
      if (!choice) {
        failed.push(slideId);
        continue;
      }
      if (!prepared && choice.hasImage) {
        const ok = await confirmAction('替换本页图片',
          `将用“${files[index].name}”替换${step3SlideLabel(slideId)}。旧图会存入历史，本页标注需要复核。`,
          {confirm: '确认替换'});
        if (!ok || !step3OperationIsCurrent(operation)) return;
      }
      const formData = new FormData();
      formData.append('slide_id', slideId);
      formData.append('file', files[index]);
      formData.append('disposition', choice.disposition);
      formData.append('expected_version', choice.expected_version);
      const res = await API.post(`/api/projects/${projectId}/steps/3/upload`, formData);
      if (!step3OperationIsCurrent(operation)) return;
      if (res?.success) {
        const target = step3ImageOrder.find(item => item.slide_id === slideId);
        if (target) {
          target.exists = true;
          target.url = res.image_url || `/api/projects/${projectId}/slides/${encodeURIComponent(slideId)}/image?t=${Date.now()}`;
          target.provenance = { valid: true };
        }
        if (res.fitted_for_subtitles) fitted.push(step3ImageOrder.findIndex(img => img.slide_id === slideId) + 1);
      } else failed.push(slideId);
    } catch (error) {
      if (!step3OperationIsCurrent(operation)) return;
      failed.push(slideId);
    } finally {
      if (step3ImageWrite?.operation === operation) {
        step3UploadingSlides.delete(slideId);
        step3CurrentUploading = null;
      }
    }
  }
  if (!step3OperationIsCurrent(operation)) return;
  await refreshStep3Images(projectId, sessionVersion);
  if (!step3OperationIsCurrent(operation)) return;
  await refreshCurrentProjectStatus(3);
  if (step3OperationIsCurrent(operation) && (failed.length || fitted.length)) {
    const text = step3UploadReportText(failed, fitted);
    showInlineNotice(text);
    step3UploadReport = {
      text, fitted, failed: failed.map(id => ({ id, url: step3ImageOrder.find(img => img.slide_id === id)?.url })),
    };
  }
}

function step3UploadReportText(failed, fitted) {
  return [
    failed.length ? `这些页未确认上传成功，请核对：${failed.map(step3SlideLabel).join('、')}。` : '',
    fitted.length ? `第 ${fitted.join('、')} 页已等比缩小以避开字幕，原件可在“原图与历史”中下载。` : '',
  ].join('');
}

function reconcileStep3UploadReport() {
  if (!step3UploadReport) return;
  const notice = document.querySelector('#step-panel-3 .inline-validation-notice');
  if (!notice || notice.textContent !== step3UploadReport.text) {
    step3UploadReport = null;  // Never erase a newer, unrelated warning.
    return;
  }
  const report = step3UploadReport;
  report.failed = report.failed.filter(({id, url}) => {
    const page = step3ImageOrder.find(item => item.slide_id === id);
    return page && (!page.exists || !page.provenance?.valid || page.url === url);
  });
  report.text = step3UploadReportText(report.failed.map(item => item.id), report.fitted);
  if (report.text) notice.textContent = report.text;
  else {
    notice.remove();
    step3UploadReport = null;
  }
}

function applyStep3BatchStatus(job) {
  step3BatchJobId = job?.job_id || null;
  step3BatchGenerating = ['queued', 'running'].includes(job?.status);
  step3BatchStopRequested = Boolean(job?.stop_requested);
  step3BatchTotal = job?.slide_ids.length || 0;
  step3BatchCompleted = job?.outcomes.length || 0;
  step3RunningBatchSlides.clear();
  step3QueuedBatchSlides.clear();
  if (step3BatchGenerating) {
    job.slide_ids.forEach(slideId => step3QueuedBatchSlides.add(slideId));
    job.outcomes.forEach(item => step3QueuedBatchSlides.delete(item.slide_id));
  }
  job?.running_slide_ids.forEach(slideId => step3RunningBatchSlides.add(slideId));
  renderStep3Grid();
}

async function pollStep3Batch(projectId, sessionVersion) {
  clearTimeout(step3BatchPollTimer);
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  const wasActive = step3BatchGenerating;
  const previousCompleted = step3BatchCompleted;
  try {
    const { job } = await API.get(`/api/projects/${projectId}/steps/3/image-batch`, {
      silent: true, timeoutMs: 8000,
    });
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    const pendingJobId = step3PendingBatchRequest
      ? `imgbatch_${step3PendingBatchRequest.request_id.replaceAll('-', '')}`
      : null;
    if (job && job.job_id === pendingJobId) step3PendingBatchRequest = null;
    applyStep3BatchStatus(job);
    if (step3BatchCompleted > previousCompleted || (wasActive && !step3BatchGenerating)) {
      await refreshStep3Images(projectId, sessionVersion);
    }
    if (wasActive && !step3BatchGenerating) {
      if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
      await refreshCurrentProjectStatus(3);
      const failed = job?.outcomes.filter(item => !item.success) || [];
      if (isCurrentWorkspaceProject(projectId, sessionVersion) && job?.error) {
        const pages = failed.map(item => step3SlideLabel(item.slide_id)).join('、');
        showToast(pages ? `${job.error}：${pages}` : job.error, 6000);
      }
    }
  } catch (_) {
    // Retry observing active jobs when the browser reconnects.
  }
  if (isCurrentWorkspaceProject(projectId, sessionVersion) && step3BatchGenerating) {
    step3BatchPollTimer = setTimeout(() => pollStep3Batch(projectId, sessionVersion), 1500);
  }
}

function makeStep3RequestId() {
  // getRandomValues also works for a local deployment over HTTP.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  return Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('');
}

// Existing images are never an implicit paid rerun. The reviewed slot
// version is checked by the service even if another tab changes the project.
async function reviewStep3BatchGeneration(slots, version) {
  const missing = slots.filter(item => !item.exists);
  const existing = slots.length - missing.length;
  const { dialog, body, note, submit, result } = createStep3Review('选择批量生图范围', '只补缺图');
  dialog.id = 'step3-batch-review';
  const pages = slots.flatMap((item, i) => !item.exists ? [i + 1] : []);
  const pageLabel = pages.length ? `第 ${pages.slice(0, 12).join('、')}${pages.length > 12 ? ' 等' : ''} 页缺图` : '所有页面已有图片';
  body.innerHTML = `<p>${pageLabel}。默认保留已有的 ${existing} 张图片和标注。</p>
    <div class="step3-review-decisions">
      <label><input id="step3-batch-replace" type="checkbox">重新生成全部 ${slots.length} 页，替换 ${existing} 张已有图片</label>
    </div>
    <p>重绘会调用生图服务，可能产生费用。旧图与标注会归档；新图不自动沿用旧标注，需重新确认并复核 Mask 与勾画。</p>`;
  const replace = body.querySelector('#step3-batch-replace');
  const update = () => {
    submit.disabled = replace.checked ? !version : !missing.length;
    submit.textContent = replace.checked ? `确认重绘 ${slots.length} 页` : missing.length ? `只补 ${missing.length} 页` : '无缺图';
    submit.classList.toggle('danger', replace.checked);
    submit.classList.toggle('success', !replace.checked);
    note.textContent = replace.checked
      ? (version ? `将重绘 ${slots.length} 页，不保留现有图作为当前图。` : '图片版本未加载，请刷新后重试。')
      : missing.length ? `只生成缺图的 ${missing.length} 页。` : '无需生图，可直接取消。';
  };
  replace.addEventListener('change', update);
  update();
  dialog.showModal();
  dialog.querySelector('[data-dismiss]').focus();
  if (!await result || submit.disabled) return null;
  return {
    slide_ids: (replace.checked ? slots : missing).map(item => item.slide_id),
    replace_existing: replace.checked,
    expected_order_version: version || null,
  };
}

async function generateAllStep3Images() {
  const operation = step3WorkspaceOperation();
  const {projectId, sessionVersion} = operation;
  if (!projectId || step3ImageManagementBusy() || !step3ImageOrder.length) return;
  const slots = step3ImageOrder.map(item => ({...item}));
  const version = step3OrderVersion;
  if (step3PendingBatchRequest) {
    const pending = step3PendingBatchRequest;
    const ok = await confirmAction('核对上次批量生图任务',
      `上次${pending.replace_existing ? '重绘' : '补图'} ${pending.slide_ids.length} 页的提交结果未知。将按原请求查询；若未提交，会按上次确认的范围执行。`,
      {confirm: '按原请求重试'});
    if (!ok || !step3OperationIsCurrent(operation) || step3ImageManagementBusy() || pending !== step3PendingBatchRequest) return;
  } else {
    const selection = slots.some(item => item.exists)
      ? await reviewStep3BatchGeneration(slots, version)
      : {slide_ids: slots.map(item => item.slide_id), replace_existing: false, expected_order_version: version || null};
    if (!selection || !step3OperationIsCurrent(operation) || step3ImageManagementBusy() || step3PendingBatchRequest) return;
    if (version !== step3OrderVersion) return showInlineNotice('分镜或图片已变化，请重新核对生图范围。');
    step3PendingBatchRequest = { request_id: makeStep3RequestId(), ...selection };
  }
  step3BatchJobId = null;
  step3BatchGenerating = true;
  step3BatchStopRequested = false;
  step3BatchCompleted = 0;
  step3BatchTotal = step3PendingBatchRequest.slide_ids.length;
  step3PendingBatchRequest.slide_ids.forEach(id => step3QueuedBatchSlides.add(id));
  renderStep3Grid();
  try {
    const job = await API.post(
      `/api/projects/${projectId}/steps/3/image-batch`, step3PendingBatchRequest,
      { silent: true, timeoutMs: 10000 }
    );
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    step3PendingBatchRequest = null;
    applyStep3BatchStatus(job);
    if (!step3BatchGenerating) {
      await refreshStep3Images(projectId, sessionVersion);
      if (job.error && isCurrentWorkspaceProject(projectId, sessionVersion)) showToast(job.error, 6000);
    }
  } catch (error) {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (error.status >= 400 && error.status < 500) step3PendingBatchRequest = null;
    if (error.status === 409) await refreshStep3Images(projectId, sessionVersion).catch(() => {});
    if (isCurrentWorkspaceProject(projectId, sessionVersion)) showToast(error.message, 6000);
  }
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  if (!step3BatchJobId) {
    step3BatchGenerating = false;
    step3QueuedBatchSlides.clear();
  }
  renderStep3Grid();
  await pollStep3Batch(projectId, sessionVersion);
}

// Keep the exact request across a network retry in this tab. A second deliberate
// generation has a new key; looking up a previous attempt must never have one.
function step3CandidateRequestKey(projectId, slideId) {
  return `ppt-studio:step3-candidate:${projectId}:${slideId}`;
}

function readStep3CandidateRequest(projectId, slideId) {
  const key = step3CandidateRequestKey(projectId, slideId);
  if (step3CandidateRequests.has(key)) return step3CandidateRequests.get(key);
  try {
    const stored = JSON.parse(sessionStorage.getItem(key) || 'null');
    if (stored && typeof stored.prompt === 'string' && /^[a-f0-9]{32}$/.test(stored.id)) {
      step3CandidateRequests.set(key, stored);
      return stored;
    }
  } catch (_) { /* Storage can be disabled; the in-memory guard still applies. */ }
  return null;
}

function writeStep3CandidateRequest(projectId, slideId, request) {
  const key = step3CandidateRequestKey(projectId, slideId);
  if (request) step3CandidateRequests.set(key, request);
  else step3CandidateRequests.delete(key);
  try {
    if (request) sessionStorage.setItem(key, JSON.stringify(request));
    else sessionStorage.removeItem(key);
  } catch (_) { /* Storage can be disabled. */ }
}

function updateStep3CandidateGenerateLabel(projectId, slideId) {
  const node = document.getElementById('step3-generate-label');
  if (!node) return;
  const pending = readStep3CandidateRequest(projectId, slideId);
  node.textContent = pending?.outcomeUnknown ? '核对并重新生成' : pending ? '查看上次结果' : '立即 AI 生成';
}

async function generateStep3Image() {
  const operation = step3WorkspaceOperation();
  const { projectId } = operation;
  if (!step3OperationIsCurrent(operation) || step3ImageManagementBusy()) return;
  const slideId = document.getElementById('step3-slide-id-label').innerText;
  const button = document.getElementById('step3-btn-generate');
  if (step3GeneratingSlides.has(slideId) || button.disabled) return;
  let request = readStep3CandidateRequest(projectId, slideId);
  button.disabled = true;
  let generated = false;
  let dispatched = false;
  try {
    if (request?.outcomeUnknown) {
      const retry = await confirmAction('上一次生图结果尚未确认', '请先核对上游生图记录。重新生成会提交新请求，可能再次计费。要重新生成吗？', {
        confirm: '重新提交生图', cancel: '暂不重试',
      });
      if (!retry || !step3OperationIsCurrent(operation) || step3ImageManagementBusy() || document.getElementById('step3-slide-id-label').innerText !== slideId) return;
      request = null;
    }
    if (!request) {
      const basePrompt = document.getElementById('step3-prompt-input').value.trim();
      const userPrompt = document.getElementById('step3-prompt-additions').value.trim();
      const prompt = [basePrompt, userPrompt ? `本次生成要求：
${userPrompt}` : ''].filter(Boolean).join('\n\n');
      if (!prompt) {
        showFieldError(document.getElementById('step3-prompt-additions'), '请填写生图提示词或本次修改要求');
        return;
      }
      request = {id:makeStep3RequestId(), prompt};
    }
    writeStep3CandidateRequest(projectId, slideId, request);
    resetStep3CandidateRepair();
    step3CandidateReady = false;
    step3CandidateSlideId = '';
    step3GeneratingSlides.set(slideId, operation);
    dispatched = true;
    renderStep3Grid();
    document.getElementById('step3-preview-label').innerText = 'AI 图片生成中';
    document.getElementById('step3-candidate-status').style.display = 'none';
    document.getElementById('step3-btn-apply-candidate').style.display = 'none';
    document.getElementById('step3-preview-box').innerHTML = step3GeneratingPreviewHtml();
    const formData = new FormData();
    formData.append('slide_id', slideId);
    formData.append('prompt', request.prompt);
    formData.append('preview', 'true');
    formData.append('idempotency_key', request.id);
    const res = await API.post(`/api/projects/${projectId}/steps/3/generate`, formData, { timeoutMs: 960000, silent: true });
    if (!res.success) return;
    if (!step3OperationIsCurrent(operation)) return;
    const activeSlideId = document.getElementById('step3-slide-id-label').innerText;
    const modalOpen = document.getElementById('modal-step3-ai').style.display === 'flex';
    if (!modalOpen || activeSlideId !== slideId) return;
    writeStep3CandidateRequest(projectId, slideId, null);
    resetStep3CandidateRepair();
    step3CandidateReady = true;
    step3CandidateSlideId = slideId;
    generated = true;
    document.getElementById('step3-preview-label').innerText = 'AI 候选图片预览';
    document.getElementById('step3-candidate-status').style.display = 'inline-flex';
    renderStep3EditorPreview(res.candidate_url, 'AI 候选图片', refreshStep3RepairControls);
    document.getElementById('step3-btn-apply-candidate').style.display = 'inline-flex';
    bindStep3CandidateRepair(res);
    refreshStep3RepairControls();
  } catch(error) {
    const code = error?.body?.detail?.code;
    const upstreamUnknown = ['image_submission_outcome_unknown', 'OPERATION_OUTCOME_UNKNOWN',
      'IDEMPOTENCY_EXPIRED', 'IDEMPOTENCY_CONFLICT'].includes(code);
    if (upstreamUnknown && request) writeStep3CandidateRequest(projectId, slideId, {...request, outcomeUnknown: true});
    else if (error?.status && error.status < 500 && code !== 'OPERATION_IN_PROGRESS') writeStep3CandidateRequest(projectId, slideId, null);
    if (!step3OperationIsCurrent(operation)) return;
    const message = upstreamUnknown ? '上一次生图结果尚未确认，已停止自动重发。'
      : code === 'OPERATION_IN_PROGRESS' ? '上一次请求仍在生成，请稍后查看。'
        : !error?.status || error.status >= 500 ? '暂未收到生图结果，请查看上次结果，不要重复提交。'
          : String(error.message || '图片生成失败');
    showToast(message);
  } finally {
    if (step3GeneratingSlides.get(slideId) === operation) {
      step3GeneratingSlides.delete(slideId);
      button.disabled = false;
      if (!step3OperationIsCurrent(operation) && state.currentStep === 3 && isCurrentWorkspaceProject(projectId, workspaceNavigationVersion)) {
        // 离开步骤后又回到本项目，释放原任务占位，不能把候选图应用到新会话。
        renderStep3Grid();
        await refreshStep3Images(projectId, workspaceNavigationVersion).catch(() => {});
      }
    }
    if (step3OperationIsCurrent(operation)) {
      button.disabled = false;
      updateStep3CandidateGenerateLabel(projectId, slideId);
      if (dispatched) {
        renderStep3Grid();
        const activeSlideId = document.getElementById('step3-slide-id-label').innerText;
        const modalOpen = document.getElementById('modal-step3-ai').style.display === 'flex';
        if (!generated && modalOpen && activeSlideId === slideId) {
          const image = step3ImageOrder.find(item => item.slide_id === slideId);
          document.getElementById('step3-preview-label').innerText = '当前图片预览';
          renderStep3EditorPreview(image?.exists ? image.url : '', '当前图片');
        }
      }
    }
  }
}

async function applyStep3Candidate() {
  const operation = step3WorkspaceOperation();
  const applyButton = document.getElementById('step3-btn-apply-candidate');
  const slideId = document.getElementById('step3-slide-id-label').innerText;
  if (!step3OperationIsCurrent(operation) || applyButton.disabled || !step3CandidateReady || step3CandidateSlideId !== slideId) return;
  const repairPayload = step3CandidateApplyVersions();
  if (!repairPayload) return;
  await runStep3ImageWrite(operation, step3WriteLabel(slideId, '应用候选图中'), async () => {
    const controls = [applyButton, document.getElementById('step3-btn-generate'),
      document.getElementById('step3-repair-only-region'), document.getElementById('step3-repair-clear')].filter(Boolean);
    const enabled = controls.filter(control => !control.disabled);
    enabled.forEach(control => { control.disabled = true; });
    try {
      // 出错时保留候选图、选区和它们的版本；API 的 409/超时提示只显示一次。
      const res = await API.post(
        `/api/projects/${operation.projectId}/steps/3/apply-candidate`,
        { slide_id: slideId, disposition: 'keep', ...repairPayload }
      ).catch(() => null);
      if (res?.success && step3OperationIsCurrent(operation)) {
        await refreshStep3Images(operation.projectId, operation.sessionVersion);
        if (!step3OperationIsCurrent(operation)) return;
        await refreshCurrentProjectStatus(3);
        if (step3OperationIsCurrent(operation) && step3CandidateSlideId === slideId) closeStep3AIModal();
      }
    } finally {
      if (step3ImageWrite?.operation === operation) enabled.forEach(control => { control.disabled = false; });
    }
  });
}

window.applyStep3Candidate = applyStep3Candidate;

async function confirmStep3Images() {
  const operation = step3WorkspaceOperation();
  await runStep3ImageWrite(operation, '正在确认图片', async () => {
    const res = await API.post(`/api/projects/${operation.projectId}/steps/3/confirm`);
    if (res.success && step3OperationIsCurrent(operation)) {
      await refreshCurrentProjectStatus(5);
      if (step3OperationIsCurrent(operation)) navigateToStep(5);
    }
  });
}


function resetStep3CandidateRepair() {
  step3RepairRegion = null;
  step3CandidateVersions = null;
  const input = document.getElementById('step3-repair-only-region');
  const control = document.getElementById('step3-repair-control');
  if (input) input.checked = false;
  if (control) control.style.display = 'none';
  const label = document.getElementById('step3-apply-label');
  if (label) label.textContent = '替换原图';
  document.getElementById('step3-repair-selection')?.remove();
  const hint = document.getElementById('step3-repair-instructions');
  if (hint) hint.hidden = true;
}

function step3CandidateApplyVersions() {
  if (!step3CandidateVersions) return null;
  if (!document.getElementById('step3-repair-only-region')?.checked) return { ...step3CandidateVersions };
  if (!step3RepairRegion) {
    showToast('请先在候选图片上拖动框选修复区域。');
    return null;
  }
  return { regions: [step3RepairRegion], ...step3CandidateVersions };
}

function bindStep3CandidateRepair(result) {
  if (!result.candidate_sha256) return;
  step3CandidateVersions = {
    expected_image_sha256: result.image_sha256 ?? null,
    expected_candidate_sha256: result.candidate_sha256,
    expected_version: result.change_version || '',
  };
  if (!result.image_sha256) return;
  const box = document.getElementById('step3-preview-box');
  const img = box?.querySelector('img');
  const input = document.getElementById('step3-repair-only-region');
  const control = document.getElementById('step3-repair-control');
  if (!img || !input || !control) return;
  control.style.display = 'flex';
  const selection = document.createElement('div');
  selection.id = 'step3-repair-selection';
  selection.className = 'step3-repair-selection';
  box.appendChild(selection);
  let start = null;
  function point(event) {
    const rect = img.getBoundingClientRect();
    const scale = Math.min(rect.width / img.naturalWidth, rect.height / img.naturalHeight);
    if (!Number.isFinite(scale) || scale <= 0) return null;
    const left = rect.left + (rect.width - img.naturalWidth * scale) / 2;
    const top = rect.top + (rect.height - img.naturalHeight * scale) / 2;
    return { x: Math.max(0, Math.min(img.naturalWidth, (event.clientX - left) / scale)),
      y: Math.max(0, Math.min(img.naturalHeight, (event.clientY - top) / scale)), left, top, scale };
  }
  const clear = () => {
    step3RepairRegion = null;
    selection.style.display = 'none';
    refreshStep3RepairControls();
  };
  const reset = document.getElementById('step3-repair-clear');
  if (reset) reset.onclick = clear;
  input.onchange = () => {
    clear();
    img.style.cursor = input.checked ? 'crosshair' : '';
    img.style.touchAction = input.checked ? 'none' : '';
    const label = document.getElementById('step3-apply-label');
    if (label) label.textContent = input.checked ? '应用框选区域' : '替换原图';
    refreshStep3RepairControls();
  };
  img.ondragstart = () => false;
  img.onpointerdown = event => {
    if (input.disabled || !input.checked || (event.pointerType === 'mouse' && event.button !== 0)) return;
    start = point(event);
    if (start) { clear(); event.preventDefault(); img.setPointerCapture(event.pointerId); }
  };
  img.onpointermove = event => {
    if (!start) return;
    const end = point(event);
    if (!end) return;
    const region = [Math.floor(Math.min(start.x, end.x)), Math.floor(Math.min(start.y, end.y)),
      Math.ceil(Math.max(start.x, end.x)), Math.ceil(Math.max(start.y, end.y))];
    step3RepairRegion = region[2] > region[0] && region[3] > region[1] ? region : null;
    const parent = box.getBoundingClientRect();
    Object.assign(selection.style, { display: step3RepairRegion ? 'block' : 'none',
      left: `${end.left - parent.left + region[0] * end.scale}px`, top: `${end.top - parent.top + region[1] * end.scale}px`,
      width: `${(region[2] - region[0]) * end.scale}px`, height: `${(region[3] - region[1]) * end.scale}px` });
  };
  img.onpointerup = () => { start = null; refreshStep3RepairControls(); };
  img.onpointercancel = () => { start = null; clear(); };
}
