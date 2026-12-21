(function () {
  'use strict';

  const MODAL_ID = 'modal-ai-mask-settings';
  const USER_SETTING_KEYS = new Set([
    'grounding_mode',
    'segmentation_device_mode',
    'comfyui_base_url',
    'sam3_checkpoint',
    'sam2_tier',
    'background_mode',
    'white_threshold',
    'color_tolerance',
    'min_element_area',
    'component_padding_px'
  ]);

  const PARAMS = [
    {
      key: 'grounding_mode', label: '语义定位模式', type: 'select', default: 'auto',
      options: [
        ['auto', '自动（推荐）'],
        ['grounding', '强制 VLM 定位'],
        ['legacy', '旧版切图批处理']
      ],
      usual: '推荐使用“自动”',
      help: '新模式每页仅发 1 张完整原图做 Top-down 语义定位，速度更快、超时清零；若无可用结果会自动回退旧模式。'
    },
    {
      key: 'segmentation_device_mode', label: '分割算力引擎', type: 'select', default: 'auto',
      options: [
        ['auto', '自动探测'],
        ['cpu', 'CPU 像素吸附'],
        ['cuda', 'GPU 优先（回退 CPU）']
      ],
      usual: '默认“自动探测”',
      help: '优先使用局域网或本机 ComfyUI 原生 SAM 3.1，其次兼容 SAM 2，未连接时无缝走纯 CPU 像素吸附。'
    },
    {
      key: 'comfyui_base_url', label: 'ComfyUI 服务地址', type: 'text', default: '',
      placeholder: '留空探测本机',
      usual: '可逗号分隔多个候选地址',
      help: '填写部署了 SAM 3.1 / SAM 2 的 GPU 机器 ComfyUI 地址；保存后立即重新探测，无需重启服务。'
    },
    {
      key: 'sam3_checkpoint', label: 'SAM 3.1 权重文件', type: 'text', default: 'sam3.1_multiplex_fp16.safetensors',
      placeholder: 'sam3.1_multiplex_fp16.safetensors',
      usual: '放置于 ComfyUI/models/checkpoints/',
      help: 'ComfyUI 官方内核原生 SAM 3.1 节点使用的 checkpoint 文件名。'
    },
    {
      key: 'sam2_tier', label: 'SAM 2 兼容档位', type: 'select', default: 'large',
      options: [
        ['large', 'large · 8GB+'],
        ['base_plus', 'base_plus · 6–8GB'],
        ['small', 'small · 4–6GB'],
        ['tiny', 'tiny']
      ],
      usual: '仅回退 SAM 2 时生效',
      help: '当 ComfyUI 未安装 SAM 3.1 而仅安装 SAM 2 节点时，按此档位加载权重。'
    },
    {
      key: 'background_mode', label: '背景色模式', type: 'select', default: 'auto',
      options: [
        ['auto', '自动识别'],
        ['white', '纯白底']
      ],
      usual: '白底图两种模式结果一致',
      help: '自动模式从图片四边估计背景色再拆分元素。底色不是纯白时必须用自动；边缘被内容铺满的图建议裁边或用纯白底。'
    },
    {
      key: 'white_threshold', label: '白底识别阈值', type: 'number', default: 245, min: 220, max: 255, step: 1,
      usual: '235 - 252',
      help: '判断哪些像素算白色背景。背景灰、白边残留多就调低；浅色元素被误删就调高。'
    },
    {
      key: 'color_tolerance', label: '白色色差容忍', type: 'number', default: 12, min: 0, max: 40, step: 1,
      usual: '5 - 24',
      help: '允许白色像素有轻微偏黄、偏蓝。白底有色偏就调高；浅色彩色元素被当背景删掉就调低。'
    },
    {
      key: 'min_element_area', label: '最小元素面积', type: 'number', default: 120, min: 10, max: 10000, step: 10,
      usual: '20 - 800',
      help: '小于这个面积的连通块会当噪点过滤。噪点太多调高；小图标、标点、小字被漏掉调低。'
    },
    {
      key: 'component_padding_px', label: 'AI 看图框外扩', type: 'number', default: 12, min: 0, max: 80, step: 1,
      usual: '4 - 32 px',
      help: '只扩大提供给多模态模型的候选框上下文，不修改最终精确 Mask 像素。模型看不清元素周边关系时调高；候选框过度遮挡时调低。'
    }
  ];

  function apiGet(url) {
    return window.API.get(url);
  }

  function apiPut(url, body) {
    return window.API.put(url, body);
  }

  function apiPost(url, body) {
    return window.API.post(url, body, { timeoutMs: 900000 });
  }

  function toast(msg, duration) {
    if (window.showToast) window.showToast(msg, duration || 3000);
    else console.log(msg);
  }

  function projectId() {
    return window.PPTStudio?.runtime?.state?.currentProject?.id || '';
  }

  const escapeAttr = value => window.escHtml(String(value ?? ''));


  function fitFullscreenCanvas() {
    const container = document.getElementById('canvas-container');
    if (!container) return;
    if (!document.body.classList.contains('step5-fullscreen-mode')) {
      container.style.width = '';
      container.style.height = '';
      return;
    }
    const left = container.closest('.workspace-left') || container.parentElement;
    const rect = left?.getBoundingClientRect?.();
    const maxW = Math.max(240, (rect?.width || window.innerWidth) - 12);
    const maxH = Math.max(135, (rect?.height || window.innerHeight) - 12);
    const geometry = typeof getProjectCanvasGeometry === 'function'
      ? getProjectCanvasGeometry()
      : { width: 1920, height: 1080 };
    const ratio = geometry.width / geometry.height;
    let width = maxW;
    let height = width / ratio;
    if (height > maxH) {
      height = maxH;
      width = height * ratio;
    }
    container.style.width = `${Math.floor(width)}px`;
    container.style.height = `${Math.floor(height)}px`;
  }

  function installFullscreenFitWatch() {
    if (window.__aiMaskFullscreenFitWatch) return;
    window.__aiMaskFullscreenFitWatch = true;
    window.addEventListener('resize', fitFullscreenCanvas);
    const observer = new MutationObserver(fitFullscreenCanvas);
    observer.observe(document.body, { attributes: true, attributeFilter: ['class'] });
  }

  function button(id, text, cls) {
    const b = document.createElement('button');
    b.id = id;
    b.type = 'button';
    b.className = cls || 'secondary';
    b.textContent = text;
    return b;
  }

  function injectButtons() {
    const toolbar = document.querySelector('#step-panel-5 .step5-toolbar');
    if (!toolbar) return;
    ensureReviewPanel();
    ensurePreviewControls();
    if (document.getElementById('step5-btn-ai-mask')) return;
    const settings = button('step5-btn-ai-mask-settings', 'AI 标注参数', 'secondary');
    const rerunCurrent = button('step5-btn-ai-mask-current', '重跑当前页', 'secondary');
    rerunCurrent.title = '只重新执行当前页的 AI 标注，保留其他页与已锁定语块';
    const run = button('step5-btn-ai-mask', '运行 AI 标注', 'secondary');
    // 标题栏排序规则（UI 审查第六轮）：运行 AI 标注/重跑当前页/AI 标注参数紧邻全屏标注左侧。
    const anchor = document.getElementById('step5-btn-animation-settings');
    toolbar.insertBefore(settings, anchor || null);
    toolbar.insertBefore(rerunCurrent, settings);
    toolbar.insertBefore(run, rerunCurrent);
    settings.addEventListener('click', openSettings);
    rerunCurrent.addEventListener('click', () => runAnnotation({ currentSlideOnly: true }));
    run.addEventListener('click', runAnnotation);
  }

  // Kept as the persisted rendering preference used by the opt-in policy.
  // It deliberately does not add a visible switch or hide the Mask workspace.
  function ensurePreviewControls() {
    let controls = document.getElementById('ai-mask-preview-modes');
    if (controls) return controls;
    const toolbar = document.querySelector('#step-panel-5 .step5-toolbar');
    if (!toolbar) return null;
    controls = document.createElement('div');
    controls.id = 'ai-mask-preview-modes';
    controls.className = 'ai-mask-preview-modes';
    controls.setAttribute('aria-label', 'Mask 预览模式');
    controls.innerHTML = `
      <button type="button" data-preview-mode="source">原图</button>
      <button type="button" data-preview-mode="mask" class="active">标注范围</button>
      <button type="button" data-preview-mode="final" title="使用生产抠图算法构建当前页">最终抠图</button>`;
    const anchor = document.getElementById('step5-btn-fullscreen');
    toolbar.insertBefore(controls, anchor || null);
    controls.querySelector('[data-preview-mode="source"]')?.addEventListener('click', () => setPreviewMode('source'));
    controls.querySelector('[data-preview-mode="mask"]')?.addEventListener('click', () => setPreviewMode('mask'));
    controls.querySelector('[data-preview-mode="final"]')?.addEventListener('click', buildExactPreview);
    return controls;
  }

  function updatePreviewControls(mode = 'mask', loading = false) {
    const controls = ensurePreviewControls();
    if (!controls) return;
    controls.querySelectorAll('[data-preview-mode]').forEach(button => {
      button.classList.toggle('active', button.dataset.previewMode === mode);
    });
    const finalButton = controls.querySelector('[data-preview-mode="final"]');
    if (finalButton) {
      finalButton.disabled = loading;
      finalButton.classList.toggle('loading', loading);
      finalButton.textContent = loading ? '构建中…' : '最终抠图';
    }
  }

  function setPreviewMode(mode) {
    if (typeof window.setStep5MaskPreviewMode === 'function') {
      window.setStep5MaskPreviewMode(mode);
    }
    updatePreviewControls(mode, false);
  }

  function installPreviewEvents() {
    if (window.__aiMaskPreviewEventsInstalled) return;
    window.__aiMaskPreviewEventsInstalled = true;
    window.addEventListener('step5-mask-preview-invalidated', () => updatePreviewControls('mask', false));
    window.addEventListener('step5-mask-preview-mode', event => updatePreviewControls(event.detail?.mode || 'mask', false));
  }

  async function buildExactPreview() {
    const id = projectId();
    const slideId = typeof window.getCurrentStep5SlideId === 'function' ? window.getCurrentStep5SlideId() : '';
    if (!id || !slideId) {
      toast('请先打开需要预览的 Mask 页面。', 5000);
      return;
    }
    setPreviewMode('mask');
    updatePreviewControls('mask', true);
    setInlineStatus(`正在构建 ${slideId} 的最终抠图预览...`, true, true);
    try {
      await flushStep5DraftBeforeAiMask();
      const result = await apiPost(
        `/api/projects/${encodeURIComponent(id)}/steps/5/slides/${encodeURIComponent(slideId)}/preview`,
        {},
      );
      const currentSlideId = typeof window.getCurrentStep5SlideId === 'function' ? window.getCurrentStep5SlideId() : '';
      if (currentSlideId !== slideId) {
        setPreviewMode('mask');
        return;
      }
      const loaded = typeof window.setStep5MaskPreviewMode === 'function'
        ? await window.setStep5MaskPreviewMode('final', result.preview_url, slideId)
        : false;
      if (!loaded) throw new Error('预览图片未能加载');
      updatePreviewControls('final', false);
      const removed = Number(result.cutout_stats?.removed_outer_white_pixel_count || 0).toLocaleString();
      toast(`最终抠图预览已生成，移除 ${removed} 个边界连通白底像素。`, 5000);
      setInlineStatus('', false, false);
    } catch (error) {
      setPreviewMode('mask');
      setInlineStatus('最终抠图预览失败', true, false);
      toast(`❌ 最终抠图预览失败：${error.message}`, 7000);
    } finally {
      const mode = document.querySelector('#ai-mask-preview-modes .active')?.dataset.previewMode || 'mask';
      updatePreviewControls(mode, false);
    }
  }

  let reviewIssues = [];
  let reviewIndex = 0;
  let reviewQualityStatus = '';

  function ensureReviewPanel() {
    let panel = document.getElementById('ai-mask-review-panel');
    if (panel) return panel;
    const header = document.querySelector('#step-panel-5 .step5-mask-header');
    const toolbar = document.querySelector('#step-panel-5 .step5-toolbar');
    if (!header && !toolbar) return null;
    panel = document.createElement('div');
    panel.id = 'ai-mask-review-panel';
    panel.className = 'ai-mask-review-panel';
    panel.innerHTML = `
      <div class="ai-mask-review-summary" aria-live="polite"></div>
      <div class="ai-mask-review-actions">
        <button id="ai-mask-review-prev" class="secondary" type="button">上一个问题</button>
        <span id="ai-mask-review-position" class="ai-mask-review-position"></span>
        <button id="ai-mask-review-next" class="secondary" type="button">下一个问题</button>
      </div>`;
    (header || toolbar.parentElement).insertAdjacentElement('afterend', panel);
    panel.querySelector('#ai-mask-review-prev')?.addEventListener('click', () => focusReviewIssue(reviewIndex - 1));
    panel.querySelector('#ai-mask-review-next')?.addEventListener('click', () => focusReviewIssue(reviewIndex + 1));
    return panel;
  }

  function fallbackPages(report) {
    const ids = new Set([...(report?.fallback_slide_ids || []), ...(report?.quota_wait_timeout_slide_ids || [])]);
    for (const slide of report?.slides || []) {
      if (slide.vision_status === 'skipped_background_leakage') continue;
      if (['deterministic_fallback', 'quota_wait_timeout_fallback'].includes(slide.vision_status)
        || slide.semantic_quality?.model_participated === false
        || String(slide.matching_method || '').startsWith('deterministic_prior')) {
        ids.add(slide.slide_id);
      }
    }
    return [...ids].filter(Boolean);
  }

  // Keep the review banner and page navigation after closing/reopening a
  // project. A segmentation engine (CPU/SAM) says nothing about whether a
  // vision model actually answered the semantic matching request.
  function setReviewIssues(report, redraw = true) {
    reviewIssues = Array.isArray(report?.review_issues)
      ? report.review_issues.filter(issue => issue && typeof issue === 'object')
      : [];
    const fallback = fallbackPages(report);
    for (const slide_id of fallback) {
      reviewIssues.push({
        slide_id, severity: 'warning', type: 'local_match',
        message: '此页由本地规则初标。请核对讲稿与画面的对应关系，或重新运行 AI 标注。',
      });
    }
    reviewIndex = 0;
    reviewQualityStatus = String(report?.quality_status || (reviewIssues.length ? 'needs_review' : 'passed'));
    window.__aiMaskReviewIssues = reviewIssues;
    renderReviewPanel();
    const stepPanel = document.getElementById('step-panel-5');
    if (redraw && stepPanel && typeof window.renderStep5Workspace === 'function' && window.getComputedStyle(stepPanel).display !== 'none') {
      window.renderStep5Workspace();
    }
  }

  // A previous run belongs to its original images. Do not leave its green
  // completion message on a new, empty Mask manifest after a redraw.
  window.restoreAiMaskReview = (report, reset = false) => {
    setReviewIssues(report, false);
    const local = document.getElementById('step5-task-status');
    const activity = ensureInlineStatus();
    if (reset || (!report && local?.dataset.taskState === 'done')) {
      if (local) {
        local.hidden = true;
        local.textContent = '';
      }
      if (activity?.querySelector('[data-ai-mask-message]')) {
        activity.textContent = '';
        activity.classList.remove('active', 'running');
      }
    }
    if (reset) {
      for (const id of ['step5-btn-ai-mask', 'step5-btn-ai-mask-current', 'step5-btn-ai-mask-settings']) {
        const button = document.getElementById(id);
        if (button) button.disabled = false;
      }
    }
  };

  window.syncAiMaskReviewIssues = (nextIssues) => {
    reviewIssues = Array.isArray(nextIssues) ? nextIssues : [];
    if (reviewIndex >= reviewIssues.length) reviewIndex = Math.max(0, reviewIssues.length - 1);
    window.__aiMaskReviewIssues = reviewIssues;
    renderReviewPanel();
  };

  function renderReviewPanel() {
    const panel = ensureReviewPanel();
    if (!panel) return;
    const summary = panel.querySelector('.ai-mask-review-summary');
    const position = panel.querySelector('#ai-mask-review-position');
    const hasResult = reviewQualityStatus === 'failed' || reviewIssues.length > 0;
    panel.classList.toggle('visible', hasResult);
    panel.classList.toggle('passed', reviewQualityStatus === 'passed' && !reviewIssues.length);
    panel.classList.toggle('needs-review', reviewIssues.length > 0);
    panel.classList.toggle('failed', reviewQualityStatus === 'failed');
    if (!hasResult) return;
    const current = reviewIssues[reviewIndex];
    const blockingCount = reviewIssues.filter(issue => issue.severity === 'blocking').length;
    if (reviewQualityStatus === 'failed') {
      summary.innerHTML = `<strong>AI 标注未生成有效结果</strong><span>${escapeAttr(current?.message || '请检查设置后重新运行。')}</span>`;
    } else {
      const count = reviewIssues.filter(issue => issue.type === 'local_match').length;
      const warnings = reviewIssues.length - count - blockingCount;
      const title = [
        count ? `${count} 页本地规则初标` : '',
        blockingCount ? `${blockingCount} 处需修正` : '',
        warnings ? `${warnings} 项提醒` : '',
      ].filter(Boolean).join(' · ');
      summary.innerHTML = `<strong>${title}</strong><span>${escapeAttr(current?.message || '请核对标注后再继续。')}</span>`;
    }
    if (position) position.textContent = reviewIssues.length ? `${reviewIndex + 1} / ${reviewIssues.length}` : '0 / 0';
    panel.querySelector('#ai-mask-review-prev').disabled = reviewIssues.length < 2;
    panel.querySelector('#ai-mask-review-next').disabled = reviewIssues.length < 2;
    panel.querySelector('.ai-mask-review-actions').style.display = reviewIssues.length ? 'flex' : 'none';
  }

  function focusReviewIssue(index) {
    if (!reviewIssues.length) return;
    reviewIndex = (index + reviewIssues.length) % reviewIssues.length;
    renderReviewPanel();
    if (typeof window.focusAiMaskIssue === 'function') {
      window.focusAiMaskIssue(reviewIssues[reviewIndex]);
    }
  }

  function ensureInlineStatus() {
    return document.getElementById('project-activity-status');
  }

  function setInlineStatus(message, active = true, spinning = false) {
    const local = document.getElementById('step5-task-status');
    if (local) {
      local.hidden = !message;
      setUiTaskState(local, spinning ? 'running' : message.includes('失败') ? 'error' : message.includes('停止') ? 'paused' : 'done', message);
    }
    renderPageTaskState(document.getElementById('step-panel-5'), 'mask', !message ? null : spinning ? 'running' : message.includes('失败') ? 'error' : message.includes('停止') ? 'paused' : 'done', message, 'image');
    const status = ensureInlineStatus();
    if (!status) return;
    status.innerHTML = message
      ? `${spinning ? '<span class="button-spinner"></span>' : ''}<span data-ai-mask-message>${escapeAttr(message)}</span>`
      : '';
    status.classList.toggle('active', !!active && !!message);
    status.classList.toggle('running', !!spinning);
  }

  function inputHtml(def, value) {
    if (def.type === 'boolean') {
      return `<label class="ai-mask-switch"><input class="ai-mask-setting-input" data-key="${def.key}" type="checkbox" ${value ? 'checked' : ''}> 开启</label>`;
    }
    if (def.type === 'select') {
      const options = (def.options || []).map(([optionValue, optionLabel]) =>
        `<option value="${escapeAttr(optionValue)}" ${optionValue === value ? 'selected' : ''}>${escapeAttr(optionLabel)}</option>`
      ).join('');
      return `<select class="ai-mask-setting-input" data-key="${def.key}">${options}</select>`;
    }
    if (def.type === 'text') {
      return `<input class="ai-mask-setting-input" data-key="${def.key}" type="text" spellcheck="false" placeholder="${escapeAttr(def.placeholder || '')}" value="${escapeAttr(value ?? '')}">`;
    }
    return `<input class="ai-mask-setting-input" data-key="${def.key}" type="number" min="${def.min}" max="${def.max}" step="${def.step}" value="${escapeAttr(value)}">`;
  }

  function formatBackendBanner(backend) {
    if (!backend || typeof backend !== 'object') {
      return { ready: false, html: '<span class="engine-badge">当前分割引擎：纯 CPU 像素证据吸附</span><span>自动降级模式</span>' };
    }
    const engine = String(backend.engine || 'deterministic').toLowerCase();
    const status = String(backend.status || 'unavailable').toLowerCase();
    if (status === 'available' && engine === 'sam3') {
      const dev = escapeAttr(backend.device_name || 'GPU');
      const ckpt = escapeAttr(backend.checkpoint || 'sam3.1_multiplex_fp16.safetensors');
      return {
        ready: true,
        html: `<span class="engine-badge">● 当前分割引擎：ComfyUI 原生 SAM 3.1</span><span>${dev} · ${ckpt}</span>`
      };
    }
    if (status === 'available' && engine === 'sam2') {
      const dev = escapeAttr(backend.device_name || 'GPU');
      const tier = escapeAttr(backend.tier || 'large');
      return {
        ready: true,
        html: `<span class="engine-badge">● 当前分割引擎：ComfyUI SAM 2（${tier}）</span><span>${dev}</span>`
      };
    }
    const reason = escapeAttr(backend.reason || '未连接 ComfyUI，自动使用纯 CPU 像素吸附');
    return {
      ready: false,
      html: `<span class="engine-badge">○ 当前分割引擎：纯 CPU 像素证据吸附</span><span>${reason}</span>`
    };
  }

  function summarizeAnnotationRun(result) {
    const slides = Array.isArray(result?.slides) ? result.slides : [];
    const engines = new Set(slides.map(s => String(s?.segmentation_engine || 'deterministic').toLowerCase()));
    const engineLabel = engines.has('sam3')
      ? 'SAM 3.1'
      : engines.has('sam2')
        ? 'SAM 2'
        : 'CPU 像素吸附';
    const usedGrounding = slides.some(s => String(s?.matching_method || '').includes('vlm_grounding'));
    const fallback = fallbackPages(result);
    const hasModelMatch = slides.some(s => !fallback.includes(s.slide_id)
      && s.vision_status !== 'skipped_background_leakage'
      && (s.semantic_quality?.model_participated || usedGrounding || String(s.matching_method || '').includes('multimodal')));
    const modeLabel = hasModelMatch ? (usedGrounding ? 'VLM 语义定位' : '多模态匹配') : '本地规则初标';
    const timing = result?.timing_ms || {};
    const totalMs = ['foreground', 'components', 'vision', 'assignment', 'apply']
      .reduce((acc, k) => acc + Number(timing[k] || 0), 0);
    const secText = totalMs > 0 ? `（${(totalMs / 1000).toFixed(1)}s）` : '';
    const fullCount = result?.whole_page_slide_ids?.length || 0;
    const manualCount = result?.protected_background_slide_ids?.length || 0;
    const notes = [
      fallback.length ? `${fallback.length} 页使用本地规则初标，请复核或重试 AI 标注` : '',
      fullCount ? `${fullCount} 页背景不适合逐步揭示，使用整页展示` : '',
      manualCount ? `${manualCount} 页保留人工标注，请预览核对` : '',
    ].filter(Boolean);
    return notes.length
      ? `AI 标注处理完成 · ${notes.join('；')}`
      : `AI 标注完成 · ${modeLabel} + ${engineLabel}${secText}`;
  }

  function paramRow(def, settings) {
    const value = settings[def.key] !== undefined ? settings[def.key] : def.default;
    const rangeLine = `默认：${def.default}\n常用：${def.usual}\n作用：${def.help}`;
    return `
      <div class="ai-mask-param-row">
        <label for="ai-mask-param-${def.key}">${def.label}</label>
        ${inputHtml(def, value).replace('class="ai-mask-setting-input"', `id="ai-mask-param-${def.key}" class="ai-mask-setting-input"`)}
        <button class="ai-mask-help" type="button" aria-label="查看${def.label}说明" aria-expanded="false"
          aria-controls="ai-mask-help-${def.key}" data-help="${escapeAttr(rangeLine)}">?</button>
        <p id="ai-mask-help-${def.key}" class="ai-mask-param-hint" hidden>${escapeAttr(rangeLine)}</p>
      </div>
    `;
  }

  function ensureModal() {
    let modal = document.getElementById(MODAL_ID);
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = MODAL_ID;
    modal.className = 'modal-overlay';
    modal.style.display = 'none';
    modal.innerHTML = `
      <div class="modal-content config-editor-modal" role="dialog" aria-modal="true" aria-labelledby="ai-mask-settings-title" style="max-width:900px;width:min(900px,94vw)">
        <header class="prompt-title-row" data-dialog-header>
          <h3 id="ai-mask-settings-title" class="highlight-title">AI Mask 自动标注设置</h3>
          <button class="prompt-help-button" type="button" data-prompt-help="ai-mask" aria-label="查看 AI Mask 的输入输出示例">?</button>
          <button class="icon-button" type="button" data-modal-close aria-label="关闭">×</button>
        </header>
        <div class="ai-mask-modal-scroll" data-dialog-body>
          <div id="ai-mask-engine-banner" class="ai-mask-engine-banner"></div>
          <div class="ai-mask-section-title"><h4 style="margin:0">引擎与 Mask 参数</h4></div>
          <div id="ai-mask-settings-grid" class="ai-mask-compact-grid"></div>
          <div class="ai-mask-prompt-block">
            <h4>匹配规则提示词</h4>
            <textarea aria-label="匹配规则提示词" id="ai-mask-methodology" rows="10" spellcheck="false"></textarea>
          </div>
          <details class="ai-mask-prompt-block">
            <summary style="font-weight:800;cursor:pointer">高级：输出 JSON 结构</summary>
            <textarea aria-label="输出 JSON 结构" id="ai-mask-output-structure" rows="8" spellcheck="false"></textarea>
          </details>
          <div class="ai-mask-prompt-block">
            <h4>完整提示词（只读）</h4>
            <textarea aria-label="完整提示词" id="ai-mask-full-prompt" rows="16" readonly spellcheck="false"></textarea>
          </div>
        </div>
        <div class="config-editor-actions" data-dialog-footer>
          <button id="btn-ai-mask-settings-cancel" class="secondary" type="button">取消</button>
          <button id="btn-ai-mask-settings-save" class="success" type="button">保存设置</button>
        </div>
      </div>`;
    document.body.appendChild(modal);
    modal.querySelector('#btn-ai-mask-settings-cancel').addEventListener('click', () => modal.style.display = 'none');
    modal.querySelector('#btn-ai-mask-settings-save').addEventListener('click', saveSettings);
    modal.querySelector('#ai-mask-settings-grid').addEventListener('click', event => {
      const help = event.target.closest('.ai-mask-help');
      if (!help) return;
      const hint = document.getElementById(help.getAttribute('aria-controls'));
      hint.hidden = !hint.hidden;
      help.setAttribute('aria-expanded', String(!hint.hidden));
      if (!hint.hidden) hint.scrollIntoView({ block: 'nearest' });
    });
    modal.querySelector('#ai-mask-methodology').addEventListener('input', updateFullPromptPreview);
    modal.querySelector('#ai-mask-output-structure').addEventListener('input', updateFullPromptPreview);
    return modal;
  }

  function composeFullPrompt(methodology, outputStructure) {
    return `${String(methodology || '').trim()}\n\n--- OUTPUT STRUCTURE / 输出结构 ---\n${String(outputStructure || '').trim()}`;
  }

  function updateFullPromptPreview() {
    const modal = ensureModal();
    const target = modal.querySelector('#ai-mask-full-prompt');
    if (!target) return;
    target.value = composeFullPrompt(
      modal.querySelector('#ai-mask-methodology')?.value,
      modal.querySelector('#ai-mask-output-structure')?.value,
    );
  }

  function openLegacyMaskPrompts() {
    return openSettings({ promptsOnly: true });
  }

  async function openSettings({ promptsOnly = false } = {}) {
    const modal = ensureModal();
    modal.dataset.promptsOnly = String(promptsOnly);
    modal.querySelector('#ai-mask-settings-title').textContent = promptsOnly ? 'AI Mask 候选匹配 · 全局' : 'AI Mask 自动标注设置';
    modal.querySelectorAll('.ai-mask-prompt-block, [data-prompt-help]').forEach(el => { el.hidden = !promptsOnly; });
    modal.querySelectorAll('#ai-mask-engine-banner, .ai-mask-section-title, #ai-mask-settings-grid').forEach(el => { el.hidden = promptsOnly; });
    const session = beginEarlyDialog(modal, '.ai-mask-modal-scroll', '#btn-ai-mask-settings-save',
      promptsOnly ? openLegacyMaskPrompts : openSettings);
    const grid = modal.querySelector('#ai-mask-settings-grid');
    modal.querySelector('details').open = false;
    try {
      const data = await apiGet('/api/settings/ai-mask');
      if (!session.current()) return;
      if (!data.settings || !data.prompts) return session.failed();
      const settings = data.settings;
      const bannerEl = modal.querySelector('#ai-mask-engine-banner');
      if (bannerEl) {
        const info = formatBackendBanner(data.segmentation_backend);
        bannerEl.classList.toggle('gpu-ready', !!info.ready);
        bannerEl.innerHTML = info.html;
      }
      grid.innerHTML = promptsOnly ? '' : PARAMS.map(def => paramRow(def, settings)).join('');
      modal.querySelector('#ai-mask-methodology').value = data.prompts?.methodology || '';
      modal.querySelector('#ai-mask-output-structure').value = data.prompts?.output_structure || '';
      modal.querySelector('#ai-mask-full-prompt').value = data.prompts?.full_prompt || '';
      updateFullPromptPreview();
      session.ready();
    } catch (e) {
      session.failed();
    }
  }

  function collect() {
    const modal = ensureModal();
    const settings = {};
    modal.querySelectorAll('.ai-mask-setting-input').forEach(input => {
      const key = input.dataset.key;
      if (!key || !USER_SETTING_KEYS.has(key)) return;
      if (input.type === 'checkbox') settings[key] = input.checked;
      else if (input.type === 'number') settings[key] = Number(input.value);
      else settings[key] = input.value;
    });
    // A parameter edit must never overwrite an unrelated global prompt, or vice versa.
    if (modal.dataset.promptsOnly !== 'true') return { settings };
    return {
      settings: {},
      prompts: {
        methodology: modal.querySelector('#ai-mask-methodology').value,
        output_structure: modal.querySelector('#ai-mask-output-structure').value
      }
    };
  }

  async function saveSettings() {
    const modal = ensureModal();
    const session = editableEarlyDialog(modal);
    if (!session) return;
    const invalid = [...modal.querySelectorAll('input[type="number"]')].find(input => !input.value || !input.validity.valid);
    if (invalid) {
      showFieldError(invalid, `请输入 ${invalid.min} 至 ${invalid.max} 范围内的值（步长 ${invalid.step}）。`);
      invalid.closest('.ai-mask-param-row')?.scrollIntoView({ block: 'nearest' });
      return;
    }
    session.busy(true);
    try {
      await apiPut('/api/settings/ai-mask', collect());
      if (!session.current()) return;
      toast('AI Mask 设置已保存');
      modal.style.display = 'none';
    } catch (e) {
      if (session.current()) toast(`保存失败：${e.message}`, 6000);
    } finally {
      session.busy(false);
    }
  }

  async function flushStep5DraftBeforeAiMask() {
    const flush = window.PPTStudio?.flushStep5PendingEdits;
    return typeof flush === 'function' ? flush() : false;
  }

  async function runAnnotation(options = {}) {
    const id = projectId();
    if (!id) {
      toast('请先打开项目并进入 AI Mask 标注页。未能识别当前 project_id。', 6000);
      if (options.rethrow) throw new Error('未能识别当前 project_id');
      return false;
    }
    const btn = document.getElementById('step5-btn-ai-mask');
    const currentBtn = document.getElementById('step5-btn-ai-mask-current');
    const settingsBtn = document.getElementById('step5-btn-ai-mask-settings');
    const currentSlideOnly = options && options.currentSlideOnly === true;
    const currentSlideId = currentSlideOnly && typeof window.getCurrentStep5SlideId === 'function'
      ? window.getCurrentStep5SlideId()
      : '';
    if (currentSlideOnly && !currentSlideId) {
      toast('请先打开需要重跑的页面。', 5000);
      return false;
    }
    const navigation = typeof workspaceNavigationVersion === 'undefined' ? null : workspaceNavigationVersion;
    const ownsWorkspace = () => projectId() === id
      && (navigation === null || workspaceNavigationVersion === navigation);
    ensureInlineStatus();
    if (btn) btn.disabled = true;
    if (currentBtn) currentBtn.disabled = true;
    setPreviewMode('mask');
    if (settingsBtn) settingsBtn.disabled = true;
    setInlineStatus(currentSlideOnly ? `正在准备重跑 ${currentSlideId} 的 AI 标注...` : '正在准备 AI 标注...', true, true);
    try {
      if (!(await flushStep5DraftBeforeAiMask())) {
        throw new Error('Mask 草稿尚未保存，请先核对当前修改。');
      }
      if (!ownsWorkspace()) return false;
      setInlineStatus(currentSlideOnly ? `AI 正在重跑 ${currentSlideId}...` : 'AI 正在关联画面元素与演讲稿...', true, true);
      const requestBody = {
        scope: currentSlideOnly ? 'selected_slides' : 'all_slides',
        expected_manifest_sha256: window.PPTStudio.getMaskManifestVersion?.(),
        settings: {
          overwrite_existing_manual_mask: false,
          skip_locked_groups: true,
        },
      };
      if (currentSlideOnly) {
        requestBody.slide_ids = [currentSlideId];
      }
      const result = await apiPost(`/api/projects/${encodeURIComponent(id)}/steps/5/ai-mask/annotate`, requestBody);
      if (!ownsWorkspace()) return result.success === true;
      if (result.cancelled) {
        setInlineStatus('AI 标注已停止，原有 Mask 保留。可重新执行标注。', true, false);
        return false;
      }
      if (result.complete !== true) {
        setReviewIssues({...result, quality_status: 'failed'});
        const error = new Error('仍有画面语块未能完成关联，请重新运行 AI 标注');
        error.retryable = false;
        throw error;
      }
      setInlineStatus(summarizeAnnotationRun(result), true, false);
      const loaded = await window.loadStep5Data?.();
      if (!ownsWorkspace()) return true;
      if (!loaded) {
        setInlineStatus('AI 标注已保存；当前未保存的人工修改仍保留在编辑器中。', true, false);
        return true;
      }
      setReviewIssues(result);
      if (reviewIssues.length > 0) {
        // The persistent, navigable review panel already states the result.
        // A second "done" pill can push the next-step button off screen.
        setInlineStatus('', false, false);
        focusReviewIssue(0);
      } else if (typeof window.focusFirstAiMaskResult === 'function') {
        window.focusFirstAiMaskResult();
      }
      return true;
    } catch (e) {
      if (ownsWorkspace()) {
        setInlineStatus(`AI 标注失败：${e.message || '请求未完成'}`, true, false);
        if (!options.automatic) toast(`❌ AI 标注失败：${e.message}`, 8000);
      }
      if (options.rethrow) throw e;
      return false;
    } finally {
      if (ownsWorkspace()) {
        if (settingsBtn) settingsBtn.disabled = false;
        if (currentBtn) currentBtn.disabled = false;
        if (btn) btn.disabled = false;
        fitFullscreenCanvas();
      }
    }
  }

  function boot() {
    document.getElementById('creation-config-legacy-ai_mask')?.addEventListener('click', openLegacyMaskPrompts);
    installFullscreenFitWatch();
    installPreviewEvents();
    fitFullscreenCanvas();
    injectButtons();
  }

  document.addEventListener('DOMContentLoaded', boot, { once: true });
  if (document.readyState !== 'loading') boot();
})();
