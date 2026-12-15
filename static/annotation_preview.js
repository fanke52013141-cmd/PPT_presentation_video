// Formal audio + Reveal + ink preview. Uses the exact Remotion video component.
const ANNOTATION_PREVIEW = { prepared: null, loading: null, request: null, submissions: new Map() };
const ANNOTATION_PREVIEW_REFRESH = '保存并更新预览';
const ANNOTATION_PREVIEW_OLD = '起笔时间已修改；当前播放的是旧预览。请保存并更新后核对笔迹。';

function annotationVideoAudioTime(frame, fps, audioTimeline, slideDuration) {
  const pageTime = frame / fps;
  const delay = Number(audioTimeline.audio_start_sec || 0);
  const contentDuration = Number(audioTimeline.audio_content_duration_sec);
  const end = Number.isFinite(contentDuration) && contentDuration > 0 ? Math.min(slideDuration, delay + contentDuration) : Math.min(slideDuration, Number(audioTimeline.duration_sec) || slideDuration);
  return fps > 0 && Number.isFinite(pageTime) && pageTime >= delay && pageTime < end ? pageTime - delay : null;
}

function ownsAnnotationPreviewRequest(request) {
  return ANNOTATION_PREVIEW.request === request
    && ANNOTATIONS_WS.projectId === request.projectId
    && ANNOTATIONS_WS.page.slide_id === request.slideId
    && ANNOTATIONS_WS.pageGeneration === request.pageGeneration;
}

function annotationPreviewSnapshotCurrent(prepared) {
  return prepared.projectId === ANNOTATIONS_WS.projectId
    && prepared.slideId === ANNOTATIONS_WS.page.slide_id
    && prepared.pageGeneration === ANNOTATIONS_WS.pageGeneration
    && prepared.revision === ANNOTATIONS_WS.page.revision
    && prepared.editGeneration === (ANNOTATIONS_WS.editGeneration || 0)
    && !ANNOTATIONS_WS.saveInFlight && !ANNOTATIONS_WS.pendingOps.length
    && !ANNOTATIONS_WS.failedOps.length && !ANNOTATIONS_WS.conflict;
}

function annotationPreviewSavedJob(key) {
  try { return JSON.parse(sessionStorage.getItem(key) || 'null'); } catch (_) { return null; }
}

async function annotationPreviewJob(request, revision, key) {
  const existing = annotationPreviewSavedJob(key);
  if (existing?.jobId) return existing;
  // Closing and immediately reopening while the POST is in flight must not
  // submit a second build. The acknowledged job remains resumable on return.
  if (ANNOTATION_PREVIEW.submissions.has(key)) return ANNOTATION_PREVIEW.submissions.get(key);
  const { projectId, slideId } = request;
  const pending = (async () => {
    const job = await API.post(`${annotationsApiBase(projectId)}/jobs`, {
      operation: 'preview', slide_ids: [slideId], expected_revision: revision,
      include_ai_drafts: request.includeDrafts === true,
      request_key: `preview-${slideId}-${revision}-${request.includeDrafts ? 'review' : 'output'}-${Date.now()}`,
    }, {silent: true});
    const saved = {jobId: job.job_id};
    sessionStorage.setItem(key, JSON.stringify(saved));
    return saved;
  })();
  ANNOTATION_PREVIEW.submissions.set(key, pending);
  try { return await pending; } finally { ANNOTATION_PREVIEW.submissions.delete(key); }
}

function renderAnnotationPreviewProgress(request, job, url) {
  const node = request.statusNode;
  if (!node) return;
  const stage = {prepare: '准备输入', reveal: '构建画面', target_check: '检查同步', ink: '生成笔迹'}[job.stage] || '等待准备';
  if (!request.progressLabel) {
    const label = request.progressLabel = document.createElement('span');
    const cancel = request.stopButton = document.createElement('button');
    cancel.type = 'button'; cancel.className = 'secondary compact-action-btn'; cancel.textContent = '停止预览准备';
    node.replaceChildren(label, cancel);
  }
  const update = (text, disabled) => {
    if (request.progressLabel.textContent !== text) request.progressLabel.textContent = text;
    request.stopButton.disabled = disabled;
  };
  request.stopButton.onclick = async () => {
    if (!ownsAnnotationPreviewRequest(request) || request.cancelRequested) return;
    request.cancelRequested = true;
    update('正在停止预览准备… ', true);
    try { await API.post(`${url}/cancel`, {}, {silent: true}); }
    catch (error) {
      if (!ownsAnnotationPreviewRequest(request)) return;
      request.cancelRequested = false;
      update('停止预览失败，可重试。 ', false);
    }
  };
  update(request.cancelRequested ? '正在停止预览准备… ' : `${stage} ${job.progress || 0}% `, Boolean(request.cancelRequested));
}

async function waitAnnotationPreviewJob(request, revision, { deadlineMs = 360000 } = {}) {
  const { projectId, slideId } = request;
  const key = `annotation-preview:${projectId}:${slideId}:${revision}:${request.includeDrafts ? 'review' : 'output'}`;
  const saved = await annotationPreviewJob(request, revision, key);
  const url = `${annotationsApiBase(projectId)}/jobs/${encodeURIComponent(saved.jobId)}`;
  const forget = () => {
    if (annotationPreviewSavedJob(key)?.jobId === saved.jobId) sessionStorage.removeItem(key);
  };
  const deadline = Date.now() + deadlineMs;
  while (ownsAnnotationPreviewRequest(request)) {
    let job;
    try {
      job = await API.get(url, {silent: true});
    } catch (error) {
      if (!ownsAnnotationPreviewRequest(request)) return null;
      if ([404, 409].includes(error.status)) forget();
      throw error;
    }
    if (!ownsAnnotationPreviewRequest(request)) return null;
    if (job.status === 'succeeded') {
      forget();
      return job.result;
    }
    if (!['queued', 'running'].includes(job.status)) {
      forget();
      const error = new Error(job.error || (job.status === 'cancelled' ? '预览准备已停止，可重新更新。' : '预览未完成，可重新更新。'));
      error.body = {detail: job.error_detail};
      throw error;
    }
    if (Date.now() > deadline) {
      throw new Error('预览准备超时（超过 6 分钟），请重试或先检查本页音频与图片。');
    }
    renderAnnotationPreviewProgress(request, job, url);
    await new Promise(resolve => setTimeout(resolve, 1000));
  }
  return null;
}

async function loadAnnotationPlayer() {
  if (window.AnnotationPlayer) return;
  if (!ANNOTATION_PREVIEW.loading) {
    ANNOTATION_PREVIEW.loading = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = '/annotation_player.bundle.js?v=20261006.24';
      script.onload = resolve;
      script.onerror = () => { ANNOTATION_PREVIEW.loading = null; reject(new Error('预览播放器加载失败')); };
      document.head.appendChild(script);
    });
  }
  await ANNOTATION_PREVIEW.loading;
}

function annotationPrepareError(error) {
  const reasons = {
    unconfirmed: '草稿不会进入 MP4，请核对后应用本页批注。',
    no_confirmed_annotations: '本页没有可导出的已确认批注。',
    timeline_inputs_stale: '批注所用的素材已更新，请重新核对并应用本页。',
    timeline_missing: '未找到已应用的批注，请重新核对并应用本页。',
    stale_target: '画面已变化，请刷新后重新框选或重画。',
    anchor_quote_mismatch: '讲稿已修改，原触发词或出现位置已变。请重新选择讲稿中的词，或改为手动指定起笔时间。',
    anchor_unresolved: '所选词缺少可靠的自动时间，请在右侧试听并设置起笔点，或重新运行音频定位。',
    manual_calibration_stale: '音频已变化，旧人工起笔点需要重新试听。请记录当前播放位置后再次保存。',
    target_not_ready: '讲到所选内容时，画面目标尚未出现。请提前该内容的出现时间。',
    target_visibility_unresolved: '无法确定目标何时出现，请检查区域与 Mask 内容组的对应关系。',
    manual_audio_unavailable: '本页音频不可用，请先生成旁白。',
    manual_audio_range_out_of_bounds: '批注超出本页音频，请调整选区。',
    manual_audio_range_too_short: '区间太短，无法画完全部笔迹，请延长区间。',
    manual_audio_range_no_page_hold: '请提前画完，给完整笔迹留出至少 0.2 秒。',
    audio_range_duration_mismatch: '请重新选择起笔和画完时间。',
    insufficient_draw_window: '页尾没有足够时间完整绘制，请缩短笔迹或提前起笔。',
    audio_timeline_missing: '本页没有音频时间轴，请先生成音频。',
    text_layout_missing: '文字布局缺失，请重新识别文字。',
    ink_build_failed: '墨迹生成失败，请重试。',
    ink_asset_corrupt: '墨迹文件损坏，请重新准备预览后确认。',
  };
  // 服务端拒绝复用过期预览结果(stale_preview)时,错误体只有机器码;
  // 必须翻译成人话,否则用户只会看到一段原始 JSON。
  if (error?.body?.detail?.code === 'stale_preview') {
    return '预览结果已过期（页面内容在生成后有变化），自动重新生成仍未成功，请再次点击同步预览。';
  }
  if (error?.body?.detail?.code === 'revision_conflict') {
    return '页面已被更新，请重新点击同步预览。';
  }
  const items = error?.body?.detail?.items || [];
  if (items.length) return items.map(item => {
    const times = item.reason === 'target_not_ready' && Number.isFinite(item.delay_sec)
      ? ` 讲稿 ${item.phrase_start_sec.toFixed(2)} 秒，目标 ${item.target_ready_sec.toFixed(2)} 秒，晚 ${item.delay_sec.toFixed(2)} 秒。` : '';
    const range = Number.isFinite(item.minimum_draw_sec)
      ? ` 最少需 ${Math.ceil(item.minimum_draw_sec * 100) / 100} 秒。`
      : Number.isFinite(item.max_audio_end_sec) ? ` 请在 ${Math.floor(item.max_audio_end_sec * 100) / 100} 秒前画完。` : '';
    const index = typeof ANNOTATIONS_WS !== 'undefined' ? ANNOTATIONS_WS.page.items.findIndex(i => i.annotation_id === item.annotation_id) : -1;
    return `${index >= 0 ? '批注 ' + (index + 1) : '本页'}：${reasons[item.reason] || item.reason}${times}${range}`;
  }).join('\n');
  return error.message || '预览准备失败';
}

async function prepareAnnotationPreview(request) {
  await flushAnnotationsSave();
  if (!ownsAnnotationPreviewRequest(request)) return null;
  if (annotationTriggerNeedsSelection()) throw new Error('请先关联讲稿或明确设置起笔时间。');
  if (ANNOTATIONS_WS.pendingOps.length || ANNOTATIONS_WS.failedOps.length || ANNOTATIONS_WS.conflict) {
    throw new Error('请先处理未保存的编辑。');
  }
  const { projectId, slideId, pageGeneration } = request;
  const revision = ANNOTATIONS_WS.page.revision;
  const editGeneration = ANNOTATIONS_WS.editGeneration || 0;
  // 服务端在任务成功后会复核输入新鲜度,输入变化即拒绝复用结果(409
  // stale_preview)。此时自动丢弃缓存并用新任务重试一次,自愈"服务端
  // 已成功、界面却拿不到结果"的死端。
  let result;
  for (let attempt = 0; ; attempt += 1) {
    try {
      result = await waitAnnotationPreviewJob(request, revision);
      break;
    } catch (error) {
      const stale = error.status === 409 && error.body?.detail?.code === 'stale_preview';
      if (!stale || attempt >= 1 || !ownsAnnotationPreviewRequest(request)) throw error;
      request.cancelRequested = false;
    }
  }
  if (!result || !ownsAnnotationPreviewRequest(request)) return null;
  window.flushAnnotationEditorEdits?.();
  const visible = new Set((result.timeline?.events || []).map(event => event.annotation_id));
  const reviewCount = (ANNOTATIONS_WS.page.items || []).filter(item =>
    item.status?.content === 'draft' && visible.has(item.annotation_id)).length;
  const prepared = {projectId, slideId, pageGeneration, revision, editGeneration, result, reviewCount};
  if (!annotationPreviewSnapshotCurrent(prepared)) throw new Error('页面已经更新，请重新预览。');
  return prepared;
}

function annotationPreviewItemLabel(item, index) {
  const quote = String(item.anchor?.quote || '').trim().replace(/\s+/gu, ' ');
  if (quote) {
    const words = [...quote];
    return `第 ${index + 1} 条 · ${words.slice(0, 28).join('')}${words.length > 28 ? '…' : ''}`;
  }
  const kind = item.target?.path_strokes?.length || item.target?.path_points?.length
    ? '手绘'
    : item.target?.kind === 'region' ? '框选' : '批注';
  const timing = item.timing || {};
  const start = timing.manual_start_sec;
  if (timing.trigger_mode !== 'manual' || !Number.isFinite(start)) return `第 ${index + 1} 条${kind}`;
  const source = timing.time_reference === 'audio' ? '旁白' : '页面';
  const end = timing.manual_end_sec;
  const range = Number.isFinite(end) && end > start ? `–${end.toFixed(2)}` : '';
  return `第 ${index + 1} 条${kind} · ${source} ${start.toFixed(2)}${range} 秒`;
}

function finishAnnotationPreviewRequest(request) {
  if (ANNOTATION_PREVIEW.request !== request) return;
  ANNOTATION_PREVIEW.request = null;
  if (request.statusNode) {
    request.statusNode.style.display = 'none';
    request.statusNode.textContent = '';
  }
  const button = request.dialog?.querySelector('#annotation-video-refresh');
  if (button) {
    button.disabled = false;
    button.textContent = ANNOTATION_PREVIEW_REFRESH;
    if (request.focusOnRefresh && !request.dialog.contains(document.activeElement)) button.focus();
    request.dialog.querySelector('.annotation-video-layout').inert = false;
    request.dialog.querySelector('.annotation-video-transport').inert = false;
    request.dialog.querySelector('#annotation-video-download').disabled =
      !ANNOTATION_PREVIEW.prepared || !!ANNOTATION_PREVIEW.prepared.reviewCount
      || !annotationPreviewSnapshotCurrent(ANNOTATION_PREVIEW.prepared);
  }
}

async function showAnnotationSyncPreview(refreshDialog = null, includeDrafts = false) {
  if (ANNOTATION_PREVIEW.request || !ANNOTATIONS_WS.projectId || !ANNOTATIONS_WS.page.slide_id) return;
  const request = {
    projectId: ANNOTATIONS_WS.projectId, slideId: ANNOTATIONS_WS.page.slide_id,
    pageGeneration: ANNOTATIONS_WS.pageGeneration, dialog: refreshDialog, includeDrafts,
    statusNode: refreshDialog?.querySelector('#annotation-video-job-status')
      ?? document.getElementById('annotation-preview-status'),
  };
  ANNOTATION_PREVIEW.request = request;
  window.AnnotationTimeline?.pause();
  if (request.statusNode) {
    request.statusNode.style.display = 'inline-block';
    request.statusNode.textContent = refreshDialog ? '正在保存并更新预览…' : '正在准备预览…';
  }
  if (refreshDialog) {
    window.AnnotationPlayer?.pause();
    request.focusOnRefresh = refreshDialog.querySelector('#annotation-video-refresh') === document.activeElement;
    refreshDialog.querySelector('#annotation-video-change').textContent = '';
    const button = refreshDialog.querySelector('#annotation-video-refresh');
    button.disabled = true;
    button.textContent = '更新中…';
    refreshDialog.querySelector('#annotation-video-download').disabled = true;
    refreshDialog.querySelector('.annotation-video-layout').inert = true;
    refreshDialog.querySelector('.annotation-video-transport').inert = true;
  }
  try {
    const prepared = await prepareAnnotationPreview(request);
    if (!prepared || !ownsAnnotationPreviewRequest(request)) return;
    await loadAnnotationPlayer();
    if (!ownsAnnotationPreviewRequest(request)) return;
    const {projectId, slideId, result} = prepared;
    const subtitleSettings = await API.get(`/api/projects/${projectId}/subtitle-settings`, {silent: true});
    if (!ownsAnnotationPreviewRequest(request)) return;
    window.flushAnnotationEditorEdits?.();
    if (!annotationPreviewSnapshotCurrent(prepared)) throw new Error('页面已经更新，请重新预览。');
    const base = `${annotationsApiBase(projectId)}/slides/${encodeURIComponent(slideId)}`;
    const absolute = value => new URL(value, window.location.origin).href;
    const scene = JSON.parse(JSON.stringify(result.scene));
    const assetUrl = asset => absolute(`${base}/scene-asset?asset=${encodeURIComponent(asset)}`);
    scene.layers.forEach(layer => {layer.asset = assetUrl(layer.asset);});
    if (scene.canvas.background_asset) scene.canvas.background_asset = assetUrl(scene.canvas.background_asset);
    const timeline = JSON.parse(JSON.stringify(result.timeline));
    timeline.events.forEach(event => event.strokes.forEach((stroke, index) => {
      const ink = stroke.ink;
      ink.frames = Array.from({length: ink.frame_count}, (_, frame) => absolute(
        `${base}/ink/${timeline.build_id}/${event.annotation_id}/${index}/${frame}`));
    }));
    let dialog = document.getElementById('annotation-sync-preview');
    if (!dialog) {
      dialog = document.createElement('dialog');
      dialog.id = 'annotation-sync-preview';
      dialog.className = 'annotation-sync-preview';
      dialog.setAttribute('aria-labelledby', 'annotation-video-title');
      dialog.innerHTML = `<header class="annotation-video-header" data-dialog-header>
          <h2 id="annotation-video-title">标注预览</h2>
          <div class="annotation-preview-header-actions"><button type="button" id="annotation-video-review" class="secondary" hidden>核对草稿</button><button type="button" id="annotation-video-download" class="secondary">下载预览 MP4</button></div>
          <button id="annotation-video-close" type="button" class="icon-button" aria-label="关闭预览">×</button>
        </header>
        <div class="annotation-video-layout" data-dialog-body="split">
          <section class="annotation-video-stage" aria-label="同步视频">
            <div class="annotation-video-stage-heading"><span>视频预览</span></div>
            <div class="annotation-video-screen"><div id="annotation-player-root"></div></div>
          </section>
          <aside class="annotation-video-inspector" aria-label="标注修正">
            <p id="annotation-video-empty" class="annotation-video-hint" role="status" hidden></p>
            <section class="annotation-video-section"><h3>当前标注</h3>
              <label for="annotation-video-item">要校准的批注</label><select id="annotation-video-item"></select>
              <button type="button" id="annotation-video-jump" class="secondary">跳到起笔前</button>
            </section>
            <section class="annotation-video-section"><h3>校准起笔时间</h3>
              <button type="button" id="annotation-video-record" class="secondary">以当前视频位置起笔</button>
            </section>
            <section class="annotation-video-section"><h3>修正画面位置</h3>
              <div class="annotation-video-geometry-actions"><button type="button" id="annotation-video-region" class="secondary">修改范围</button>
                <button type="button" id="annotation-video-path" class="secondary">重画笔迹</button></div>
            </section>
          </aside>
        </div>
        <footer class="annotation-video-footer" data-dialog-footer>
          <div class="annotation-video-transport" role="group" aria-label="逐帧预览">
            <div class="annotation-video-frame-actions">
              <button type="button" id="annotation-video-prev" class="secondary">前一帧</button>
              <button type="button" id="annotation-video-next" class="secondary">后一帧</button>
            </div>
            <output id="annotation-video-clock" aria-live="off"></output>
          </div>
          <div class="annotation-video-footer-actions">
            <div class="annotation-video-feedback"><p id="annotation-video-change" role="status"></p>
              <p id="annotation-video-job-status" role="status" style="display:none"></p></div>
            <button type="button" id="annotation-video-refresh" class="primary">${ANNOTATION_PREVIEW_REFRESH}</button>
          </div>
        </footer>`;
      dialog.querySelector('#annotation-video-close').onclick = stopAnnotationSyncPreview;
      dialog.addEventListener('cancel', event => {
        event.preventDefault();
        stopAnnotationSyncPreview();
      });
      document.body.appendChild(dialog);
    }
    const skipped = result.skipped_ai_drafts || 0;
    const review = dialog.querySelector('#annotation-video-review');
    const canToggle = skipped || (includeDrafts && ANNOTATIONS_WS.summary?.readiness?.skipped_by_slide?.[slideId]);
    review.hidden = !canToggle;
    review.textContent = skipped ? '核对草稿' : '只看已确认';
    review.onclick = () => showAnnotationSyncPreview(dialog, !!skipped);
    dialog.querySelector('.annotation-video-stage-heading span').textContent = skipped
      ? `仅显示已确认批注 · 已跳过 ${skipped} 条 AI 草稿`
      : prepared.reviewCount ? `核对草稿 · ${prepared.reviewCount} 条未确认，应用后才可导出` : '视频预览';
    dialog.querySelector('#annotation-video-download').onclick = async event => {
      if (prepared.reviewCount) return;
      if (!annotationPreviewSnapshotCurrent(prepared)) {
        dialog.querySelector('#annotation-video-change').textContent = '页面已经更新，请先保存并更新预览。';
        return;
      }
      const button = event.currentTarget;
      const feedback = dialog.querySelector('#annotation-video-change');
      feedback.textContent = '';
      button.disabled = true; button.textContent = '正在导出 MP4…';
      try {
        const exported = await API.post(`${base}/export-preview`, {expected_revision: result.revision, subtitle_style: subtitleSettings.subtitle_style}, {timeoutMs: 660000, silent: true});
        if (ANNOTATION_PREVIEW.prepared !== prepared || !dialog.open || ANNOTATION_PREVIEW.request) return;
        if (!annotationPreviewSnapshotCurrent(prepared)) {
          feedback.textContent = '页面已经更新，请先保存并更新预览。';
          return;
        }
        const link = document.createElement('a'); link.href = exported.url; link.download = `${slideId}_annotation_preview.mp4`; link.click();
        feedback.textContent = '预览 MP4 已生成。';
      } catch (error) {
        if (ANNOTATION_PREVIEW.prepared === prepared && dialog.open && !ANNOTATION_PREVIEW.request) {
          feedback.textContent = `预览导出失败：${annotationPrepareError(error)}`;
        }
      }
      finally {
        if (ANNOTATION_PREVIEW.prepared === prepared && !ANNOTATION_PREVIEW.request) {
          button.disabled = !annotationPreviewSnapshotCurrent(prepared);
          button.textContent = '下载预览 MP4';
        }
      }
    };
    const [width, height] = timeline.canvas;
    if (width > 0 && height > 0) dialog.style.setProperty('--annotation-preview-ratio', String(width / height));
    const playerScreen = dialog.querySelector('.annotation-video-screen')
      ?? window.documentPictureInPicture?.window?.document.querySelector('.annotation-video-screen');
    window.AnnotationPlayer.mount(playerScreen.querySelector('#annotation-player-root'), {
      subtitle_style: subtitleSettings.subtitle_style,
      slides: [{slide_id: slideId, start_sec: 0, duration_sec: timeline.slide_duration_sec,
        scene, audio_timeline: result.audio_timeline, animation_timeline: result.animation_timeline,
        audio_file: absolute(result.audio_url), annotation_timeline: timeline}],
    }, timeline.fps, timeline.slide_duration_sec, width, height);
    // Document PiP reparents the host. When mounted there, retain the tools
    // and the dropdown lifecycle already owned by the floating document.
    if (playerScreen.ownerDocument === document) {
      window.releasePptSelectMenus?.(playerScreen);
      playerScreen.querySelector('.shared-video-tools')?.remove();
      window.attachVideoTools?.(playerScreen, {
        rate: n => window.AnnotationPlayer.rate(n),
        media: () => Array.from(playerScreen.querySelectorAll('audio,video')),
      });
    }
    window.AnnotationTimeline?.pause();
    const select = dialog.querySelector('#annotation-video-item');
    const activeId = refreshDialog ? select.value : ANNOTATIONS_WS.selectedAnnotationId;
    const visible = new Set(timeline.events.map(event => event.annotation_id));
    select.replaceChildren(...ANNOTATIONS_WS.page.items.flatMap((item, index) => {
      if (!visible.has(item.annotation_id)) return [];
      const option = document.createElement('option'); option.value = item.annotation_id;
      option.textContent = annotationPreviewItemLabel(item, index); return [option];
    }));
    select.value = [...select.options].some(option => option.value === activeId) ? activeId : (select.options[0]?.value || '');
    const empty = dialog.querySelector('#annotation-video-empty');
    empty.hidden = Boolean(select.options.length);
    empty.textContent = skipped ? '此页没有已确认的批注。点击“核对草稿”可查看和校准草稿。'
      : '本次预览没有可校准的批注，请回到画面添加。';
    select.disabled = !select.options.length;
    dialog.querySelectorAll('.annotation-video-inspector .annotation-video-section').forEach(section => {
      section.hidden = !select.options.length;
      section.querySelectorAll('button').forEach(button => { button.disabled = !select.options.length; });
    });
    window.refreshPptSelectMenus?.();
    const validContext = () => dialog.open && prepared.projectId === ANNOTATIONS_WS.projectId
      && prepared.slideId === ANNOTATIONS_WS.page.slide_id && prepared.pageGeneration === ANNOTATIONS_WS.pageGeneration;
    const selected = () => ANNOTATIONS_WS.page.items.find(item => item.annotation_id === select.value);
    const seek = frame => {window.AnnotationPlayer.pause(); window.AnnotationPlayer.seek(Math.max(0, Math.min(Math.ceil(timeline.slide_duration_sec * timeline.fps) - 1, frame)));};
    dialog.querySelector('#annotation-video-prev').onclick = () => seek(window.AnnotationPlayer.frame() - 1);
    dialog.querySelector('#annotation-video-next').onclick = () => seek(window.AnnotationPlayer.frame() + 1);
    dialog.querySelector('#annotation-video-jump').onclick = () => {
      const item = selected(); const event = timeline.events.find(event => event.annotation_id === select.value);
      const start = item?.timing?.trigger_mode === 'manual' ? Number(item.timing.manual_start_sec) + (item.timing.time_reference === 'audio' ? Number(result.audio_timeline.audio_start_sec || 0) : 0) : event?.start_sec;
      if (Number.isFinite(start)) seek(Math.round(Math.max(0, start - .8) * timeline.fps));
    };
    dialog.querySelector('#annotation-video-record').onclick = () => {
      if (!validContext()) {showToast('页面已切换，请重新打开预览。'); return;}
      window.AnnotationPlayer.pause();
      const audioTime = annotationVideoAudioTime(window.AnnotationPlayer.frame(), timeline.fps, result.audio_timeline, timeline.slide_duration_sec);
      if (audioTime === null) {
        dialog.querySelector('#annotation-video-change').textContent = '请定位到语音开始之后、结束之前。';
        return;
      }
      if (window.setAnnotationVideoStart?.(select.value, audioTime)) {
        dialog.querySelector('#annotation-video-change').textContent = ANNOTATION_PREVIEW_OLD;
        dialog.querySelector('#annotation-video-download').disabled = true;
        const option = select.selectedOptions[0];
        if (option) option.textContent = annotationPreviewItemLabel(selected(), ANNOTATIONS_WS.page.items.indexOf(selected()));
        window.refreshPptSelectMenus?.();
      }
    };
    for (const [id, mode] of [['region', 'region'], ['path', 'freehand']]) dialog.querySelector(`#annotation-video-${id}`).onclick = () => {
      if (!validContext() || !selected()) return;
      ANNOTATIONS_WS.selectedAnnotationId = select.value;
      stopAnnotationSyncPreview(); renderAnnotationItemEditor(); beginAnnotationRepair(mode);
    };
    dialog.querySelector('#annotation-video-refresh').onclick = () => {
      if (!validContext()) return;
      return showAnnotationSyncPreview(dialog, includeDrafts);
    };
    clearInterval(ANNOTATION_PREVIEW.clockTimer);
    ANNOTATION_PREVIEW.clockTimer = setInterval(() => {
      const frame = window.AnnotationPlayer.frame();
      const pageTime = frame / timeline.fps;
      const t = annotationVideoAudioTime(frame, timeline.fps, result.audio_timeline, timeline.slide_duration_sec);
      const audioLabel = t === null ? (pageTime < Number(result.audio_timeline.audio_start_sec || 0) ? '语音未开始' : '语音已结束') : `语音 ${t.toFixed(3)} 秒`;
      dialog.querySelector('#annotation-video-clock').textContent = `视频 ${pageTime.toFixed(3)} 秒 · ${audioLabel}`;
    }, 100);
    ANNOTATION_PREVIEW.prepared = prepared;
    const download = dialog.querySelector('#annotation-video-download');
    download.disabled = !!prepared.reviewCount;
    download.title = prepared.reviewCount ? '请在编辑器中核对并应用草稿，或切换到仅已确认预览。' : '';
    download.textContent = '下载预览 MP4';
    dialog.querySelector('#annotation-video-change').textContent = refreshDialog ? '预览已更新。' : '';
    if (!dialog.open) dialog.showModal();
  } catch (error) {
    if (!ownsAnnotationPreviewRequest(request)) return;
    const message = annotationPrepareError(error);
    if (refreshDialog?.open) refreshDialog.querySelector('#annotation-video-change').textContent = `更新预览失败：${message}`;
    else showToast(message);
  } finally {
    finishAnnotationPreviewRequest(request);
  }
}

function stopAnnotationSyncPreview() {
  if (ANNOTATION_PREVIEW.request) finishAnnotationPreviewRequest(ANNOTATION_PREVIEW.request);
  clearInterval(ANNOTATION_PREVIEW.clockTimer);
  window.AnnotationPlayer?.stop();
  const dialog = document.getElementById('annotation-sync-preview');
  if (dialog?.open) dialog.close();
  const pip = window.documentPictureInPicture?.window;
  if (pip?.document.querySelector('#annotation-player-root')) pip.close();
}

window.showAnnotationSyncPreview = showAnnotationSyncPreview;
window.stopAnnotationSyncPreview = stopAnnotationSyncPreview;
