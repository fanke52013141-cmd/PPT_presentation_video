// Project workspace entry/exit, AI-mode switching, stepper state, and step data routing.
// Shared state/API/flow helpers live in ui_foundation.js / workflow_state.js / api_client.js; step implementations live in their owner modules.

// ==================== 项目管理与系统设置逻辑 ====================

// ==================== 工作区视图控制逻辑 ====================

let workspaceNavigationVersion = 0;
let workspaceTransitionIntent = 0;
let workspaceEntryGeneration = 0;
let workspaceStepRequest = 0;
// A repair link carries stable page identity and a return path only within
// the active project. It never stores edits and never starts an export.
let workspaceRepair = null;

function notifyWorkspaceLifecycle(type, project, generateVideo = false) {
  if (project?.id) document.dispatchEvent(new CustomEvent(`ppt:workspace-${type}`, {
    detail: { projectId: String(project.id), generateVideo },
  }));
}

let aiModeWorkspaceSession = 0;
let aiModeWrite = null;

function isCurrentWorkspaceProject(projectId, sessionVersion = workspaceNavigationVersion) {
  return Boolean(
    projectId
    && state.currentProject?.id === projectId
    && workspaceNavigationVersion === sessionVersion
    && document.body.classList.contains('workspace-open')
  );
}

// Each editor decides whether it owns pending work. Save before mutating
// navigation state; on failure the editor and its draft must stay available.
async function flushProjectPendingEdits({ allowDiscard = false, skipStep2 = false } = {}) {
  if (!state.currentProject) return true;
  const flushers = [
    skipStep2 ? null : window.flushStep2PendingSaves,
    window.PPTStudio?.flushStep5PendingEdits,
    window.flushStep6PendingEdits,
  ];
  for (const flush of flushers) {
    if (typeof flush !== 'function') continue;
    try {
      if ((await flush()) === true) continue;
    } catch (error) {
      console.warn('Cannot save current workspace draft:', error);
    }
    showToast('当前修改保存失败，已保留草稿。请重试保存后再离开。');
    if (!allowDiscard) return false;
    return (await window.confirmAction?.('放弃未保存的修改？',
      '保存未完成。你可以留在这里重试；继续离开只放弃当前工作区尚未保存的修改。',
      { confirm: '放弃并离开', cancel: '继续编辑', danger: true })) === true;
  }
  return true;
}

function resetProjectScopedAsyncUi() {
  ++workspaceStepRequest;
  workspaceRepair = null;
  document.getElementById('workspace-navigation-error')?.remove?.();
  document.getElementById('workspace-repair-return')?.remove?.();
  clearTimeout(state.step2AutoSaveTimer);
  state.step2AutoSaveTimer = null;
  clearTimeout(state.step6AutoSaveTimer);
  state.step6AutoSaveTimer = null;
  if (typeof resetStep2ScriptState === 'function') resetStep2ScriptState();
  if (typeof stopStep8RenderPolling === 'function') stopStep8RenderPolling();
  if (typeof stopStep8PptxPolling === 'function') stopStep8PptxPolling();
  window.DigitalHumanPanel?.resetProjectState?.();
  if (typeof resetStep3ProjectState === 'function') resetStep3ProjectState();
  if (typeof resetStep6ProjectState === 'function') resetStep6ProjectState();
  if (typeof window.resetAnnotationsProjectState === 'function') resetAnnotationsProjectState();
  const scriptButton = document.getElementById('step2-btn-generate-script');
  if (scriptButton) scriptButton.disabled = false;
  const visualButton = document.getElementById('step2-btn-generate-visual');
  if (visualButton) visualButton.disabled = false;
  const articleButton = document.getElementById('step1-btn-submit');
  if (articleButton) {
    articleButton.disabled = false;
    articleButton.innerHTML = '进入分镜规划';
  }
  // TTS 轮询最长可达 30 分钟,其 finally 的按钮恢复受 ownership 守卫保护,
  // 切换项目后会被跳过;这里无条件恢复四个持久 DOM 按钮,避免跨项目永久禁用。
  for (const buttonId of ['step7-btn-synthesize', 'step6-btn-save-and-tts', 'step6-btn-audio-confirm-next', 'step7-btn-force-all']) {
    const button = document.getElementById(buttonId);
    if (button) button.disabled = false;
  }
  // 共享 state 的项目级数据必须一并复位:残留旧项目的 slides 会让新项目
  // Step 3 沿用旧 slide_id 提交生图;残留旧合约 sha 会让新项目首次保存
  // 合约带上错误的 expected_contract_sha256 而必然 409。
  state.slides = [];
  state.activeSlideIndex = 0;
  state.step2ContractSha256 = null;
}

// 画布比例以 CSS 变量下发到根节点，供 style.css 中所有跟随项目画布的
// 预览容器（Mask 画布、字幕预览、Step3 预览、视频预览等）统一继承。
function syncProjectCanvasCssVars(project = state.currentProject) {
  const root = document.documentElement;
  if (!project) {
    root.style.removeProperty('--project-aspect-ratio');
    root.style.removeProperty('--project-aspect-ratio-scale');
    return;
  }
  const geometry = typeof getProjectCanvasGeometry === 'function'
    ? getProjectCanvasGeometry(project)
    : { width: 1920, height: 1080, aspectRatio: '1920 / 1080' };
  root.style.setProperty('--project-aspect-ratio', geometry.aspectRatio);
  root.style.setProperty('--project-aspect-ratio-scale', String(geometry.width / geometry.height));
}

// 离开勾画页前完成可保存的笔迹；任何仍失败/冲突的草稿留在原页，
// 避免项目切换时由 resetAnnotationsProjectState() 清空未保存内容。
async function guardArticleNavigation() {
  if (normalizeVisibleStep(state.currentStep) !== 1 || !state.currentProject) return true;
  return (await window.guardStep1DraftBeforeLeaving?.()) !== false;
}

async function guardAnnotationNavigation() {
  if (!document.body.classList.contains('workspace-open')
      || normalizeVisibleStep(state.currentStep) !== 10) return true;
  if (window.AnnotationTimeline?.canLeave() === false) return false;
  try {
    await window.flushAnnotationsSave?.();
  } catch (error) {
    if (typeof showToast === 'function') showToast('勾画标注保存失败，请重试后离开。');
    return false;
  }
  if (window.AnnotationTimeline?.hasUnsaved?.() === true) {
    if (typeof showToast === 'function') showToast('勾画标注尚未保存，请修正或重试。');
    return false;
  }
  return true;
}

async function enterWorkspace(projectId, { generateVideo = false } = {}) {
  const intent = ++workspaceTransitionIntent;
  if (!(await guardAnnotationNavigation()) || intent !== workspaceTransitionIntent) return false;
  // Keep the original workspace intact until the new project's metadata is
  // available and edits made while fetching it have also been saved.
  let project;
  try {
    project = await API.get(`/api/projects/${projectId}`);
  } catch (error) {
    // 独立视频与课程内视频使用同一项目接口。网络中断或项目已在其他
    // 窗口删除时，不让未捕获异常叠在目录上；重新拉取目录清除陈旧项。
    if (intent !== workspaceTransitionIntent) return false;
    if (typeof window.showToast === 'function') {
      window.showToast('无法打开该视频，已刷新项目列表。');
    }
    if (typeof window.loadProjects === 'function') window.loadProjects();
    return false;
  }
  if (intent !== workspaceTransitionIntent || !(await guardArticleNavigation())
      || !(await guardAnnotationNavigation()) || !(await flushProjectPendingEdits({ allowDiscard: true }))
      || intent !== workspaceTransitionIntent) return false;
  const entryVersion = ++workspaceNavigationVersion;
  ++aiModeWorkspaceSession;
  const entryGeneration = ++workspaceEntryGeneration;
  const ownsEntry = () => workspaceEntryGeneration === entryGeneration && isCurrentWorkspaceProject(String(project.id));
  const previousProject = state.currentProject;
  state.currentProject = null;
  notifyWorkspaceLifecycle('closed', previousProject);
  resetProjectScopedAsyncUi();
  resetStep5ProjectState();
  state.currentProject = project;
  syncProjectCanvasCssVars(project);
  const visibleStep = resolveProjectVisibleStep(project);

  // 顶栏切换
  document.getElementById('project-info-header').style.display = 'flex';
  document.getElementById('current-project-name').innerText = project.name;
  const btnBackHome = document.getElementById('btn-back-home');
  if (btnBackHome) btnBackHome.hidden = false;
  applyProjectAiMode(project.ai_mode || 'auto');
  renderProductionModeSummary(project);

  // 页面切换
  document.getElementById('page-home').style.display = 'none';
  const workspace = document.getElementById('page-workspace');
  workspace.style.display = 'flex';
  // Panels are shared DOM nodes. The previous project's inputs must not
  // accept a keystroke while the new project's editor owns no loaded plan.
  workspace.inert = true;
  workspace.setAttribute('aria-busy', 'true');
  document.body.classList.add('workspace-open');

  try {
    if (typeof window.loadAnnotationWorkflowState === 'function') {
      try {
        await window.loadAnnotationWorkflowState(projectId);
      } catch (error) {
        console.error('annotation workflow state restore failed:', error);
      }
    }
    if (!ownsEntry()) return false;
    if (entryVersion === workspaceNavigationVersion) {
      updateStepperUI(visibleStep, project.step_status);
      if (!(await navigateToStep(visibleStep, { initial: true }))) return false;
    }
  } catch (error) {
    if (!ownsEntry()) return false;
    showToast(`工作区内容加载失败：${error.message || error}`);
    return false;
  } finally {
    if (ownsEntry()) {
      workspace.inert = false;
      workspace.removeAttribute('aria-busy');
    }
  }
  if (!ownsEntry()) return false;
  // Only the explicit “创建并生成视频” action grants this single entry a launch.
  // Opening an existing project (including after a refresh) is read-only.
  notifyWorkspaceLifecycle('opened', project, generateVideo === true);
  return true;
}

async function exitWorkspace() {
  const intent = ++workspaceTransitionIntent;
  if (!(await guardArticleNavigation()) || !(await guardAnnotationNavigation())
      || !(await flushProjectPendingEdits({ allowDiscard: true })) || intent !== workspaceTransitionIntent) return false;
  document.querySelector('#annotation-range audio')?.pause();
  const previousProject = state.currentProject;
  ++workspaceNavigationVersion;
  ++aiModeWorkspaceSession;
  ++workspaceEntryGeneration;
  state.currentProject = null;
  notifyWorkspaceLifecycle('closed', previousProject);
  resetProjectScopedAsyncUi();
  resetStep5ProjectState();
  document.getElementById('project-info-header').style.display = 'none';
  const btnBackHome = document.getElementById('btn-back-home');
  if (btnBackHome) btnBackHome.hidden = true;
  document.getElementById('ai-mode-segment').style.display = 'none';
  document.getElementById('project-production-mode')?.remove();
  const workspace = document.getElementById('page-workspace');
  workspace.style.display = 'none';
  workspace.inert = false;
  workspace.removeAttribute('aria-busy');
  document.body.classList.remove('workspace-open');
  document.body.classList.remove('mode-manual');
  document.body.classList.remove('mode-auto');
  document.getElementById('page-home').style.display = 'block';

  syncProjectCanvasCssVars(null);
  loadProjects();
  return true;
}

function syncAiModeButtons() {
  const pendingHere = aiModeWrite?.projectId === state.currentProject?.id
    && aiModeWrite?.session === aiModeWorkspaceSession;
  for (const id of ['btn-ai-mode-auto', 'btn-ai-mode-manual']) {
    const button = document.getElementById(id);
    if (button) button.disabled = pendingHere;
  }
}

function applyProjectAiMode(aiMode) {
  syncAiModeButtons();
  const mode = (aiMode || 'auto').toLowerCase() === 'manual' ? 'manual' : 'auto';
  document.body.classList.remove('mode-manual', 'mode-auto');
  document.body.classList.add(mode === 'manual' ? 'mode-manual' : 'mode-auto');
  const generate = document.getElementById('step1-btn-generate-video');
  if (generate) generate.hidden = mode === 'manual';
  const plan = document.getElementById('step1-btn-submit');
  plan?.classList.toggle('ws-primary', mode === 'manual');
  plan?.classList.toggle('success', mode === 'manual');
  plan?.classList.toggle('secondary', mode !== 'manual');
  const segment = document.getElementById('ai-mode-segment');
  if (segment) {
    segment.style.display = (document.body.classList.contains('workspace-open') && Number(state.currentStep) === 2) ? 'inline-flex' : 'none';
    const autoBtn = document.getElementById('btn-ai-mode-auto');
    const manualBtn = document.getElementById('btn-ai-mode-manual');
    if (autoBtn && manualBtn) {
      const activeCls = 'ai-mode-segment-btn-active';
      autoBtn.classList.toggle(activeCls, mode !== 'manual');
      manualBtn.classList.toggle(activeCls, mode === 'manual');
      autoBtn.setAttribute('aria-pressed', String(mode !== 'manual'));
      manualBtn.setAttribute('aria-pressed', String(mode === 'manual'));
    }
  }
  if (state.currentProject) {
    state.currentProject.ai_mode = mode;
  }
}

// The current segmented control is the single entry. A reply may only
// update the accepted workspace session which submitted it.
async function setProjectAiMode(mode) {
  const projectId = state.currentProject?.id;
  const session = aiModeWorkspaceSession;
  const stillHere = () => session === aiModeWorkspaceSession
    && isCurrentWorkspaceProject(projectId);
  if (!stillHere()) return;
  const target = (mode || 'auto').toLowerCase() === 'manual' ? 'manual' : 'auto';
  const current = (state.currentProject.ai_mode || 'auto').toLowerCase();
  if (current === target || (aiModeWrite?.projectId === projectId && aiModeWrite?.session === session)) return;
  const action = { projectId, session };
  const step = normalizeVisibleStep(state.currentStep);
  aiModeWrite = action;
  syncAiModeButtons();
  try {
    const res = await API.put(`/api/projects/${projectId}/ai-mode`, { ai_mode: target }, { silent: true });
    if (aiModeWrite !== action || !stillHere()) return;
    if (!res?.success) throw new Error(res?.message || '没有收到保存确认');
    applyProjectAiMode(res.ai_mode || target);
    showToast(`已切换为${target === 'manual' ? '手动' : '自动'}模式`);
    if (step === normalizeVisibleStep(state.currentStep)) await navigateToStep(step);
  } catch (error) {
    if (aiModeWrite === action && stillHere()) {
      showToast(`切换 AI 模式失败：${error.message || '请重试'}`);
    }
  } finally {
    if (aiModeWrite === action) {
      aiModeWrite = null;
      if (stillHere()) syncAiModeButtons();
    }
  }
}
window.setProjectAiMode = setProjectAiMode;

function renderProductionModeSummary(project = state.currentProject) {
  // 制作方式已在创建项目时确定，工作区不再用顶部标签重复展示。
  // 清理热更新前残留的节点，避免用户看到无操作价值的状态胶囊。
  document.getElementById('project-production-mode')?.remove();
}


// [一键进度同步 20260912] 一键生成运行时，左侧步骤条实时挂"进行中"标记：
// markStepperRunningStep 由一键轮询调用；updateStepperUI 每次重建步骤条后
// 重新应用标记，保证导航/刷新不会抹掉进行中指示。
let stepperRunningStep = null;
let stepperRunningLabel = '';

function applyStepperRunningMark() {
  document.querySelectorAll('.step-item').forEach(item => {
    item.classList.remove('one-click-running');
    item.querySelectorAll('.step-running-tag').forEach(tag => tag.remove());
  });
  if (!stepperRunningStep) return;
  const item = document.querySelector(`.step-item[data-step="${stepperRunningStep}"]`);
  if (!item) return;
  item.classList.add('one-click-running');
  const badge = item.querySelector('.step-status-tag');
  if (badge) badge.textContent = '进行中';
  // The active-step color and status dot already communicate progress.  A
  // second floating stage label (for example “生成分镜”) makes the narrow
  // sidebar look like a tooltip and obscures the following row.
}

function markStepperRunningStep(step, label) {
  const normalized = Number(step) || null;
  const normalizedLabel = String(label || '').trim();
  if (normalized === stepperRunningStep && normalizedLabel === stepperRunningLabel) return;
  stepperRunningStep = normalized;
  stepperRunningLabel = normalizedLabel;
  updateStepperUI(state.currentStep, state.currentProject?.step_status || {});
}

window.markStepperRunningStep = markStepperRunningStep;

function updateStepperUI(currentStep, stepStatus) {
  const activeStep = normalizeVisibleStep(currentStep);
  const context = projectFlowContext();
  const stepItems = document.querySelectorAll('.step-item');
  stepItems.forEach(item => {
    const step = parseInt(item.dataset.step);
    item.className = 'step-item'; // 重置
    item.querySelectorAll('.step-status-tag').forEach(badge => badge.remove());
    item.querySelectorAll('.step-running-tag').forEach(badge => badge.remove());
    item.classList.remove('one-click-running');

    if (step === activeStep) {
      item.classList.add('active');
    }

    const status = getVisibleStepState(step, stepStatus, context);
    const presenterLabel = step === 9 ? ({
      off: '不使用', ready: '已完成', stale: '待更新', waiting: '待准备',
      running: '生成中', unknown: '状态待确认',
    })[context.digitalHumanState] : '';
    const stateLabel = step === stepperRunningStep ? '进行中' : presenterLabel
      || (status === 'completed' ? '已完成'
        : status === 'pending_reconfirmation' ? '待重新确认'
        : (step === activeStep || status === 'in_progress') ? '进行中' : '待完成');
    const stepLabel = item.querySelector('.step-label')?.textContent?.trim() || `步骤${step}`;
    item.dataset.state = status === 'completed' ? 'completed'
      : status === 'pending_reconfirmation' ? 'needs-review'
      : status === 'in_progress' || stateLabel === '进行中' ? 'in-progress' : 'pending';
    item.setAttribute('aria-label', `${stepLabel}，${stateLabel}`);
    item.title = `${stepLabel}，${stateLabel}`;
    const unavailable = step === 9 && !document.getElementById('step-panel-9');
    item.setAttribute('aria-disabled', String(unavailable));
    item.tabIndex = unavailable ? -1 : 0;
    if (step === activeStep) item.setAttribute('aria-current', 'step');
    else item.removeAttribute('aria-current');
    if (status === 'completed') {
      item.classList.add('completed');
    } else if (status === 'pending_reconfirmation') {
      item.classList.add('pending_reconfirmation');
    }
  });
  applyStepperRunningMark();
  // On the compact rail, reveal the current step without moving the page.
  if (window.matchMedia?.('(max-width: 620px)').matches) {
    const current = [...stepItems].find(item => item.classList.contains('active'));
    const rail = current?.parentElement;
    if (rail && rail.scrollWidth > rail.clientWidth) {
      const item = current.getBoundingClientRect();
      const bounds = rail.getBoundingClientRect();
      if (item.left < bounds.left) rail.scrollLeft += item.left - bounds.left;
      else if (item.right > bounds.right) rail.scrollLeft += item.right - bounds.right;
    }
  }
}

async function refreshCurrentProjectStatus(activeStep = state.currentStep) {
  const projectId = state.currentProject?.id;
  const navigationVersion = workspaceNavigationVersion;
  if (!projectId) return;
  const project = await API.get(`/api/projects/${projectId}`);
  if (navigationVersion !== workspaceNavigationVersion || !isCurrentWorkspaceProject(projectId)) return;
  state.currentProject = project;
  syncProjectCanvasCssVars(project);
  updateStepperUI(normalizeVisibleStep(activeStep), project.step_status);
}

// Cross-step repair links add an explicit return button. Follow a
// nested correction (Output → Annotation → Narration → Annotation → Output)
// without changing the ordinary sidebar navigation.
function openWorkspaceRepair(step, target = {}) {
  return navigateToStep(step, {
    ...target,
    returnTo: {
      projectId: state.currentProject?.id,
      step: normalizeVisibleStep(state.currentStep),
      ...(normalizeVisibleStep(state.currentStep) === 10 ? window.getAnnotationHandoffTarget?.() : {}),
      returnTo: workspaceRepair?.returnTo,
    },
  });
}

function workspaceRepairReturnTarget(step) {
  const target = workspaceRepair?.returnTo;
  return target?.projectId === state.currentProject?.id && target?.step === step ? target : null;
}

function focusWorkspaceHandoffPage(step, slideId) {
  if (!slideId) return false;
  const selector = step === 6 ? '.step6-slide-row[data-slide-id]'
    : step === 3 ? '.step3-image-card[data-slide-id]' : '';
  if (!selector) return false;
  const page = [...document.querySelectorAll(selector)].find(node => node.dataset.slideId === slideId);
  if (!page) return false;
  page.tabIndex = -1;
  page.focus({ preventScroll: true });
  page.scrollIntoView({ block: 'start' });
  return true;
}

function workspaceInlineAction(id, panel, message, label, action) {
  if (!panel || typeof document.createElement !== 'function') return;
  document.getElementById(id)?.remove?.();
  const row = document.createElement('div');
  row.id = id;
  row.className = 'workspace-inline-action';
  const status = document.createElement('span');
  status.setAttribute('role', 'status');
  status.textContent = message;
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'secondary compact-action-btn';
  button.textContent = label;
  button.onclick = action;
  row.append(status, button);
  const header = panel.querySelector('.workflow-header, .step8-header');
  if (header) header.after(row);
  else panel.prepend(row);
  return row;
}

function renderWorkspaceRepairReturn(panel, step, options) {
  document.getElementById('workspace-repair-return')?.remove?.();
  const missing = (step === 3 || step === 6) && options.slideId
    && !focusWorkspaceHandoffPage(step, options.slideId);
  const target = workspaceRepair?.returnTo;
  if (!target || target.projectId !== state.currentProject?.id) return;
  const name = visibleStepLabel(target.step);
  workspaceInlineAction('workspace-repair-return', panel,
    missing ? '未找到原页面，可能尚未同步或已移除。' : '完成调整后，返回原步骤复核。',
    target.step === 8 ? '返回作品输出并检查' : '返回' + name,
    () => navigateToStep(target.step, target));
}

function showWorkspaceStep(step, project) {
  state.currentStep = step;
  state.currentProject = project;
  syncProjectCanvasCssVars(project);
  applyProjectAiMode(project.ai_mode || 'auto');
  document.querySelectorAll('.step-panel').forEach(panel => panel.style.display = 'none');
  const panel = document.getElementById(`step-panel-${step}`);
  if (panel) panel.style.display = 'block';
  updateStepperUI(step, project.step_status);
  return panel;
}

// Refresh metadata before switching; never leave the rail on one step and
// content on another. A later click/close must supersede an earlier request.
async function navigateToStep(step, options = {}) {
  const { initial = false } = options;
  step = normalizeVisibleStep(step);
  const request = ++workspaceStepRequest;
  const priorVersion = workspaceNavigationVersion;
  const entry = workspaceEntryGeneration;
  const projectId = state.currentProject?.id;
  const fromStep = normalizeVisibleStep(state.currentStep);
  const priorRepair = workspaceRepair;
  const reloadStep2 = step === 2 && fromStep === 2;
  let ownedVersion = priorVersion;
  const owns = () => request === workspaceStepRequest && entry === workspaceEntryGeneration
    && isCurrentWorkspaceProject(projectId, ownedVersion);
  let panel = document.getElementById(`step-panel-${step}`);
  if (!panel) {
    step = step === 9 ? 8 : fromStep;
    panel = document.getElementById(`step-panel-${step}`);
    if (!panel) return false;
  }
  const fromPanel = document.getElementById(`step-panel-${fromStep}`);
  let previous = state.currentProject;
  let moved = false;
  let project;
  try {
    if (!initial && (!(await guardArticleNavigation()) || !(await guardAnnotationNavigation())
        || !(await flushProjectPendingEdits({ skipStep2: reloadStep2 })))) return false;
    if (!owns()) return false;
    document.getElementById('workspace-navigation-error')?.remove?.();
    // The currently visible editor remains untouched if this request fails.
    project = state.currentProject;
    if (project.current_step !== step) {
      project = await API.get(`/api/projects/${encodeURIComponent(projectId)}`, { silent: true, timeoutMs: 8000 });
      if (!owns()) return false;
      if (project?.id !== projectId) throw new Error('项目状态不可用');
      // A user can type while the above refresh is in flight.
      if (!initial && (!(await guardArticleNavigation()) || !(await guardAnnotationNavigation())
          || !(await flushProjectPendingEdits({ skipStep2: reloadStep2 })))) return false;
      if (!owns()) return false;
    }
    previous = state.currentProject;
    ownedVersion = ++workspaceNavigationVersion;
    if (step !== 6 && typeof pauseNarrationAudio === 'function') pauseNarrationAudio();
    if (step !== 10) {
      document.querySelector('#annotation-range audio')?.pause();
      window.stopAnnotationSyncPreview?.();
    }
    showWorkspaceStep(step, project);
    moved = true;
    await loadStepData(step, options, owns);
    if (!owns()) return false;
    workspaceRepair = options.returnTo?.projectId === projectId ? { returnTo: options.returnTo } : null;
    renderWorkspaceRepairReturn(panel, step, options);
    // Step 7 and Step 8 already read this state as part of their own loaders.
    if (step !== 9 && step !== 8) void window.DigitalHumanPanel?.refreshRailStatus?.();
    return true;
  } catch (error) {
    if (!owns()) return false;
    console.warn('Workspace step could not load:', error);
    let errorPanel = panel;
    if (!initial) {
      if (moved) {
        // Disown any unfinished reads from the failed destination before
        // restoring the prior view and exposing the retry.
        ownedVersion = ++workspaceNavigationVersion;
        showWorkspaceStep(fromStep, previous);
      }
      workspaceRepair = priorRepair;
      errorPanel = fromPanel || panel;
    } else if (!moved && project?.id === projectId) {
      showWorkspaceStep(step, project);
    }
    const label = visibleStepLabel(step);
    const errorRow = workspaceInlineAction('workspace-navigation-error', errorPanel,
      initial ? `暂时无法加载${label}，请重试。` : `暂时打不开${label}，已保留当前页面。`,
      '重试打开', async () => {
        const okay = await navigateToStep(step, options);
        if (okay && initial) notifyWorkspaceLifecycle('opened', state.currentProject);
      });
    if (!errorRow) showToast(`无法打开${label}，请重试。`);
    return false;
  }
}

async function loadStepData(step, options = {}, owns = () => true) {
  switch (step) {
    case 1:
      await loadStep1Data();
      break;
    case 2:
      await loadStep2Data();
      break;
    case 3:
      await loadStep3Data();
      break;
    case 5:
      await loadStep5Data();
      break;
    case 6:
      await loadStep6Data();
      if (owns()) await loadStep7Data();
      break;
    case 8:
      await loadStep8Data();
      break;
    case 9:
      if (typeof window.loadStep9Data === 'function') {
        await window.loadStep9Data();
      }
      break;
    case 10:
      if (typeof window.loadStep10Data === 'function') {
        await window.loadStep10Data(options);
      }
      break;
  }
}
