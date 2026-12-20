(function () {
  'use strict';

  const STATE = {
    scope: null,
    polling: null,
    lastFollowedStage: '',
    // [轮询自愈 20260904] 记录连续失败次数、最近一次成功刷新时间、后台跳过
    // 计数与连接告警去重标记，用于连接中断提示与陈旧状态指示。
    failCount: 0,
    lastRefreshAt: 0,
    hiddenSkip: 0,
    connAlertShown: false,
    pauseRequestInFlight: false,
    pauseRequested: false,
    lastStatus: null,
  };

  // [轮询自愈 20260904] 连续失败达到该阈值（约 7.5 秒无响应）才展示连接
  // 中断提示：瞬时网络抖动（1~2 次）不打扰用户，服务重启期间明确告知
  // "正在自动重试"，避免画面停留在旧状态被误读为流程卡住。
  const POLL_FAIL_ALERT_THRESHOLD = 3;
  // [轮询自愈 20260904] 页面隐藏时保留的轮询心跳上限：浏览器对后台标签页
  // 的定时器有分钟级节流，若 tick 仍被触发则以少量心跳检测任务终态。
  const POLL_MAX_HIDDEN_SKIP = 4;

  // [自动模式跟随 20260813] 后端 stage id -> 左侧菜单 data-step 映射。
  // annotation/digital_human 阶段此前缺失映射:运行进入这两个阶段时
  // stepper 既无"进行中"标记也不自动跟随,用户会误以为流程卡在 TTS。
  const STAGE_TO_STEP = Object.freeze(Object.fromEntries(
    window.PPTFlow.VISIBLE_FLOW.flatMap(item => item.oneClickStages.map(id => [id, item.step]))
  ));
  const STAGE_SUFFIX = {
    preflight: '预检查', confirm_images: '确认整页场景',
    narration: '演讲稿', tts: '语音合成', render: '渲染视频',
  };
  const STATUS_LABELS = {
    idle: '未开始',
    queued: '排队中',
    running: '进行中',
    completed: '已完成',
    done: '已完成',
    failed: '需要处理',
    paused: '已暂停',
    waiting_for_user: '待手动继续',
    waiting_for_review: '待审批',
    cancelled: '已取消',
    pending: '待处理',
    success: '已完成',
  };

  function stageLabel(value) {
    const step = STAGE_TO_STEP[value];
    if (!step) return value || '准备中';
    const base = `${window.PPTFlow.visibleStepNumber(step)} ${window.PPTFlow.visibleStepLabel(step)}`;
    return STAGE_SUFFIX[value] ? `${base} · ${STAGE_SUFFIX[value]}` : base;
  }

  function statusLabel(value) {
    return STATUS_LABELS[value] || value || '未开始';
  }

  function apiGet(url, options = {}) {
    return window.API.get(url, options);
  }

  function apiPost(url, body) {
    return window.API.post(url, body || {});
  }

  function toast(message, duration) {
    if (window.showToast) window.showToast(message, duration || 3000);
    else console.log(message);
  }

  const esc = value => window.escHtml(String(value ?? ''));

  // 一键生成的进度就是工作区的主叙事。每次后端进入一个新的阶段，都把
  // 左侧高亮和内容面板切到相应步骤；lastFollowedStage 保证轮询不会反复
  // 重载同一个面板。
  function followActiveStage(status) {
    const runState = (status && status.status) || 'idle';
    if (runState !== 'running') {
      STATE.lastFollowedStage = '';
      return;
    }
    const stage = (status && status.current_stage) || '';
    if (!stage || stage === STATE.lastFollowedStage) return;
    STATE.lastFollowedStage = stage;
    const targetStep = STAGE_TO_STEP[stage];
    if (targetStep && typeof window.navigateToStep === 'function') {
      Promise.resolve(window.navigateToStep(targetStep)).catch(() => {
        // 导航失败不阻断状态轮询；下一次阶段切换或手动点击仍可恢复。
      });
    } else if (typeof window.refreshCurrentProjectStatus === 'function') {
      try { window.refreshCurrentProjectStatus(); } catch (e) { /* 刷新失败不阻断轮询 */ }
    }
  }

  function formatElapsedSeconds(value) {
    const seconds = Math.max(0, Math.floor(Number(value) || 0));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remainder = seconds % 60;
    return hours > 0
      ? `${hours}小时${minutes}分${remainder}秒`
      : `${minutes}分${remainder}秒`;
  }

  // [一键进度出口 20260904] 一键生成运行时，把当前阶段进度注入对应步骤面板顶部。
  // 长耗时阶段（TTS 合成可达十余分钟、Remotion 渲染更久）期间，面板内确认按钮
  // 处于禁用态；没有进度出口时用户会误以为界面卡死。横幅提供真实阶段消息与
  // "查看进度"入口（打开一键弹窗），并明确提示可自由浏览其他已解锁步骤。
  function renderStageProgressInPanel(status) {
    const bannerId = 'one-click-stage-progress-banner';
    let banner = document.getElementById(bannerId);
    const runState = (status && status.status) || 'idle';
    const stage = (status && status.current_stage) || '';
    const targetStep = STAGE_TO_STEP[stage] || 0;
    const panel = targetStep ? document.getElementById(`step-panel-${targetStep}`) : null;
    if (runState !== 'running' || !panel) {
      if (banner) banner.remove();
      return;
    }
    if (!banner) {
      banner = document.createElement('div');
      banner.id = bannerId;
      banner.className = 'one-click-stage-progress-banner';
      banner.addEventListener('click', event => {
        if (event.target.closest('button')) {
          openModal().catch(error => toast(`打开失败：${error.message}`, 6000));
        }
      });
    }
    if (banner.parentElement !== panel) panel.prepend(banner);
    const stageItem = (status?.stages || []).find(item => item.id === stage);
    const message = stageItem?.message || stageItem?.title || '处理中';
    const summary = `<span class="button-spinner"></span><span>一键生成进行中：${esc(message)}</span>`;
    const current = banner.dataset.summary || '';
    if (current !== summary) {
      banner.dataset.summary = summary;
      banner.innerHTML = `${summary}<span class="one-click-stage-progress-hint">可先浏览其他已解锁步骤，后台会自动继续</span><button type="button" class="secondary compact-action-btn">查看进度</button>`;
    }
  }

  function activeProjectId() {
    return String(window.PPTStudio?.runtime?.state?.currentProject?.id || '');
  }

  function ownsScope(scope) {
    return !!scope && STATE.scope === scope && scope.projectId === activeProjectId();
  }

  function closeScope() {
    if (STATE.scope?.deliveryTimer) clearTimeout(STATE.scope.deliveryTimer);
    STATE.scope?.controller.abort();
    STATE.scope = null;
    STATE.lastFollowedStage = '';
    STATE.failCount = 0;
    STATE.lastRefreshAt = 0;
    STATE.hiddenSkip = 0;
    STATE.connAlertShown = false;
    STATE.pauseRequestInFlight = false;
    STATE.pauseRequested = false;
    panelRefreshOwner = null;
    previousPanelStage = '';
    if (oneClickContentStage === 'ai_mask') renderPageTaskState(document.getElementById('step-panel-5'), 'mask', null, '');
    if (oneClickContentStage === 'render') renderPageTaskState(document.getElementById('step-panel-8'), 'one-click-output', null, '');
    oneClickContentStage = '';
    document.getElementById('one-click-preflight-notice')?.remove();
    renderStatus({ status: 'idle' });
    closeModal();
    stopPolling();
  }

  function scheduleDeliveryCheck(projectId) {
    const scope = STATE.scope;
    const status = STATE.lastStatus;
    if (!ownsScope(scope) || projectId !== scope.projectId || scope.starting || scope.preparing
        || status?.status === 'running' || !(status?.delivery_state || status?.status === 'completed'
          || (status?.current_stage === 'render' && ['failed', 'paused'].includes(status?.status)))) return;
    // Invalidate older reads immediately, including a response already on its way.
    scope.appliedRequest = ++scope.nextRequest;
    if (scope.deliveryTimer) clearTimeout(scope.deliveryTimer);
    if (status?.delivery_state === 'current' || status?.delivery_state === 'other_current') {
      renderStatus({ ...status, delivery_state: 'checking', current_video: null, video: null });
    }
    scope.deliveryTimer = setTimeout(() => {
      if (!ownsScope(scope) || scope.starting || scope.preparing || STATE.lastStatus?.status === 'running') return;
      refreshStatus(scope).catch(() => {
        if (ownsScope(scope) && STATE.lastStatus?.delivery_state === 'checking') {
          renderStatus({ ...STATE.lastStatus, delivery_state: 'unverified', message: '暂时无法核实成片，请刷新状态。' });
        }
      });
    }, 350);
  }

  function bindWorkspaceLifecycle() {
    document.addEventListener('ppt:project-write', ({ detail }) => {
      const path = detail?.path || '';
      if (/^(?:subtitle-settings|digital-human\/(?:config|upload|generate-full)|steps\/[1-7]\/(?:import|(?:script\/|visual\/)?(?:result|execute)|compose|repair|generate|upload|apply-candidate|images(?:\/[^/]+)?|visual-settings|image-order|confirm|synthesize)|annotations\/(?:settings|slides\/[^/]+(?:\/confirm)?))$/.test(path)
          || (detail?.method === 'DELETE' && /^videos\/[^/]+$/.test(path))) {
        scheduleDeliveryCheck(detail.projectId);
      }
    });
    window.refreshOneClickDelivery = scheduleDeliveryCheck;
    document.addEventListener('ppt:workspace-closed', closeScope);
    document.addEventListener('ppt:workspace-opened', event => {
      const projectId = event.detail.projectId;
      if (projectId !== activeProjectId() || ownsScope(STATE.scope)) return;
      closeScope();
      const scope = { projectId, controller: new AbortController(), nextRequest: 0, appliedRequest: 0 };
      STATE.scope = scope;
      ensureEntryButton();
      void enterStatusAndMaybeAutoStart(scope, event.detail.generateVideo === true);
    });
    document.getElementById('step1-btn-generate-video')?.addEventListener('click', () => {
      startOneClick('resume', true).catch(error => toast(`启动失败：${error.message}`, 6000));
    });
  }

  function ensureModal() {
    if (document.getElementById('modal-one-click-generate')) return;
    const modal = document.createElement('div');
    modal.id = 'modal-one-click-generate';
    modal.className = 'modal-overlay';
    modal.style.display = 'none';
    modal.innerHTML = `
      <div class="modal-content one-click-modal" role="dialog" aria-modal="true" aria-labelledby="one-click-title">
        <div class="prompt-title-row" data-dialog-header>
          <h3 id="one-click-title" class="highlight-title">一键生成视频</h3>
          <button id="btn-one-click-close-icon" class="icon-button" type="button" aria-label="关闭"><svg aria-hidden="true" viewBox="0 0 16 16"><path d="m4 4 8 8m0-8-8 8"/></svg></button>
        </div>
        <div class="one-click-body" data-dialog-body>
        <div id="one-click-status" class="one-click-status-line">尚未读取状态。</div>
        <div id="one-click-stages" class="one-click-stage-list"></div>
        </div>
        <div class="one-click-toolbar modal-actions" data-dialog-footer>
          <button id="btn-one-click-restart" class="secondary" type="button">从头重跑</button>
          <button id="btn-one-click-pause" class="secondary" type="button" hidden>暂停生成</button>
          <button id="btn-one-click-refresh" class="secondary" type="button">刷新状态</button>
          <button id="btn-one-click-start" class="success" type="button">生成视频</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
    modal.addEventListener('click', event => {
      if (event.target === modal) closeModal();
      const action = event.target.closest('[data-resolve]')?.dataset.resolve;
      if (action && ownsScope(STATE.scope)) {
        closeModal();
        if (action === 'models') window.openModelManagement?.();
        if (action === 'config') window.openCreationConfigManagement?.();
        if (action === 'article') {
          if (window.PPTStudio?.runtime?.state?.currentStep !== 1) window.navigateToStep?.(1);
          else requestAnimationFrame(() => document.getElementById('step1-markdown-editor')?.focus());
        }
        if (action === 'manual' || action === 'auto') {
          const scope = STATE.scope;
          // Changing mode is never itself permission to launch a paid job.
          Promise.resolve(window.setProjectAiMode?.(action)).then(() => {
            if (!ownsScope(scope)) return;
            renderStatus(STATE.lastStatus || {});
            if (action === 'auto' && isAutomatic()) return openModal();
          }).catch(error => toast(`切换模式失败：${error.message}`, 6000));
        }
      }
    });
    document.getElementById('btn-one-click-close')?.addEventListener('click', closeModal);
    document.getElementById('btn-one-click-close-icon')?.addEventListener('click', closeModal);
    document.getElementById('btn-one-click-refresh')?.addEventListener('click', () => refreshStatus().catch(error => toast(`刷新失败：${error.message}`, 6000)));
    document.getElementById('btn-one-click-start')?.addEventListener('click', () => startOneClick('resume').catch(error => toast(`启动失败：${error.message}`, 6000)));
    document.getElementById('btn-one-click-restart')?.addEventListener('click', () => startOneClick('restart').catch(error => toast(`启动失败：${error.message}`, 6000)));
    document.getElementById('btn-one-click-pause')?.addEventListener('click', () => pauseOneClick().catch(error => toast(`暂停失败：${error.message}`, 6000)));
  }

  function ensureEntryButton() {
    ensureModal();
    const sidebar = document.querySelector('.sidebar');
    if (!sidebar || document.getElementById('btn-one-click-generate')) return;
    const entry = document.createElement('div');
    entry.className = 'one-click-sidebar-entry';
    const button = document.createElement('button');
    button.id = 'btn-one-click-generate';
    button.className = 'success';
    button.type = 'button';
    button.innerHTML = '<svg aria-hidden="true" viewBox="0 0 24 24" fill="currentColor"><path d="M13 2 4 14h7l-1 8 10-12h-7l1-8z"></path></svg><span>一键生成视频</span>';
    button.addEventListener('click', () => openModal().catch(error => toast(`打开失败：${error.message}`, 6000)));
    entry.appendChild(button);
    sidebar.appendChild(entry);
  }

  let panelRefreshOwner = null;
  let previousPanelStage = '';
  let oneClickContentStage = '';
  async function syncLivePanel(status) {
    window.syncStoryboardGenerationState?.(status);
    const contentStage = status?.status === 'running' ? status?.current_stage : '';
    if (contentStage === 'ai_mask' || oneClickContentStage === 'ai_mask') {
      renderPageTaskState(document.getElementById('step-panel-5'), 'mask', contentStage === 'ai_mask' ? 'running' : status?.status === 'failed' ? 'error' : 'done', contentStage === 'ai_mask' ? '正在关联画面元素与演讲稿，生成 AI Mask 标注' : status?.status === 'failed' ? 'AI Mask 标注失败' : 'AI Mask 标注已完成', 'image');
    }
    if (contentStage === 'render' || oneClickContentStage === 'render') {
      // End the page replacement in every terminal state. A stale error panel
      // must not cover a later manual retry or survive into a different project.
      const rendering = contentStage === 'render';
      renderPageTaskState(document.getElementById('step-panel-8'), 'one-click-output',
        rendering ? 'running' : 'done', rendering ? '正在生成作品视频' : '', 'video');
      const result = {
        cancelled: '一键生成已取消，可重新提交。',
        paused: '一键生成已暂停，可在一键生成中继续。',
        failed: '一键生成未完成，请在一键生成中查看失败原因。',
      }[status?.status];
      window.setStep8Feedback?.('step8-render-feedback', result || '');
    } else if (contentStage && !oneClickContentStage) {
      window.setStep8Feedback?.('step8-render-feedback', '');
    }
    oneClickContentStage = contentStage;

    const scope = STATE.scope;
    if (!ownsScope(scope) || panelRefreshOwner === scope) return;
    const runtimeState = window.PPTStudio?.runtime?.state;
    const stage = status?.current_stage || '';
    const previous = previousPanelStage;
    previousPanelStage = stage;
    panelRefreshOwner = scope;
    try {
      // Refresh artifacts in the visible panel; never rebuild narration editors
      // while the user is typing. Existing loaders guard project/session races.
      if (runtimeState.currentStep === 3 && ['images', 'confirm_images'].includes(stage)) await window.refreshStep3Images?.();
      if (ownsScope(scope) && runtimeState.currentStep === 6 && stage === 'tts') await window.loadStep7Data?.();
      if (ownsScope(scope) && runtimeState.currentStep === 10 && (stage === 'annotation' || previous === 'annotation')) {
        await window.refreshAutomaticAnnotationPage?.(status);
      }
      if (ownsScope(scope) && previous === 'storyboard' && stage !== 'storyboard' && runtimeState.currentStep === 2) await window.loadStep2Data?.();
      if (ownsScope(scope) && previous === 'tts' && stage !== 'tts' && runtimeState.currentStep === 6) await window.loadStep7Data?.();
    } catch (error) {
      console.warn('Live generation presentation refresh failed', error);
    } finally {
      if (panelRefreshOwner === scope) panelRefreshOwner = null;
    }
  }

  function isAutomatic() {
    return document.body.classList.contains('mode-auto')
      && window.PPTStudio?.runtime?.state?.currentProject?.ai_mode !== 'manual';
  }

  function failedPreflight(status) {
    return ['failed', 'paused'].includes(status?.status)
      && status.stages?.find(item => item.id === 'preflight' && item.status === 'failed');
  }

  function launchLabel(status) {
    if (failedPreflight(status)) return '重新检查并生成';
    return !status?.status || status.status === 'idle' ? '生成视频' : '智能继续';
  }

  // Shared step panels outlive projects. Own the notice explicitly instead of
  // leaving a generic validation message behind when the user switches projects.
  function renderPreflightNotice(status) {
    let notice = document.getElementById('one-click-preflight-notice');
    if (!ownsScope(STATE.scope) || !failedPreflight(status) || !isAutomatic()) {
      notice?.remove();
      return;
    }
    const panel = document.getElementById(`step-panel-${window.PPTStudio.runtime.state.currentStep}`);
    if (!panel) return;
    if (!notice) {
      notice = document.createElement('div');
      notice.id = 'one-click-preflight-notice';
      notice.setAttribute('role', 'status');
      notice.innerHTML = '<span>上次预检查未通过，生成已暂停。</span><button type="button" class="secondary compact-action-btn">查看并处理</button>';
      notice.querySelector('button').addEventListener('click', () => openModal().catch(error => toast(`打开失败：${error.message}`)));
    }
    if (notice.parentElement !== panel) {
      const header = panel.querySelector('.workflow-header');
      if (header) header.after(notice);
      else panel.prepend(notice);
    }
  }

  function renderLaunchControls(status) {
    const state = status?.status || 'idle';
    const busy = !!(STATE.scope?.preparing || STATE.scope?.starting);
    const start = document.getElementById('btn-one-click-start');
    const restart = document.getElementById('btn-one-click-restart');
    const refresh = document.getElementById('btn-one-click-refresh');
    const blocked = !isAutomatic() || state === 'running' || state === 'queued';
    if (start) {
      start.textContent = STATE.scope?.starting ? '启动中…' : launchLabel(status);
      start.disabled = blocked || busy || state === 'waiting_for_review';
      start.hidden = blocked;
    }
    if (restart) {
      restart.hidden = blocked || state === 'idle' || !!failedPreflight(status);
      restart.disabled = restart.hidden || busy || (state === 'waiting_for_review' && status?.review_decision !== 'rejected');
    }
    if (refresh) refresh.disabled = busy;
    const generate = document.getElementById('step1-btn-generate-video');
    if (generate) {
      generate.dataset.busy = String(busy);
      generate.dataset.blocked = String(state === 'running' || state === 'queued' || state === 'waiting_for_review');
      generate.textContent = busy ? '准备中…' : state === 'queued' ? '排队中…' : state === 'running' ? '生成中…'
        : state === 'waiting_for_review' ? '等待审批' : launchLabel(status);
      window.updateStep1TopicArticleMeta?.();
    }
  }

  function renderStatus(status) {
    const summary = document.getElementById('one-click-status');
    const stages = document.getElementById('one-click-stages');
    if (!summary || !stages) return;
    const state = status?.status || 'idle';
    const current = status?.current_stage || '';
    STATE.lastStatus = status || {};
    const isActiveRun = state === 'running' || state === 'queued';
    if (!isActiveRun) STATE.pauseRequested = false;
    const startButton = document.getElementById('btn-one-click-start');
    const restartButton = document.getElementById('btn-one-click-restart');
    renderLaunchControls(status);
    const pauseButton = document.getElementById('btn-one-click-pause');
    if (pauseButton) {
      pauseButton.hidden = !isActiveRun;
      pauseButton.disabled = !isActiveRun || STATE.pauseRequestInFlight || STATE.pauseRequested;
      pauseButton.textContent = STATE.pauseRequested ? '正在暂停…' : (state === 'queued' ? '取消排队' : '暂停生成');
    }
    // [轮询自愈 20260904] 本地数据新鲜度：running 态下轮询每 2.5 秒重渲染，
    // 该数字会持续滚动；切后台导致的滞后一眼可辨。
    const freshNote = STATE.lastRefreshAt
      ? `页面数据刷新于 ${Math.max(0, Math.round((Date.now() - STATE.lastRefreshAt) / 1000))} 秒前`
      : '';
    const delivery = status?.delivery_state;
    const isCurrentFull = item => item?.kind === 'full' && item.artifact_state === 'current'
      && !item.preview_slide_id && !item.is_speed_variant && item.artifact_id && item.url;
    const other = delivery === 'other_current' && isCurrentFull(status?.current_video);
    const finished = state === 'completed' && delivery === 'current' && isCurrentFull(status?.video);
    const link = other ? status.current_video : finished ? status.video : null;
    const deliveryLabel = other ? '当前成片可用'
      : delivery === 'stale' ? '输入已变化，需重新生成'
      : delivery === 'missing' ? '成片已移走或删除'
      : delivery === 'checking' ? '正在核实成片…'
      : delivery === 'unverified' || (state === 'completed' && !finished) ? '成片待核实' : '';
    const activity = document.getElementById('project-activity-status');
    if (activity) {
      const currentStage = (status?.stages || []).find(stage => stage.id === current);
      const message = currentStage?.title || stageLabel(current) || currentStage?.message || '';
      activity.innerHTML = state === 'queued'
        ? `<span class="button-spinner"></span><span>${esc(status?.message || (status?.queue_position ? `排队等待中（第 ${status.queue_position} 位）` : '排队等待中'))}</span>`
        : state === 'running'
        ? `<span class="button-spinner"></span><span>${esc(message || '一键生成运行中')}</span>`
        : finished ? '<span>一键生成已完成</span>'
        : deliveryLabel ? `<span>${esc(deliveryLabel)}</span>` : '';
      activity.classList.toggle('active', !!activity.innerHTML);
      activity.classList.toggle('running', state === 'running' || state === 'queued');
    }
    summary.innerHTML = `
      <strong>状态：</strong><span class="one-click-pill ${esc(other ? 'done' : deliveryLabel ? 'paused' : state)}">${esc(deliveryLabel || statusLabel(state))}</span>
      ${state === 'queued' && status?.message ? `<br><small>${esc(status.message)}</small>` : ''}
      ${other ? '<br><small>另有匹配当前内容的完整视频。下方是上次一键生成记录。</small>' : ''}
      ${current && !deliveryLabel ? `<span style="margin-left:.5rem;">当前阶段：${esc(stageLabel(current))}</span>` : ''}
      ${state === 'waiting_for_review' ? status?.review_decision === 'rejected'
        ? '<br><small>已驳回，可从头重跑。</small>'
        : `<br><small>请在原 Agent 会话审批。</small>` : ''}
      ${state === 'waiting_for_user' && status?.message ? `<br><small>${esc(status.message)}</small>` : ''}
      ${status?.run_started_at || status?.started_at ? `<br><small>本次开始：${esc(status.run_started_at || status.started_at)}　${state === 'running' ? '已用' : '总耗时'}：${esc(formatElapsedSeconds(status.run_elapsed_seconds))}</small>` : ''}
      ${status?.run_finished_at ? `<br><small>本次结束：${esc(status.run_finished_at)}</small>` : ''}
      ${freshNote ? `<br><small>${freshNote}</small>` : ''}
      ${link ? `<br><a href="${esc(link.url)}" target="_blank" rel="noopener">${other ? '打开当前成片' : '打开生成视频'}</a>` : ''}
      ${state === 'waiting_for_review' && status?.pending_video?.url
        ? `<br><a href="${esc(status.pending_video.url)}" target="_blank" rel="noopener">预览待审成片</a>` : ''}
    `;
    let list = Array.isArray(status?.stages) ? status.stages : [];
    if (other) {
      const prior = list.find(stage => stage.id === 'render');
      const reason = prior?.blocking_errors?.join(' / ') || prior?.message || '';
      summary.insertAdjacentHTML('beforeend', `<details><summary>上次一键任务：${esc(statusLabel(state))}</summary><small>${esc(reason)}</small></details>`);
      list = list.map(item => item.id === 'render'
        ? { ...item, status: 'done', blocking_errors: [], message: '', independentVideo: true } : item);
    }
    const project = window.PPTStudio?.runtime?.state?.currentProject;
    const missingArticle = project && !articleIsReady(project);
    const unsaved = window.hasUnsavedStep1Draft?.();
    const preflight = failedPreflight(status);
    const needsConfig = preflight && /未配置|密钥|API\s*Key|模型|OCR|创作包|创作配置|凭据/i.test(
      [...(preflight.blocking_errors || []), preflight.message || ''].join(' '));
    if (project && !isAutomatic() && state !== 'running') {
      summary.insertAdjacentHTML('beforeend', '<p>当前为手动模式。</p><button type="button" class="secondary compact-action-btn" data-resolve="auto">切换为自动模式</button>');
    } else if ((missingArticle || unsaved) && !['running', 'waiting_for_review'].includes(state)) {
      if (startButton) startButton.disabled = true;
      if (restartButton) restartButton.disabled = true;
      summary.insertAdjacentHTML('beforeend', `
        <p>${unsaved ? '文章有未保存的修改。' : '尚未导入文章。'}</p>
        <button type="button" class="secondary compact-action-btn" data-resolve="article">${unsaved ? '查看草稿' : '去导入文章'}</button>`);
    } else if (['failed', 'paused'].includes(state) && needsConfig) {
      summary.insertAdjacentHTML('beforeend', `
        <p>缺少必需的服务配置。</p>
        <button type="button" class="secondary compact-action-btn" data-resolve="models">模型设置</button>
        <button type="button" class="secondary compact-action-btn" data-resolve="config">创作配置</button>
        <button type="button" class="secondary compact-action-btn" data-resolve="manual">改为手动制作</button>`);
    }
    const edition = document.documentElement?.dataset?.pptEdition;
    const visibleStages = window.PPTFlow.displayFlow({ edition }).map(({ displayNumber, label, item }) =>
      [`${displayNumber} ${label}`, item.oneClickStages]);
    const renderReached = list.some(item => item.id === 'render' && item.status !== 'pending');
    const copiedErrors = [];
    stages.innerHTML = visibleStages.map(([title, ids], index) => {
      const members = list.filter(item => ids.includes(item.id));
      const finished = item => ['done', 'completed', 'success', 'skipped'].includes(item.status);
      let cardStatus = 'pending';
      if (members.some(item => item.status === 'failed')) cardStatus = 'failed';
      else if (members.some(item => item.status === 'running')) cardStatus = state === 'paused' ? 'paused' : 'running';
      else if (members.some(item => item.status === 'paused')) cardStatus = 'paused';
      else if (members.length && ids.every(id => members.some(item => item.id === id && finished(item)))) cardStatus = 'done';
      else if (!members.length && renderReached && (ids.includes('annotation') || ids.includes('digital_human'))) cardStatus = 'done';
      const errors = members.flatMap(item => item.blocking_errors?.length ? item.blocking_errors : item.status === 'failed' && item.message ? [item.message] : []);
      const active = members.find(item => item.status === 'running' || item.status === 'failed') || members[members.length - 1];
      const message = errors.length ? `错误：${errors.join(' / ')}` : cardStatus === 'done' ? '' : cardStatus === 'paused' ? '' : active?.message || '';
      copiedErrors[index] = message;
      return `<article class="one-click-stage"><strong>${esc(title)}<span class="one-click-pill ${esc(cardStatus)}">${members.some(item => item.independentVideo) ? '另有成片' : esc(statusLabel(cardStatus))}</span></strong>
        ${errors.length ? `<button type="button" class="one-click-stage-message" data-copy-error="${index}" title="点击复制完整错误" aria-label="复制完整错误：${esc(message)}">${esc(message)}</button>` : `<small class="one-click-stage-message">${esc(message)}</small>`}</article>`;
    }).join('');
    stages.querySelectorAll('[data-copy-error]').forEach(button => {
      button.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(copiedErrors[Number(button.dataset.copyError)]);
          toast('错误已复制');
        } catch (_) { toast('复制失败，请检查浏览器剪贴板权限'); }
      });
    });
    // 阶段变化时同步切换左侧 Tab 和对应内容面板。
    followActiveStage(status);
    // [一键进度同步 20260912] 无论面板停在哪里，左侧步骤条都实时挂上
    // 当前阶段的"进行中"标记；一键结束/失败/暂停后清除。
    const runStateNow = (status && status.status) || 'idle';
    if (runStateNow !== 'running') {
      if (window.markStepperRunningStep) window.markStepperRunningStep(null, '');
    } else {
      const stageNow = (status && status.current_stage) || '';
      const runningTargetStep = STAGE_TO_STEP[stageNow];
      if (runningTargetStep && window.markStepperRunningStep) {
        window.markStepperRunningStep(runningTargetStep, stageLabel(stageNow));
      }
    }
    // [一键进度出口 20260904] 面板内注入当前阶段进度横幅
    renderStageProgressInPanel(status);
    renderPreflightNotice(status);
    void syncLivePanel(status);
  }

  function applyStatus(scope, result, request) {
    if (!ownsScope(scope) || request < scope.appliedRequest
        || (result.status?.project_id && result.status.project_id !== scope.projectId)) return null;
    scope.appliedRequest = request;
    STATE.failCount = 0;
    STATE.connAlertShown = false;
    STATE.lastRefreshAt = Date.now();
    renderStatus(result.status || {});
    if (result.status?.status === 'running' || result.status?.status === 'queued') startPolling();
    else stopPolling();
    return result.status;
  }

  async function refreshStatus(scope = STATE.scope) {
    if (!ownsScope(scope)) return null;
    if (scope.starting) return STATE.lastStatus;
    const request = ++scope.nextRequest;
    let result;
    try {
      result = await apiGet(`/api/projects/${encodeURIComponent(scope.projectId)}/one-click-generate/status`,
        { silent: true, signal: scope.controller.signal });
    } catch (error) {
      if (ownsScope(scope)) throw error;
      return null;
    }
    return applyStatus(scope, result, request);
  }

  // [轮询自愈 20260904] 连接中断提示：连续失败达到阈值后写入顶部活动状态条
  // 与一键弹窗摘要。成功刷新时 renderStatus 会整体重写这两个区域，提示随之
  // 自动消失，无需专门的清除逻辑。connAlertShown 做去重，避免每个 tick 重复
  // 写 DOM。
  function renderConnectionAlert() {
    if (STATE.failCount < POLL_FAIL_ALERT_THRESHOLD || STATE.connAlertShown) return;
    STATE.connAlertShown = true;
    const activity = document.getElementById('project-activity-status');
    if (activity) {
      activity.innerHTML = '<span class="one-click-conn-alert">与服务器失去连接，正在自动重试…</span>';
      activity.classList.add('active');
      activity.classList.remove('running');
    }
    const summary = document.getElementById('one-click-status');
    if (summary && !document.getElementById('one-click-conn-alert')) {
      const alert = document.createElement('div');
      alert.id = 'one-click-conn-alert';
      alert.className = 'one-click-conn-alert';
      alert.textContent = `与服务器失去连接（已连续失败 ${STATE.failCount} 次），正在自动重试。若刚重启过服务请稍候，或手动刷新页面。`;
      summary.prepend(alert);
    }
  }

  function refreshStatusSilently() {
    // [轮询自愈 20260904] 页面隐藏时定时器已被浏览器节流；tick 若仍触发，
    // 只保留少量心跳请求检测任务终态，其余主动让路。回到前台立即恢复全量轮询。
    if (document.hidden && STATE.hiddenSkip < POLL_MAX_HIDDEN_SKIP) {
      STATE.hiddenSkip += 1;
      return;
    }
    if (!document.hidden) STATE.hiddenSkip = 0;
    const scope = STATE.scope;
    refreshStatus(scope).catch(() => {
      if (!ownsScope(scope)) return;
      // [轮询自愈 20260904] 失败不再完全静默：递增连续失败计数，
      // 达到阈值后给出明确连接提示；恢复成功由 refreshStatus 自动复位。
      STATE.failCount += 1;
      renderConnectionAlert();
    });
  }

  function articleIsReady(project) {
    // 工作区正在编辑的文本不等于已保存的文章。历史项目若无标记交由服务端预检。
    return !project?.step_status || project.step_status['1'] === 'completed';
  }

  // An auto-mode preference is not a standing order. Only the explicit create
  // action carries a one-shot intent, and only after a successful article import.
  async function enterStatusAndMaybeAutoStart(scope, generateVideo) {
    scope.preparing = generateVideo;
    renderLaunchControls(STATE.lastStatus);
    try {
      const status = await refreshStatus(scope);
      if (!ownsScope(scope) || !generateVideo || !isAutomatic() || status?.status !== 'idle') return;
      if (!articleIsReady(window.PPTStudio.runtime.state.currentProject) || window.hasUnsavedStep1Draft?.()) {
        toast('文章尚未确认，请先在第 1 步检查草稿。');
        return;
      }
      await submitOneClick(scope, 'resume');
    } catch (error) {
      if (!ownsScope(scope)) return;
      if (generateVideo) toast(`未能确认生成状态：${error.message}。请打开「一键生成视频」核对进度。`, 6000);
      else toast('未能读取生成状态，请打开「一键生成视频」刷新状态。');
    } finally {
      scope.preparing = false;
      if (ownsScope(scope) && generateVideo) renderStatus(STATE.lastStatus || {});
    }
  }

  async function submitOneClick(scope, mode) {
    if (!ownsScope(scope) || !isAutomatic() || scope.starting) return;
    scope.starting = true;
    renderLaunchControls(STATE.lastStatus);
    const request = ++scope.nextRequest;
    try {
      const result = await apiPost(`/api/projects/${encodeURIComponent(scope.projectId)}/one-click-generate`, { mode });
      if (!ownsScope(scope)) return;
      applyStatus(scope, result, request);
      // Reload the actual mode from the server instead of guessing that all
      // projects use full-frame presentation.
      Promise.resolve(window.refreshCurrentProjectStatus?.()).catch(error => console.debug('Project mode refresh failed', error));
      if (result.already_running) toast('一键生成正在运行。', 4000);
    } catch (error) {
      if (ownsScope(scope)) throw error;
    } finally {
      scope.starting = false;
    }
  }

  async function startOneClick(mode = 'resume', fromArticle = false) {
    const scope = STATE.scope;
    if (!ownsScope(scope)) return toast('当前没有可识别的项目，请先进入项目工作区。', 5000);
    if (!isAutomatic() || scope.preparing || scope.starting) return;
    const runtime = window.PPTStudio.runtime.state;
    // The editor normalizes whitespace for display. Reading it back on an
    // unchanged project must not turn a resume into a new article import.
    const draft = fromArticle ? window.step1DraftFor() : null;
    const revision = draft?.revision;
    if (fromArticle && (!draft?.text.trim() || runtime.currentStep !== 1 || window.step1ImportInProgress())) return;
    scope.preparing = true;
    renderLaunchControls(STATE.lastStatus);
    try {
      const status = await refreshStatus(scope);
      if (!ownsScope(scope) || !status?.status || !isAutomatic() || status.status === 'running'
          || (status.status === 'waiting_for_review' && (mode !== 'restart' || status.review_decision !== 'rejected'))) return;
      const saveArticle = !articleIsReady(runtime.currentProject) || window.hasUnsavedStep1Draft?.();
      if (!fromArticle && saveArticle) return;
      const label = mode === 'restart' ? '从头重跑' : launchLabel(status);
      const plan = mode === 'restart'
        ? '从头重跑，分镜、图片和音频可能重新生成。已锁定的 Mask 和人工旁白仍会保护。'
        : status.status === 'idle'
          ? '按创作配置生成分镜、图片、配音和视频，遇到设定的暂停点会等待你确认。'
          : '检查已完成的步骤，复用有效成果，从需要更新的步骤继续。';
      const confirmed = await window.confirmAction(label,
        `${saveArticle ? '先保存当前文章，再' : ''}${plan}调用模型可能产生费用。`,
        { confirm: label, cancel: '取消', danger: mode === 'restart' });
      if (!confirmed || !ownsScope(scope) || !isAutomatic()) return;
      if (fromArticle) {
        if (runtime.currentStep !== 1 || draft.revision !== revision) {
          return toast('文章已修改，请先核对最新草稿再生成视频。');
        }
        if (saveArticle && !(await window.submitStep1({ stayOnArticle: true }))) return;
      }
      if (!ownsScope(scope) || window.hasUnsavedStep1Draft?.()) return;
      await submitOneClick(scope, mode);
    } finally {
      scope.preparing = false;
      if (ownsScope(scope)) renderStatus(STATE.lastStatus || {});
    }
  }

  async function pauseOneClick() {
    const scope = STATE.scope;
    if (!ownsScope(scope)) return toast('当前没有可识别的项目，请先进入项目工作区。', 5000);
    if (STATE.pauseRequestInFlight || STATE.pauseRequested) return;
    STATE.pauseRequestInFlight = true;
    const request = ++scope.nextRequest;
    renderStatus(STATE.lastStatus || { status: 'running' });
    try {
      const result = await apiPost(`/api/projects/${encodeURIComponent(scope.projectId)}/one-click-pause`);
      if (!ownsScope(scope)) return;
      STATE.pauseRequested = result.pause_requested === true;
      applyStatus(scope, result, request);
      toast(STATE.pauseRequested ? '已请求暂停；当前阶段安全完成后会暂停。' : '自动生成已暂停。', 4000);
    } catch (error) {
      if (ownsScope(scope)) throw error;
    } finally {
      if (ownsScope(scope)) {
        STATE.pauseRequestInFlight = false;
        renderStatus(STATE.lastStatus || { status: 'running' });
      }
    }
  }

  async function openModal() {
    ensureModal();
    const modal = document.getElementById('modal-one-click-generate');
    if (modal) modal.style.display = 'flex';
    // Do not make a newer read supersede the status check for an in-flight launch.
    if (!STATE.scope?.preparing) await refreshStatus();
  }

  function closeModal() {
    const modal = document.getElementById('modal-one-click-generate');
    if (modal) modal.style.display = 'none';
  }

  function startPolling() {
    if (STATE.polling) return;
    STATE.polling = setInterval(() => refreshStatusSilently(), 2500);
  }

  function stopPolling() {
    if (STATE.polling) clearInterval(STATE.polling);
    STATE.polling = null;
  }

  let booted = false;
  function boot() {
    if (booted) return;
    booted = true;
    bindWorkspaceLifecycle();
    ensureEntryButton();
    // [轮询自愈 20260904] 浏览器会把后台标签页的定时器节流到分钟级，切回
    // 前台时屏幕上的状态可能已滞后数分钟。页面重新可见时立即补一次刷新，
    // 不等下一个轮询 tick；连接已断开时也会立刻尝试并进入失败计数。
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState !== 'visible') return;
      if (STATE.polling && activeProjectId()) refreshStatusSilently();
    });
  }

  document.addEventListener('DOMContentLoaded', boot);
  if (document.readyState !== 'loading') boot();
})();
