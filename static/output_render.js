// Visible Step 8 output workspace: PPTX export, video rendering, persistent-job polling,
// artifact presentation/removal, and playback-speed variants.
// Shared project state, API helpers, confirmation UI, and workflow refresh live in ui_foundation.js / workflow_state.js / api_client.js.

// ==================== 步骤 8: 视频合成与渲染 ====================

// 渲染任务轮询状态。渲染耗时较长（5-60 分钟），后端用后台线程跑，
// 前端通过 render-status 路由轮询，避免长连接被浏览器超时断开报 "Failed to fetch"。
let _step8RenderPollTimer = null;
let _step8RenderTaskId = null;
let _step8RenderProjectId = null;
let _step8RenderSessionVersion = null;
// 后端就绪状态同时用于持久可见提示和提交守卫。
let step8RenderReadiness = { hasContract: false, audioComplete: false, audioConfirmed: false };
let step8PageLabels = new Map();

function step8SrtStatusLabel(message) {
  return String(message).replace(/页面 ([\w-]+) 的/g, (source, id) => {
    const number = step8PageLabels.get(id);
    return number ? '第 ' + number + ' 页的' : source;
  });
}

function ensureStep8OutputFeedback() {
  const panel = document.getElementById('step-panel-8');
  if (!panel) return;
  const ensureStatus = (id, className, parent, method = 'append') => {
    if (!parent || document.getElementById(id)) return;
    const node = document.createElement('p');
    node.id = id;
    node.className = className;
    node.setAttribute('role', 'status');
    node.hidden = true;
    parent[method](node);
  };
  ensureStatus('step8-render-feedback', 'midlate-context-status', panel.querySelector('.step8-header'), 'after');
  ensureStatus('step8-render-gate', 'midlate-context-status', panel.querySelector('.step8-header'), 'after');
  ensureStatus('step8-output-content', 'midlate-context-status', panel.querySelector('#step8-annotation-note'), 'before');
  ensureStatus('step8-srt-feedback', 'midlate-context-status',
    panel.querySelector('[aria-labelledby="step8-srt-title"] .step8-section-heading > div'));
  const pptx = panel.querySelector('#step8-pptx-result-box');
  ensureStatus('step8-pptx-feedback', 'midlate-context-status',
    pptx?.querySelector('.step8-section-heading > div'));
  ensureStatus('step8-pptx-error', 'step8-pptx-error', pptx?.querySelector('.step8-section-heading'), 'after');
  const loading = panel.querySelector('#step8-pptx-loading');
  const list = panel.querySelector('#step8-pptx-list');
  if (pptx && loading && list && loading.parentElement !== pptx) pptx.insertBefore(loading, list);
  panel.querySelector('#step8-btn-render')?.setAttribute('aria-describedby',
    'step8-render-gate step8-output-content step8-annotation-note step8-render-feedback');
  panel.querySelector('#step8-btn-download-srt')?.setAttribute('aria-describedby', 'step8-srt-feedback');
  panel.querySelector('#step8-btn-pptx')?.setAttribute('aria-describedby', 'step8-pptx-feedback step8-pptx-error');
}

function setStep8Feedback(id, text) {
  const node = document.getElementById(id);
  if (!node) return;
  node.textContent = text || '';
  node.hidden = !text;
}

function setStep8RenderGate(reason = '') {
  setStep8Feedback('step8-render-gate', reason);
  const button = document.getElementById('step8-btn-render');
  if (!button) return;
  button.dataset.inputBlocked = reason ? 'true' : 'false';
  updateStep8RenderButtonState(button);
}

function updateStep8RenderButtonState(button) {
  if (!button) return;
  button.disabled = button.dataset.inputBlocked === 'true' || Boolean(_step8RenderTaskId)
    || document.getElementById('step8-loading')?.style.display === 'inline-flex';
}

function showStep8PptxError(title, message) {
  setStep8Feedback('step8-pptx-error', title + '：' + (message || '请重新生成。'));
}

function updateStep8LoadingText(stageLabel, elapsedSec, queueAhead, details = {}) {
  const text = document.getElementById('step8-loading-text');
  const queued = queueAhead !== undefined;
  setUiTaskState(text, queued ? 'queued' : 'running', text?.textContent || '准备渲染');
  if (!text) return;
  // 排队中的渲染任务：显示全局队列位次（queue_ahead 为前面的同类任务数）。
  const loading = document.getElementById('step8-loading');
  if (loading) loading.dataset.taskState = queued ? 'queued' : 'running';
  if (queued) {
    const ahead = Number(queueAhead);
    text.innerText = Number.isFinite(ahead) && ahead > 0 ? `排队中，前面还有 ${ahead} 个渲染任务` : '排队中，等待渲染';
    text.title = text.innerText;
    return;
  }
  const stage = stageLabel ? stageLabel : '视频渲染中';
  const elapsed = (elapsedSec != null && elapsedSec > 0)
    ? `（已用 ${Math.round(elapsedSec)} 秒）`
    : '';
  const percent = Number(details.progress);
  const progress = percent > 0 && percent < 100 ? `${Math.round(percent)}% · ` : '';
  const heartbeat = details.heartbeat_age_sec == null ? ''
    : Number(details.heartbeat_age_sec) >= 30 ? ' · 等待渲染服务响应' : ' · 服务在线';
  text.innerText = `${progress}${stage}${elapsed}${heartbeat}`;
  text.title = text.innerText;
}

async function refreshStep8DigitalHumanStatus(
  projectId = state.currentProject?.id,
  sessionVersion = workspaceNavigationVersion,
) {
  if (!projectId || !isCurrentWorkspaceProject(projectId, sessionVersion)) return null;
  if (document.documentElement?.dataset?.pptEdition === 'portable') {
    return { enabled: false, canRender: true, unavailableInEdition: true };
  }
  const box = document.getElementById('step8-digital-human-status');
  const message = document.getElementById('step8-digital-human-message');
  if (!box || !message) {
    return { enabled: true, canRender: false, unknown: true, message: '数字人状态组件尚未就绪，请重新加载。' };
  }
  try {
    const panel = window.DigitalHumanPanel;
    if (!panel || typeof panel.getOutputStatus !== 'function') {
      throw new Error('数字人状态模块尚未就绪');
    }
    const status = await panel.getOutputStatus();
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return null;
    message.innerText = status.message;
    box.classList.toggle('is-blocked', !status.canRender);
    return status;
  } catch (error) {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return null;
    const failureMessage = '暂时无法确认本次 MP4 是否包含数字人，请重新检查。';
    message.innerText = failureMessage;
    box.classList.add('is-blocked');
    return { enabled: true, canRender: false, unknown: true, message: failureMessage };
  }
}

function formatProjectTotalElapsed(totalSeconds) {
  if (totalSeconds === null || totalSeconds === undefined || totalSeconds === '') return '';
  const seconds = Number(totalSeconds);
  if (!Number.isFinite(seconds) || seconds < 0) return '';
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const remainder = total % 60;
  return `${hours}时${minutes}分${remainder}秒`;
}

function stopStep8RenderPolling() {
  if (_step8RenderPollTimer) {
    clearInterval(_step8RenderPollTimer);
    _step8RenderPollTimer = null;
  }
  _step8RenderTaskId = null;
  _step8RenderProjectId = null;
  _step8RenderSessionVersion = null;
}

function startStep8RenderPolling(
  taskId,
  projectId = state.currentProject?.id,
  sessionVersion = workspaceNavigationVersion,
) {
  // 防止重复启动
  if (_step8RenderPollTimer) clearInterval(_step8RenderPollTimer);
  _step8RenderTaskId = taskId;
  _step8RenderProjectId = projectId;
  _step8RenderSessionVersion = sessionVersion;
  setStep8Feedback('step8-render-feedback', '');
  const ownsPoll = () => _step8RenderTaskId === taskId && _step8RenderProjectId === projectId
    && _step8RenderSessionVersion === sessionVersion && _step8RenderPollTimer === timer;
  let inFlight = false;
  const poll = async () => {
    // A cancelled task can still have a response in transit when a retry starts.
    if (inFlight || !ownsPoll()) return;
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) {
      stopStep8RenderPolling();
      return;
    }
    inFlight = true;
    try {
      const url = `/api/projects/${projectId}/steps/8/render-status?task_id=${encodeURIComponent(taskId)}`;
      const res = await API.get(url, { silent: true });
      if (!ownsPoll() || !isCurrentWorkspaceProject(projectId, sessionVersion)) return;
      if (!res.success) {
        // 接口级失败也要复位 loading/按钮,否则面板会永远卡在"视频渲染中"。
        stopStep8RenderPolling();
        document.getElementById('step8-loading').style.display = 'none';
        const failedRenderBtn = document.getElementById('step8-btn-render');
        updateStep8RenderButtonState(failedRenderBtn);
        setStep8OutputError('视频渲染失败', res.error || res.detail || '渲染状态查询失败，请重试。');
        return;
      }

      if (res.status === 'queued') {
        // 跨项目全局并发已满，任务停留在持久 queued 队列中。
        updateStep8LoadingText(null, 0, res.queue_ahead ?? 0);
        return;
      }

      if (res.status === 'rendering') {
        updateStep8LoadingText(res.stage_label, res.elapsed_sec, undefined, res);
        return;
      }

      // 终态：success / error / idle
      stopStep8RenderPolling();
      document.getElementById('step8-loading').style.display = 'none';
      const renderBtn = document.getElementById('step8-btn-render');
      updateStep8RenderButtonState(renderBtn);

      if (res.status === 'success') {
        const outputs = Array.isArray(res.videos) ? [...res.videos] : [];
        if (res.video?.url && !outputs.some(item => item.url === res.video.url)) outputs.unshift(res.video);
        if (!res.video?.url) {
          setStep8OutputError('成片暂时不可下载', '未找到本次任务的 MP4。请检查文件是否已移走，或重新生成；下方其他版本不是本次结果。');
        } else {
          showToast('成片已生成，点击“下载 MP4”保存到本地。');
        }
        showStep8VideoResult(outputs, res.video?.url);
        window.refreshOneClickDelivery?.(projectId);
        refreshCurrentProjectStatus(8).catch(() => {});
      } else if (res.status === 'error') {
        const message = renderFailureText(res.error);
        setStep8OutputError('视频渲染失败', message, { showLog: true });
        showToast(`❌ 渲染失败: ${message}`, 7000);
      } else if (res.status === 'interrupted') {
        const message = res.error || '应用上次运行时退出，视频任务已中断，请重新生成。';
        setStep8OutputError('视频任务已中断', message);
        showToast(message, 7000);
      } else if (res.status === 'cancelled') {
        setStep8Feedback('step8-render-feedback', '视频任务已按请求停止，可重新提交。');
      } else if (res.status === 'idle') {
        // 任务记录丢失（可能服务器重启），刷新视频列表
        if (res.videos && res.videos.length > 0) {
          showStep8VideoResult(res.videos);
        }
      }
    } catch (e) {
      if (!ownsPoll()) return;
      console.error('Step 8 status poll failed:', e);
      if (isCurrentWorkspaceProject(projectId, sessionVersion)) {
        setUiTaskState(document.getElementById('step8-loading-text'), 'reconnecting', '状态连接中断，正在重试');
        const loading = document.getElementById('step8-loading');
        if (loading) loading.dataset.taskState = 'reconnecting';
      }
      // 网络错误不停止轮询，下一轮重试
    } finally {
      inFlight = false;
    }
  };

  const timer = setInterval(poll, 3000);
  _step8RenderPollTimer = timer;
  poll();
}

async function refreshStep8AnnotationNote(projectId, sessionVersion) {
  const note = document.getElementById('step8-annotation-note');
  const summary = await API.get(`/api/projects/${projectId}/annotations`, {silent: true}).catch(() => null);
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  if (note) note.hidden = true;
  const renderButton = document.getElementById('step8-btn-render');
  if (renderButton) {
    renderButton.dataset.annotationExportSignature = '';
    renderButton.dataset.annotationExportMode = 'unknown';
    renderButton.textContent = '生成 MP4';
  }
  const readiness = summary?.readiness;
  if (typeof readiness?.can_render !== 'boolean') {
    return {message: '暂时无法核实勾画状态，生成 MP4 前请重新检查。', retry: true};
  }
  if (!readiness.can_render) {
    // The service already excludes disabled ink and safely skippable AI
    // drafts. Never infer readiness from counts or the project toggle alone.
    const issues = Array.isArray(readiness.blocking) ? readiness.blocking : [];
    const labels = new Map((summary.slides || []).map((slide, index) => [slide.slide_id, index + 1]));
    const pages = [...new Set(issues.map(issue => labels.get(issue.slide_id)).filter(Boolean))];
    const pageLabel = pages.length ? `第 ${pages.slice(0, 4).join('、')}${pages.length > 4 ? ' 等 ' + pages.length : ''} 页` : '';
    const first = issues[0] || {};
    const reason = first.reason;
    const target = { page: labels.get(first.slide_id), slideId: first.slide_id, annotationId: first.annotation_id };
    if (pages.length > 1 && issues.some(issue => issue.reason !== reason)) {
      return { ...target, message: pageLabel + '勾画未就绪，请逐页核对。' };
    }
    if (reason === 'auto_pending') return {message: `${pageLabel}正在自动勾画，完成后请重新检查。`, retry: true};
    const message = ({
      unconfirmed: '批注尚未确认，请核对后应用。',
      stale_target: '画面已变化，请重新框选或重画批注。',
      anchor_quote_mismatch: '讲稿已变化，请重新关联批注或手动起笔。',
      manual_calibration_stale: '配音已变化，请重新试听并设置起笔时间。',
      timeline_inputs_stale: '批注素材已更新，请重新核对并应用。',
      timeline_missing: '批注还没有生效，请重新应用。',
    })[reason] || '勾画未就绪，请检查后再生成 MP4。';
    return { ...target, message: pageLabel + message };
  }
  const enabled = summary.settings?.enabled === true;
  if (renderButton) renderButton.dataset.annotationExportMode = enabled ? 'include_confirmed' : 'off';
  if (!note || !enabled) return;
  const count = Number(readiness.skipped_ai_drafts) || 0;
  const omittedRows = (summary.slides || []).filter(row => row.plan_review_issues?.length);
  const omitted = omittedRows.length;
  if (!count && !omitted) return;
  const drafts = count ? `将跳过 ${count} 条 AI 草稿，草稿仍会保留。` : '';
  const rejected = omitted ? `有 ${omitted} 页的 AI 建议未通过检查，已排除。` : '';
  note.textContent = `MP4 只包含已确认批注。${drafts}${rejected}`;
  note.hidden = false;
  const skipped = readiness.skipped_by_slide || {};
  if (renderButton) {
    renderButton.textContent = '仅使用已确认批注生成 MP4';
    renderButton.dataset.annotationExportSignature = JSON.stringify([
      summary.settings?.revision, count, Object.entries(skipped).sort(),
      (summary.slides || []).filter(row => skipped[row.slide_id] || row.plan_review_issues?.length)
        .map(row => [row.slide_id, row.revision, row.plan_review_issues]),
    ]);
  }
  const repair = document.createElement?.('button');
  if (repair) {
    const slideId = summary.slides?.find(row => skipped[row.slide_id])?.slide_id
      || omittedRows[0]?.slide_id;
    repair.type = 'button';
    repair.id = 'step8-annotation-review-omissions';
    repair.className = 'secondary compact-action-btn';
    repair.textContent = '去核对批注';
    repair.onclick = () => {
      if (isCurrentWorkspaceProject(projectId, sessionVersion)) return openWorkspaceRepair(10, { slideId });
    };
    note.append(' ', repair);
  }
}

function appendStep8GateAction(id, label, onClick, projectId, sessionVersion) {
  const gate = document.getElementById('step8-render-gate');
  if (!gate) return;
  const action = document.createElement('button');
  action.type = 'button';
  action.id = id;
  action.className = 'secondary compact-action-btn';
  action.textContent = label;
  action.onclick = () => {
    if (isCurrentWorkspaceProject(projectId, sessionVersion)) return onClick();
  };
  gate.append(' ', action);
}

function setStep8AnnotationGate(block, projectId, sessionVersion) {
  setStep8RenderGate(block.message);
  appendStep8GateAction('step8-annotation-repair',
    block.retry ? '重新检查' : block.page ? `去第 ${block.page} 页核对` : '前往勾画标注',
    block.retry ? () => loadStep8Data()
      : () => openWorkspaceRepair(10, { slideId: block.slideId, annotationId: block.annotationId }),
    projectId, sessionVersion);
}

function setStep8AudioGate(audio, projectId, sessionVersion) {
  if (!audio) {
    setStep8RenderGate('暂时无法读取音频状态，请重新检查。');
    appendStep8GateAction('step8-audio-retry', '重新检查', () => loadStep8Data(), projectId, sessionVersion);
    return true;
  }
  if (audio.complete === true && audio.audio_confirmed === true) return false;
  const pages = (audio.slides || []).filter(slide => !slide.complete || slide.stale || slide.voice_config_stale);
  const positions = pages.map(slide => step8PageLabels.get(slide.slide_id)).filter(Boolean);
  const label = positions.length ? ('第 ' + positions.slice(0, 4).join('、')
    + (positions.length > 4 ? ' 等 ' + positions.length : '') + ' 页') : '部分页面';
  setStep8RenderGate(audio.complete === true ? '请试听并确认音频，再生成 MP4。'
    : label + '音频未就绪，请生成或更新音频。');
  appendStep8GateAction('step8-audio-repair', positions[0] ? `去第 ${positions[0]} 页处理` : '前往旁白与音频',
    () => openWorkspaceRepair(6, { slideId: pages[0]?.slide_id }), projectId, sessionVersion);
  return true;
}

function setStep8PresenterGate(presenter, projectId, sessionVersion) {
  setStep8RenderGate(presenter.message || '数字人素材未就绪');
  const retry = presenter.unknown;
  appendStep8GateAction('step8-presenter-repair', retry ? '重新检查' : '前往数字人讲解',
    retry ? () => loadStep8Data() : () => openWorkspaceRepair(9), projectId, sessionVersion);
}

function updateStep8OutputContentSummary(presenterReadiness) {
  const annotations = document.getElementById('step8-btn-render')?.dataset.annotationExportMode;
  const annotationLabel = annotations === 'include_confirmed' ? '仅使用已确认的勾画' : '不含勾画';
  const presenterLabel = presenterReadiness?.enabled ? '含数字人' : '不含数字人';
  setStep8Feedback('step8-output-content', `成片内容：画面与旁白 · ${annotationLabel} · ${presenterLabel}`);
}

async function loadStep8Data() {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  if (!projectId) return;
  ensureStep8OutputFeedback();
  // A route re-entry owns a new polling session, even for the same project.
  if (_step8RenderTaskId && (_step8RenderProjectId !== projectId
      || _step8RenderSessionVersion !== sessionVersion)) stopStep8RenderPolling();
  // Never show another project's history or leave export actions active during a readiness check.
  const panel = document.getElementById('step-panel-8');
  if (panel && panel.dataset.outputProject !== projectId) {
    panel.dataset.outputProject = projectId;
    document.getElementById('step8-video-list')?.replaceChildren();
    document.getElementById('step8-result-box').style.display = 'none';
    showStep8PptxResults([]);
  }
  if (!_step8RenderTaskId) document.getElementById('step8-loading').style.display = 'none';
  if (!_step8PptxJobId) document.getElementById('step8-pptx-loading').style.display = 'none';
  const presenter = document.getElementById('step8-digital-human-message');
  if (presenter) presenter.textContent = '正在读取数字人状态…';
  const pptx = document.getElementById('step8-btn-pptx');
  const srt = document.getElementById('step8-btn-download-srt');
  if (pptx) { pptx.disabled = true; pptx.title = '正在检查导出条件…'; }
  if (srt) { srt.disabled = true; srt.title = '正在检查字幕…'; }
  setStep8Feedback('step8-render-feedback', '');
  setStep8Feedback('step8-output-content', '');
  setStep8Feedback('step8-pptx-feedback', '');
  setStep8Feedback('step8-srt-feedback', '');
  const annotationNote = document.getElementById('step8-annotation-note');
  if (annotationNote) annotationNote.hidden = true;
  const oldError = document.getElementById('step8-error-box');
  if (oldError) oldError.style.display = 'none';
  setStep8Feedback('step8-pptx-error', '');
  setStep8RenderGate('正在检查视频输出所需的分镜和音频…');
  step8PageLabels = new Map();
  const contract = await API.getOptional(`/api/projects/${projectId}/steps/2/result`).catch(() => null);
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  if (!contract?.success || !contract.contract?.slides?.length) {
    const pptxLabel = document.getElementById('step8-pptx-readiness');
    if (pptxLabel) { pptxLabel.textContent = ''; pptxLabel.hidden = true; }
    step8RenderReadiness = { hasContract: false, audioComplete: false, audioConfirmed: false };
    const loadError = !contract ? '未能读取分镜，请重新打开作品输出后再试。' : '';
    setStep8RenderGate(loadError || '请先完成分镜规划并准备图片，再生成 MP4。');
    const pptxReason = loadError || '请先完成分镜规划，并在第 3 步确认图片。';
    const srtReason = loadError || '请先准备分镜和逐页字幕。';
    if (pptx) pptx.title = pptxReason;
    if (srt) srt.title = srtReason;
    setStep8Feedback('step8-pptx-feedback', pptxReason);
    setStep8Feedback('step8-srt-feedback', srtReason);
    if (presenter) presenter.textContent = loadError || '尚未生成可用于输出的分镜。';
    // No storyboard blocks a new export, not downloads of previously published files.
    const [, history] = await Promise.all([
      loadStep8PptxData(projectId, sessionVersion, false),
      API.get(`/api/projects/${projectId}/videos`, { silent: true }).catch(() => null),
    ]);
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (history?.videos?.length) showStep8VideoResult(history.videos);
    else if (history) document.getElementById('step8-result-box').style.display = 'none';
    else setStep8OutputError('无法读取视频记录', '请重新打开作品输出后再试。');
    return;
  }
  step8PageLabels = new Map(contract.contract.slides.map((slide, index) => [slide.slide_id, index + 1]));
  const [,, presenterReadiness, annotationBlock] = await Promise.all([
    loadStep8PptxData(projectId, sessionVersion),
    refreshStep8SubtitleExport(projectId, sessionVersion),
    refreshStep8DigitalHumanStatus(projectId, sessionVersion),
    refreshStep8AnnotationNote(projectId, sessionVersion),
  ]);
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  const audioReadiness = await API.get(`/api/projects/${projectId}/steps/7/audio-status`, { silent: true }).catch(() => null);
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  step8RenderReadiness = {
    hasContract: true,
    audioComplete: audioReadiness?.complete === true,
    audioConfirmed: audioReadiness?.audio_confirmed === true,
  };
  const audioBlocked = setStep8AudioGate(audioReadiness, projectId, sessionVersion);
  const presenterBlocked = presenterReadiness?.enabled && !presenterReadiness.canRender;
  const inputsReady = !audioBlocked && !annotationBlock && !presenterBlocked;
  if (!audioBlocked && annotationBlock) {
    setStep8AnnotationGate(annotationBlock, projectId, sessionVersion);
  } else if (!audioBlocked && presenterBlocked) {
    setStep8PresenterGate(presenterReadiness, projectId, sessionVersion);
  } else if (inputsReady) {
    setStep8RenderGate('正在检查视频任务状态…');
    updateStep8OutputContentSummary(presenterReadiness);
  }
  try {
    // 先检查是否有进行中的渲染任务（页面刷新后恢复轮询）
    const statusRes = await API.get(`/api/projects/${projectId}/steps/8/render-status`, { silent: true }).catch(() => null);
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    // A failed status check must not hide existing files or allow duplicate submissions.
    if (!statusRes?.success) {
      if (inputsReady) {
        setStep8RenderGate('无法读取视频任务状态，请重新检查，避免重复生成。');
        appendStep8GateAction('step8-render-retry-read', '重新检查',
          () => loadStep8Data(), projectId, sessionVersion);
      }
    } else if (inputsReady) {
      setStep8RenderGate('');
    }
    if (statusRes?.success && statusRes.kind !== 'preview' && (statusRes.status === 'rendering' || statusRes.status === 'queued')) {
      document.getElementById('step8-loading').style.display = 'inline-flex';
      if (statusRes.status === 'queued') {
        updateStep8LoadingText(null, 0, statusRes.queue_ahead ?? 0);
      } else {
        updateStep8LoadingText(statusRes.stage_label, statusRes.elapsed_sec, undefined, statusRes);
      }
      const renderBtn = document.getElementById('step8-btn-render');
      if (renderBtn) renderBtn.disabled = true;
      startStep8RenderPolling(statusRes.task_id, projectId, sessionVersion);
      // 同时显示已有视频
      if (statusRes.videos && statusRes.videos.length > 0) {
        showStep8VideoResult(statusRes.videos);
      }
      return;
    }
    if (statusRes?.success && statusRes.kind !== 'preview' && (statusRes.status === 'interrupted' || statusRes.status === 'error')) {
      setStep8OutputError(
        statusRes.status === 'interrupted' ? '视频任务已中断' : '上次视频生成失败',
        renderFailureText(statusRes.error), { showLog: statusRes.status === 'error' },
      );
    }

    const res = await API.get(`/api/projects/${projectId}/videos`);
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (res.success && Array.isArray(res.videos) && res.videos.length > 0) {
      showStep8VideoResult(res.videos);
      window.refreshOneClickDelivery?.(projectId);
    } else {
      document.getElementById('step8-result-box').style.display = 'none';
      document.getElementById('step8-btn-render').style.display = 'inline-flex';
    }
  } catch (e) {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    setStep8OutputError('无法读取视频记录', '请重新打开作品输出后再试。');
  }
}

async function refreshStep8SubtitleExport(
  projectId = state.currentProject?.id,
  sessionVersion = workspaceNavigationVersion,
) {
  const button = document.getElementById('step8-btn-download-srt');
  if (!projectId || !isCurrentWorkspaceProject(projectId, sessionVersion) || !button) return null;
  try {
    const readiness = await API.get(
      `/api/projects/${projectId}/subtitles/readiness`,
    );
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return null;
    const ready = readiness.ready === true;
    button.disabled = !ready;
    button.dataset.subtitleReady = ready ? 'true' : 'false';
    button.title = step8SrtStatusLabel(readiness.message || (ready ? '字幕文件可下载' : '字幕文件暂不可导出'));
    setStep8Feedback('step8-srt-feedback', ready ? '' : button.title);
    return readiness;
  } catch (error) {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return null;
    button.disabled = true;
    button.dataset.subtitleReady = 'false';
    button.title = error?.message || '字幕状态读取失败';
    setStep8Feedback('step8-srt-feedback', '暂时无法读取字幕状态，请重新打开输出页后再试。');
    return null;
  }
}

async function downloadStep8Subtitles(item = null, sourceButton = null) {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  const button = sourceButton || document.getElementById('step8-btn-download-srt');
  if (!projectId || !button || button.disabled || (item && (!item.artifact_id || !item.subtitle_available))) return;
  const suffix = item ? `?artifact_id=${encodeURIComponent(item.artifact_id)}` : '';
  const previousLabel = button.innerHTML;
  button.disabled = true;
  button.innerHTML = '<span class="button-spinner"></span> 正在准备字幕…';
  try {
    const blob = await API.getBinary(`/api/projects/${projectId}/subtitles.srt${suffix}`, { silent: true });
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    const anchor = document.createElement('a');
    const objectUrl = URL.createObjectURL(blob);
    anchor.href = objectUrl;
    anchor.download = item
      ? String(item.download_filename || item.filename).replace(/\.mp4$/i, '.srt')
      : `${projectId}-1x-subtitles.srt`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
    showToast('字幕 SRT 已开始下载。');
  } catch (error) {
    if (isCurrentWorkspaceProject(projectId, sessionVersion)) {
      showToast(`字幕无法导出：${error.message}`, 7000);
      if (!item) await refreshStep8SubtitleExport(projectId, sessionVersion);
    }
  } finally {
    if (button?.isConnected && isCurrentWorkspaceProject(projectId, sessionVersion)) {
      button.innerHTML = previousLabel;
      button.disabled = item ? false : button.dataset.subtitleReady !== 'true';
    }
  }
}

async function runStep8Render() {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  if (!projectId || document.getElementById('step8-btn-render')?.disabled) return;
  if (!step8RenderReadiness.hasContract) {
    showToast('请先完成分镜规划并准备图片');
    return;
  }
  if (!step8RenderReadiness.audioComplete) {
    showToast('请先生成全部页面音频');
    return;
  }
  if (!step8RenderReadiness.audioConfirmed) {
    showToast('请先试听并确认音频，再生成视频');
    return;
  }
  const renderBtn = document.getElementById('step8-btn-render');
  if (renderBtn?.disabled) return;
  setStep8Feedback('step8-render-feedback', '');
  const expectedAnnotationExport = renderBtn?.dataset.annotationExportSignature || '';
  const expectedAnnotationMode = renderBtn?.dataset.annotationExportMode || '';
  if (renderBtn) renderBtn.disabled = true;
  let keepRenderButtonDisabled = false;
  try {
    const panel = window.DigitalHumanPanel;
    if (panel?.waitForPendingPersistence) {
      await panel.waitForPendingPersistence();
      if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    }
    const [digitalHumanStatus, annotationBlock, audioStatus] = await Promise.all([
      refreshStep8DigitalHumanStatus(projectId, sessionVersion),
      refreshStep8AnnotationNote(projectId, sessionVersion),
      API.get(`/api/projects/${projectId}/steps/7/audio-status`, { silent: true }).catch(() => null),
    ]);
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (setStep8AudioGate(audioStatus, projectId, sessionVersion)) {
      setStep8Feedback('step8-output-content', '');
      return;
    }
    if (annotationBlock) {
      setStep8Feedback('step8-output-content', '');
      setStep8AnnotationGate(annotationBlock, projectId, sessionVersion);
      return;
    }
    if (digitalHumanStatus?.enabled && !digitalHumanStatus.canRender) {
      setStep8Feedback('step8-output-content', '');
      setStep8PresenterGate(digitalHumanStatus, projectId, sessionVersion);
      return;
    }
    updateStep8OutputContentSummary(digitalHumanStatus);
    if ((renderBtn?.dataset.annotationExportSignature || '') !== expectedAnnotationExport
        || (renderBtn?.dataset.annotationExportMode || '') !== expectedAnnotationMode) {
      setStep8Feedback('step8-render-feedback', '勾画状态已更新，请查看本次成片内容，再点一次生成。');
      return;
    }
    keepRenderButtonDisabled = true;
  } catch (error) {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    const message = error?.message || '数字人设置保存失败，请重试。';
    setStep8OutputError('数字人设置未保存', message);
    showToast(`❌ ${message}`, 7000);
    return;
  } finally {
    if (!keepRenderButtonDisabled
      && isCurrentWorkspaceProject(projectId, sessionVersion)
      && document.getElementById('step8-loading').style.display !== 'inline-flex') {
      updateStep8RenderButtonState(renderBtn);
    }
  }
  document.getElementById('step8-loading').style.display = 'inline-flex';
  document.getElementById('step8-loading-text').innerText = '视频渲染中...';
  document.getElementById('step8-error-box').style.display = 'none';
  showToast('🎬 Remotion 渲染进程已启动，请稍候片刻...');

  try {
    const res = await API.post(`/api/projects/${projectId}/steps/8/render`);
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (res.success && res.task_id) {
      // 异步任务已启动，开始轮询
      if (res.status === 'queued') updateStep8LoadingText(null, 0, res.queue_ahead ?? null);
      else updateStep8LoadingText(res.stage_label, res.elapsed_sec, undefined, res);
      startStep8RenderPolling(res.task_id, projectId, sessionVersion);
    } else if (res.success && res.videos) {
      // 已有渲染任务在进行中，直接显示当前视频列表
      showStep8VideoResult(res.videos);
      document.getElementById('step8-loading').style.display = 'none';
      updateStep8RenderButtonState(renderBtn);
    } else {
      throw new Error(res?.error || res?.detail || '服务器没有返回视频渲染任务编号。');
    }
  } catch(e) {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    console.error('Step 8 render start failed:', e);
    if ([400, 409].includes(e?.status)) {
      await loadStep8Data();
      if (!isCurrentWorkspaceProject(projectId, sessionVersion) || renderBtn?.dataset.inputBlocked === 'true') return;
    }
    const message = renderFailureText(e?.message);
    setStep8OutputError('视频渲染失败', message, { showLog: true });
    document.getElementById('step8-loading').style.display = 'none';
    updateStep8RenderButtonState(renderBtn);
    showToast(`❌ 渲染失败: ${message}`, 7000);
  }
}

let _step8PptxPollTimer = null;
let _step8PptxJobId = null;
let _step8PptxProjectId = null;
let _step8PptxSessionVersion = null;

function stopStep8PptxPolling() {
  if (_step8PptxPollTimer) {
    clearInterval(_step8PptxPollTimer);
    _step8PptxPollTimer = null;
  }
  _step8PptxJobId = null;
  _step8PptxProjectId = null;
  _step8PptxSessionVersion = null;
}

function formatArtifactBytes(value) {
  const bytes = Number(value || 0);
  if (!Number.isFinite(bytes) || bytes <= 0) return '未知大小';
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function pptxStageLabel(stage) {
  return ({
    queued: '等待生成',
    validating: '检查页面',
    composing: '写入幻灯片',
    verifying: '校验 PPTX',
    completed: '生成完成',
  })[stage] || '生成 PPTX';
}

function renderFailureText(error) {
  const raw = String(error || '').trim();
  if (/failed to launch.*browser|chrome-headless-shell|browser.*executable/i.test(raw)) {
    return '渲染浏览器未能启动。请检查浏览器组件是否安装完整，重启应用后重试。';
  }
  if (/libcuda|cannot load.*nvenc|no nvenc|cuda_error/i.test(raw)) {
    return '当前设备无法使用 GPU 编码。请在创作配置中切换到 CPU，再重试。';
  }
  if (/ENOSPC|no space left/i.test(raw)) return '磁盘空间不足。请腾出空间后重试。';
  if (!raw || raw.length > 240 || /traceback|node_modules|\n\s+at |\bError:|\[object Object\]/i.test(raw)) {
    return '视频未能生成。请检查本地渲染组件和磁盘空间后重试。';
  }
  return raw;
}

function setStep8OutputError(title, message, options = {}) {
  const titleNode = document.getElementById('step8-error-title');
  const messageNode = document.getElementById('step8-error-message');
  const logHint = document.getElementById('step8-error-log-hint');
  const box = document.getElementById('step8-error-box');
  if (titleNode) titleNode.innerText = title || '输出失败';
  if (messageNode) messageNode.innerText = message || '输出失败，请重试。';
  if (logHint) logHint.style.display = options.showLog ? 'block' : 'none';
  if (box) box.style.display = 'block';
}

function updateStep8PptxLoading(job) {
  const loading = document.getElementById('step8-pptx-loading');
  const text = document.getElementById('step8-pptx-loading-text');
  setUiTaskState(text, job?.status === 'queued' ? 'queued' : 'running', text?.textContent || '准备导出');
  const button = document.getElementById('step8-btn-pptx');
  if (loading) { loading.style.display = 'inline-flex'; loading.dataset.taskState = job?.status === 'queued' ? 'queued' : 'running'; }
  if (button) button.disabled = true;
  if (text) {
    // 排队中的导出任务：显示全局队列位次（queue_ahead 为前面的同类任务数）。
    const ahead = Number(job?.queue_ahead);
    if (job?.status === 'queued') {
      text.innerText = Number.isFinite(ahead) && ahead > 0
        ? `PPTX · 排队中，前面还有 ${ahead} 个生成任务…` : 'PPTX · 排队中，等待生成…';
      return;
    }
    const progress = Number(job?.progress || 0);
    text.innerText = `PPTX · ${pptxStageLabel(job?.stage)}${progress > 0 ? ` · ${progress}%` : ''}…`;
  }
}

function startStep8PptxPolling(
  jobId,
  projectId = state.currentProject?.id,
  sessionVersion = workspaceNavigationVersion,
) {
  stopStep8PptxPolling();
  _step8PptxJobId = jobId;
  _step8PptxProjectId = projectId;
  _step8PptxSessionVersion = sessionVersion;
  const poll = async () => {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)
      || _step8PptxJobId !== jobId
      || _step8PptxProjectId !== projectId
      || _step8PptxSessionVersion !== sessionVersion) {
      stopStep8PptxPolling();
      return;
    }
    try {
      const res = await API.get(
        `/api/projects/${projectId}/jobs/${encodeURIComponent(jobId)}`,
        { silent: true },
      );
      if (!isCurrentWorkspaceProject(projectId, sessionVersion)
        || _step8PptxProjectId !== projectId
        || _step8PptxSessionVersion !== sessionVersion) return;
      const job = res.job || {};
      if (job.status === 'queued' || job.status === 'running') {
        updateStep8PptxLoading(job);
        return;
      }
      stopStep8PptxPolling();
      document.getElementById('step8-pptx-loading').style.display = 'none';
      if (job.status === 'succeeded') {
        showToast('PPTX 已生成，可以下载。');
        await loadStep8PptxData(projectId, sessionVersion);
        refreshCurrentProjectStatus(8).catch(() => {});
      } else {
        showStep8PptxError(
          job.status === 'interrupted' ? 'PPTX 任务已中断' : 'PPTX 生成失败',
          job.error || '生成失败，请重新生成。',
        );
        await refreshStep8PptxReadiness(projectId, sessionVersion);
      }
    } catch (error) {
      console.error('PPTX job polling failed:', error);
      if (isCurrentWorkspaceProject(projectId, sessionVersion)) {
        setUiTaskState(document.getElementById('step8-pptx-loading-text'), 'reconnecting', '状态连接中断，正在重试');
        const loading = document.getElementById('step8-pptx-loading');
        if (loading) loading.dataset.taskState = 'reconnecting';
      }
    }
  };
  poll();
  _step8PptxPollTimer = setInterval(poll, 1200);
}

async function refreshStep8PptxReadiness(
  projectId = state.currentProject?.id,
  sessionVersion = workspaceNavigationVersion,
  updateButton = true,
) {
  const button = document.getElementById('step8-btn-pptx');
  const label = document.getElementById('step8-pptx-readiness');
  if (!projectId || !isCurrentWorkspaceProject(projectId, sessionVersion) || !button || !label) return null;
  const readiness = await API.get(
    `/api/projects/${projectId}/exports/pptx/readiness`,
  );
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return null;
  label.classList.toggle('ready', readiness.ready === true);
  label.classList.toggle('blocked', readiness.ready !== true);
  // Keep the title bar free of status badges. Blockers belong beside the export action.
  label.textContent = '';
  label.hidden = true;
  const issues = Array.isArray(readiness.issues)
    ? readiness.issues.map(item => item.message).filter(Boolean) : [];
  const reason = issues.join('；') || readiness.message || '请在第 3 步确认全部页面图片。';
  button.title = readiness.ready ? '生成图片型 PPTX' : reason;
  setStep8Feedback('step8-pptx-feedback', readiness.ready ? '' : reason);
  if (updateButton) button.disabled = readiness.ready !== true || Boolean(_step8PptxJobId);
  return readiness;
}

async function loadStep8PptxData(
  projectId = state.currentProject?.id,
  sessionVersion = workspaceNavigationVersion,
  hasSlides = true,
) {
  if (!projectId || !isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  const [readiness, exportsResult, jobsResult] = await Promise.allSettled([
    hasSlides ? refreshStep8PptxReadiness(projectId, sessionVersion, false) : null,
    API.get(`/api/projects/${projectId}/exports`, { silent: true }),
    API.get(`/api/projects/${projectId}/jobs?job_type=pptx_export`, { silent: true }),
  ]);
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  const button = document.getElementById('step8-btn-pptx');
  if (exportsResult.status === 'fulfilled') showStep8PptxResults(exportsResult.value.artifacts || []);
  else showStep8PptxError('无法读取 PPTX 记录', '请重新打开作品输出后再试。');

  const active = jobsResult.value?.jobs?.find(job => (
    job.status === 'queued' || job.status === 'running'
  ));
  if (active) {
    updateStep8PptxLoading(active);
    startStep8PptxPolling(active.id, projectId, sessionVersion);
  } else if (jobsResult.status === 'fulfilled') {
    stopStep8PptxPolling();
    const loading = document.getElementById('step8-pptx-loading');
    if (loading) loading.style.display = 'none';
    if (button) button.disabled = !readiness.value?.ready;
  }
  if (readiness.status === 'rejected' || jobsResult.status === 'rejected') {
    const message = 'PPTX 状态读取失败，请重新打开作品输出后再试。';
    if (button) { button.disabled = true; button.title = message; }
    setStep8Feedback('step8-pptx-feedback', message);
  }
}

async function runStep8PptxExport() {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  const button = document.getElementById('step8-btn-pptx');
  if (!projectId || button?.disabled) return;
  if (button) button.disabled = true;
  setStep8Feedback('step8-pptx-error', '');
  updateStep8PptxLoading({ status: 'queued', stage: 'queued', progress: 0 });
  try {
    const res = await API.post(`/api/projects/${projectId}/exports/pptx`, {});
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (!res.job?.id) throw new Error('服务器没有返回 PPTX 任务编号');
    showToast(res.reused ? '已有 PPTX 任务正在进行。' : 'PPTX 生成任务已启动。');
    startStep8PptxPolling(res.job.id, projectId, sessionVersion);
  } catch (error) {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    document.getElementById('step8-pptx-loading').style.display = 'none';
    showStep8PptxError('PPTX 无法生成', error.message);
    if (isCurrentWorkspaceProject(projectId, sessionVersion)) {
      await refreshStep8PptxReadiness(projectId, sessionVersion).catch(() => {});
    }
  }
}

function showStep8PptxResults(artifacts) {
  const box = document.getElementById('step8-pptx-result-box');
  const list = document.getElementById('step8-pptx-list');
  if (!box || !list) return;
  const items = Array.isArray(artifacts) ? artifacts : [];
  if (!items.length) {
    list.hidden = true;
    list.innerHTML = '';
    return;
  }
  list.innerHTML = items.map((item, index) => {
    const created = item.created_at ? new Date(item.created_at).toLocaleString() : '';
    const stateBadge = item.exists === false
      ? '<span class="step8-legacy-badge">文件已缺失</span>'
      : item.artifact_state === 'current'
      ? '<span class="step8-current-badge">当前内容</span>'
      : item.artifact_state === 'stale'
        ? '<span class="step8-legacy-badge">输入已变化</span>'
        : '<span class="step8-legacy-badge">历史版本 · 状态未知</span>';
    return `
      <article class="step8-pptx-card">
        <div class="step8-pptx-icon" aria-hidden="true">
          <svg class="icon" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><path d="M8 13h8M8 17h5"></path></svg>
        </div>
        <div class="step8-pptx-main">
          <div class="step8-pptx-name">
            <strong>${index === 0 ? '最新 PPTX' : `历史 PPTX ${index + 1}`}</strong>
            ${stateBadge}
          </div>
          <div class="step8-pptx-meta">
            <span>${Number(item.slide_count || 0)} 页</span>
            <span>${formatArtifactBytes(item.size_bytes)}</span>
            <span>${escHtml(created || item.filename || '')}</span>
          </div>
        </div>
        <div class="step8-pptx-actions">
          ${item.exists ? `
            <a href="${escHtml(item.download_url || '')}" download class="btn success">
              <svg class="icon" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 3v12"></path></svg>
              下载 PPTX
            </a>
          ` : ''}
          <button class="danger compact-action-btn step8-pptx-delete" type="button" data-artifact-id="${escHtml(item.id || '')}">
            ${item.exists === false ? '删除记录' : '删除'}
          </button>
        </div>
      </article>
    `;
  }).join('');
  list.querySelectorAll('.step8-pptx-delete').forEach((button, index) => {
    button.addEventListener('click', () => deleteStep8Pptx(button.dataset.artifactId || '', items[index]));
  });
  list.hidden = false;
}

function deleteStep8Pptx(artifactId, item = {}) {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  if (!artifactId || !isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  const title = item.exists === false ? '删除 PPTX 记录' : '删除 PPTX';
  const message = item.exists === false
    ? `文件已缺失。确定删除「${item.filename || '该 PPTX'}」的历史记录吗？`
    : `确定删除本地文件「${item.filename || '该 PPTX'}」吗？删除后无法恢复。`;
  return showCustomConfirm(
    title, message,
    async () => {
      if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
      try {
        const res = await API.fetch(
          `/api/projects/${encodeURIComponent(projectId)}/exports/${encodeURIComponent(artifactId)}`,
          { method: 'DELETE', silent: true },
        );
        if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
        if (!res.success) throw new Error(res.detail || '删除 PPTX 失败。');
        showStep8PptxResults(res.artifacts || []);
        showToast('PPTX 已删除。');
      } catch (error) {
        if (isCurrentWorkspaceProject(projectId, sessionVersion)) {
          showToast(`删除 PPTX 失败：${error.message}`, 7000);
        }
      }
    }, null, { danger: true, confirm: title },
  );
}

function showStep8VideoResult(videos, requestedUrl = null) {
  document.getElementById('step8-btn-render').style.display = 'inline-flex';
  const list = document.getElementById('step8-video-list');
  if (!list) return;
  const items = Array.isArray(videos) ? videos : [];
  if (!items.length) {
    list.innerHTML = '<div class="soft-outline step6-empty-state ws-empty">暂无渲染记录。</div>';
  } else {
    const currentFull = item => !item.is_speed_variant && (!item.kind || item.kind === 'full')
      && item.artifact_state === 'current';
    const requested = requestedUrl
      ? items.findIndex(item => currentFull(item) && item.url === requestedUrl)
      : -1;
    const primary = requested >= 0 ? requested : items.findIndex(currentFull);
    let history = 0;
    list.innerHTML = items.map((item, idx) => {
      const label = item.kind === 'preview' ? '单页预览 (.MP4)' : item.is_speed_variant
        ? '调速视频 (.MP4)' : idx === primary ? '成片视频 (.MP4)' : `历史版本 ${++history}`;
      const url = `${item.url}?t=${Date.now()}`;
      const downloadLabel = item.kind === 'preview' ? '下载单页预览'
        : item.is_speed_variant ? '下载调速版' : idx === primary ? '下载 MP4' : '下载历史版本';
      const created = item.created_at ? new Date(item.created_at).toLocaleString() : '';
      const playbackRate = Number(item.playback_rate || 1);
      const speedLabel = `${playbackRate.toFixed(2).replace(/0+$/, '').replace(/\.$/, '')}×`;
      const totalElapsed = idx === primary
        ? formatProjectTotalElapsed(item.project_total_elapsed_sec)
        : '';
      const artifactBadge = item.artifact_state === 'current'
        ? '<span class="step8-current-badge">已就绪</span>'
        : item.artifact_state === 'stale'
          ? '<span class="step8-legacy-badge">输入已变化 · 需重渲染</span>'
          : item.artifact_state === 'invalid'
            ? '<span class="step8-legacy-badge">元数据损坏</span>'
            : '<span class="step8-legacy-badge">历史版本 · 状态未知</span>';
      return `
        <div class="step8-video-card">
          <div class="step8-video-card-head">
            <strong>
              ${label}
              <span class="step8-video-metadata" hidden></span>
              ${item.is_speed_variant ? `<span class="step8-speed-badge">${escHtml(speedLabel)} 调速版</span>` : ''}
              ${totalElapsed ? `<span class="step8-video-total-elapsed">总耗时：${escHtml(totalElapsed)}</span>` : ''}
              ${artifactBadge}
            </strong>
            <span>${escHtml(created || item.filename || '')}</span>
          </div>
          <div class="video-preview-box">
            <video src="${escHtml(url)}" data-video-filename="${escHtml(item.filename || '')}" controls playsinline preload="metadata"></video>
          </div>
          <div class="step8-video-actions">
            ${item.is_speed_variant ? `
              <span class="step8-speed-source">已按 ${escHtml(speedLabel)} 生成，可直接下载</span>
            ` : `
              <label class="step8-speed-control">
                <span>导出语速</span>
                <select aria-label="导出语速" class="step8-speed-select" data-filename="${escHtml(item.filename || '')}">
                  ${[0.8, 0.9, 1, 1.1, 1.2, 1.25, 1.3, 1.4, 1.5].map(rate => `<option value="${rate}" ${rate === 1 ? 'selected' : ''}>${rate}×</option>`).join('')}
                </select>
              </label>
              <button class="secondary compact-action-btn step8-speed-generate" type="button" data-filename="${escHtml(item.filename || '')}">
                生成调速 MP4
              </button>
            `}
            <a href="${escHtml(item.url)}" download="${escHtml(item.download_filename || item.filename || 'video.mp4')}" class="btn success" style="text-decoration: none;">
              <svg class="icon" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 3v12"></path></svg>
              ${downloadLabel}
            </a>
            ${item.subtitle_available && item.artifact_id
              ? `<button type="button" class="secondary compact-action-btn step8-video-srt" data-index="${idx}">下载 ${escHtml(speedLabel)} 字幕</button>`
              : '<span class="step8-speed-source">此版本无匹配字幕</span>'}
            <button class="danger compact-action-btn step8-video-delete" type="button" data-filename="${escHtml(item.filename || '')}">
              删除视频
            </button>
          </div>
        </div>
      `;
    }).join('');
    // Hydrate rebuilt cards before measuring the player's available height.
    window.refreshPptSelectMenus?.();
    list.querySelectorAll('.step8-speed-generate').forEach(button => {
      const select = button.closest('.step8-video-card')?.querySelector('.step8-speed-select');
      const syncRate = () => {
        const original = Number(select?.value || 1) === 1;
        button.disabled = original || button.getAttribute('aria-busy') === 'true';
        button.title = original ? '1× 为原速，可直接下载。请选择其他语速后再生成。' : '';
      };
      select?.addEventListener('change', syncRate);
      syncRate();
      button.addEventListener('click', () => {
        generateStep8SpeedVideo(button.dataset.filename || '', Number(select?.value || 1), button);
      });
    });
    list.querySelectorAll('.step8-video-srt').forEach(button => {
      button.addEventListener('click', () => {
        const item = items[Number(button.dataset.index)];
        if (item) downloadStep8Subtitles(item, button);
      });
    });
    list.querySelectorAll('.step8-video-delete').forEach(button => {
      button.addEventListener('click', () => {
        deleteStep8Video(button.dataset.filename || '');
      });
    });
  }
  document.getElementById('step8-result-box').style.display = 'block';
}

async function generateStep8SpeedVideo(filename, speed, button) {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  if (!filename || !Number.isFinite(speed) || !isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  if (Math.abs(speed - 1) < 0.001) {
    showToast('当前是 1× 原速，直接点击“下载 MP4”即可。');
    return;
  }
  const originalText = button?.textContent || '生成调速 MP4';
  if (button) {
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    button.innerHTML = '<span class="button-spinner"></span> 正在生成调速版...';
  }
  try {
    const res = await API.post(
      `/api/projects/${encodeURIComponent(projectId)}/videos/${encodeURIComponent(filename)}/speed`,
      { speed }, { silent: true },
    );
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (res.success) {
      showStep8VideoResult(res.videos || (res.video ? [res.video] : []));
      showToast(`已生成 ${speed}× 调速版，下载按钮会下载调速后的 MP4。`);
    }
  } catch (error) {
    if (isCurrentWorkspaceProject(projectId, sessionVersion)) {
      showToast(`调速视频生成失败：${error.message}`, 7000);
    }
  } finally {
    if (button?.isConnected) {
      button.removeAttribute('aria-busy');
      const select = button.closest('.step8-video-card')?.querySelector('.step8-speed-select');
      button.disabled = Number(select?.value || speed) === 1;
      button.textContent = originalText;
    }
  }
}

function deleteStep8Video(filename) {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  const owns = () => isCurrentWorkspaceProject(projectId, sessionVersion);
  if (!filename || !owns()) return;
  return showCustomConfirm(
    '删除渲染视频',
    `确定删除本地视频 ${filename} 吗？删除后无法恢复。`,
    async () => {
      if (!owns()) return;
      // Release only players of this exact file before asking Windows to unlink.
      const players = [...document.querySelectorAll('#step8-video-list video[data-video-filename]')]
        .filter(video => video.dataset.videoFilename === filename);
      const sources = players.map(video => [video, video.getAttribute('src')]);
      for (const [video] of sources) {
        try { video.pause(); } catch (_) {}
        video.removeAttribute('src');
        try { video.load(); } catch (_) {}
      }
      if (players.length) await new Promise(resolve => setTimeout(resolve, 300));
      if (!owns()) return;
      try {
        const res = await API.fetch(
          `/api/projects/${encodeURIComponent(projectId)}/videos/${encodeURIComponent(filename)}`,
          { method: 'DELETE', silent: true },
        );
        if (!owns()) return;
        if (!res.success) throw new Error(res.detail || '删除视频失败。');
        showStep8VideoResult(res.videos || []);
        showToast('本地视频已删除。');
      } catch (error) {
        if (!owns()) return;
        for (const [video, source] of sources) {
          if (source && video.isConnected) video.setAttribute('src', source);
        }
        showToast(`删除视频失败：${error.message}`, 7000);
      }
    }, null, { danger: true, confirm: '删除视频' }
  );
}

window.deleteStep8Video = deleteStep8Video;
window.deleteStep8Pptx = deleteStep8Pptx;
window.downloadStep8Subtitles = downloadStep8Subtitles;

document.getElementById('step8-btn-download-srt')?.addEventListener(
  'click',
  () => downloadStep8Subtitles(),
);

