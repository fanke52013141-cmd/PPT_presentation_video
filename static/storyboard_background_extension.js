(function () {
  'use strict';

  const MODAL_ID = 'modal-storyboard-background';

  function apiGet(url) {
    return window.API.get(url);
  }

  function apiPut(url, body) {
    return window.API.put(url, body);
  }

  function apiPostForm(url, body) {
    return window.API.post(url, body);
  }

  function toast(message, duration) {
    if (window.showToast) window.showToast(message, duration || 3000);
    else console.log(message);
  }

  function activeProjectId() {
    return window.PPTStudio?.runtime?.state?.currentProject?.id || '';
  }

  function gcd(a, b) {
    while (b) { const next = a % b; a = b; b = next; }
    return a;
  }

  function canvasGeometry() {
    return typeof window.PPTStudio?.runtime?.getProjectCanvasGeometry === 'function'
      ? window.PPTStudio.runtime.getProjectCanvasGeometry()
      : { width: 1920, height: 1080 };
  }

  function canvasAspectLabel() {
    const geometry = canvasGeometry();
    const width = Math.max(1, Number(geometry.width) || 1920);
    const height = Math.max(1, Number(geometry.height) || 1080);
    const divisor = gcd(width, height) || 1;
    return `${width / divisor}:${height / divisor}`;
  }

  function canvasSizeLabel() {
    const geometry = canvasGeometry();
    return `${Math.max(1, Number(geometry.width) || 1920)}×${Math.max(1, Number(geometry.height) || 1080)}`;
  }


  function ensureButton() {
    document.getElementById('step2-btn-background-settings')?.remove();
    const toolbar = document.querySelector('#step-panel-3 .workflow-toolbar');
    if (!toolbar) return;
    // 2026-10-06 用户裁决：工具栏按钮统一从左到右按工作流排列；
    // 这里只负责创建按钮，位置交给 images.js 的 normalizeStep3ToolbarOrder 归位。

    let deleteAllButton = document.getElementById('step3-btn-delete-all-images');
    if (!deleteAllButton) {
      deleteAllButton = document.createElement('button');
      deleteAllButton.id = 'step3-btn-delete-all-images';
      deleteAllButton.type = 'button';
      deleteAllButton.className = 'secondary step3-delete-all-images';
      deleteAllButton.textContent = '批量删除';
      toolbar.appendChild(deleteAllButton);
      deleteAllButton.addEventListener('click', () => window.deleteAllStep3Images?.());
    }

    let button = document.getElementById('step3-btn-background-settings');
    if (!button) {
      button = document.createElement('button');
      button.id = 'step3-btn-background-settings';
      button.type = 'button';
      button.className = 'secondary';
      button.textContent = '视频背景';
      toolbar.appendChild(button);
      button.addEventListener('click', openModal);
    }
    window.normalizeStep3ToolbarOrder?.();
  }

  function ensureModal() {
    let modal = document.getElementById(MODAL_ID);
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = MODAL_ID;
    modal.className = 'modal-overlay';
    modal.style.display = 'none';
    modal.innerHTML = `
      <div class="modal-content storyboard-bg-modal" role="dialog" aria-modal="true" aria-labelledby="storyboard-bg-title">
        <header class="storyboard-bg-header">
          <h3 id="storyboard-bg-title" class="storyboard-bg-title"><span class="storyboard-bg-title-icon">▧</span>最终视频背景设置</h3>
          <button id="btn-storyboard-bg-x" class="storyboard-bg-close" type="button" aria-label="关闭"><span aria-hidden="true">×</span></button>
        </header>
        <div class="storyboard-bg-body">
          <div class="storyboard-bg-column storyboard-bg-options">
            <section class="storyboard-bg-section">
              <h4 class="storyboard-bg-section-title">1. 选择背景类型</h4>
              <div class="storyboard-bg-choice-grid">
                <label class="storyboard-bg-choice" data-mode-card="image">
                  <input type="radio" name="storyboard-bg-mode" value="image">
                  <span class="storyboard-bg-choice-icon">▧</span><strong>上传图片</strong><small>上传图片作为最终视频背景</small>
                </label>
                <label class="storyboard-bg-choice" data-mode-card="solid">
                  <input type="radio" name="storyboard-bg-mode" value="solid">
                  <span class="storyboard-bg-choice-icon">◉</span><strong>纯色背景</strong><small>使用纯色作为最终视频背景</small>
                </label>
              </div>
            </section>
            <section id="storyboard-bg-solid-panel" class="storyboard-bg-section storyboard-bg-mode-panel">
              <h4 class="storyboard-bg-section-title">2. 设置背景颜色</h4>
              <label class="storyboard-bg-hex-label" for="storyboard-bg-color-text">颜色值（HEX）</label>
              <div class="storyboard-bg-hex"><span>#</span><input id="storyboard-bg-color-text" type="text" maxlength="7" value="FFFFFF" inputmode="text"><input id="storyboard-bg-color" type="color" value="#FFFFFF" aria-label="选择背景颜色"></div>
              <p class="storyboard-bg-help">请输入 6 位 HEX 颜色值，例如 #7B61FF</p>
            </section>
            <div id="storyboard-bg-image-panel" class="storyboard-bg-mode-panel">
              <section class="storyboard-bg-section">
                <h4 class="storyboard-bg-section-title">2. 图片显示方式</h4>
                <div class="storyboard-bg-choice-grid">
                  <label class="storyboard-bg-choice" data-fit-card="cover"><input type="radio" name="storyboard-bg-fit-choice" value="cover"><span class="storyboard-bg-choice-icon">▣</span><strong>铺满画面</strong><small>等比放大铺满整个画布，超出边缘会被裁剪</small></label>
                  <label class="storyboard-bg-choice" data-fit-card="contain"><input type="radio" name="storyboard-bg-fit-choice" value="contain"><span class="storyboard-bg-choice-icon">▭</span><strong>完整显示</strong><small>完整显示图片，留白区域使用背景色补齐</small></label>
                </div>
                <input id="storyboard-bg-fit" type="hidden" value="cover">
              </section>
              <section class="storyboard-bg-section">
                <h4 class="storyboard-bg-section-title">3. 上传背景图片</h4>
                <div class="storyboard-bg-upload-line"><label class="storyboard-bg-file-button" for="storyboard-bg-file">⇧ 选择文件</label><span id="storyboard-bg-file-name" class="storyboard-bg-file-name">未选择任何文件</span></div>
                <input id="storyboard-bg-file" type="file" accept="image/jpeg,image/png,image/webp">
                <p class="storyboard-bg-help">支持 JPG / PNG / WEBP，建议尺寸 ${canvasSizeLabel()}，大小不超过 12MB</p>
                <label id="storyboard-bg-dropzone" class="storyboard-bg-dropzone" for="storyboard-bg-file"><div><span>⬆</span><strong>拖拽图片到这里，或点击上传</strong><small>始终以 ${canvasAspectLabel()} 画面预览</small></div></label>
              </section>
            </div>
          </div>
          <div class="storyboard-bg-column storyboard-bg-preview-column">
            <h4 class="storyboard-bg-preview-title">效果预览</h4>
            <span class="storyboard-bg-preview-meta">${canvasAspectLabel()} 预览</span>
            <div id="storyboard-bg-preview" class="storyboard-bg-preview"></div>
            <p id="storyboard-bg-status" class="storyboard-bg-help"></p>
          </div>
        </div>
        <footer class="storyboard-bg-footer"><button id="btn-storyboard-bg-cancel" class="secondary" type="button">取消</button><button id="btn-storyboard-bg-save" class="primary" type="button">保存设置</button></footer>
      </div>`;
    document.body.appendChild(modal);

    const close = () => {
      if (modal.dataset.previewObjectUrl) URL.revokeObjectURL(modal.dataset.previewObjectUrl);
      modal.dataset.previewObjectUrl = '';
      modal.style.display = 'none';
    };
    modal.addEventListener('click', event => { if (event.target === modal) close(); });
    modal.querySelector('#btn-storyboard-bg-cancel').addEventListener('click', close);
    modal.querySelector('#btn-storyboard-bg-x').addEventListener('click', close);
    modal.querySelector('#btn-storyboard-bg-save').addEventListener('click', saveBackground);
    modal.querySelectorAll('input[name="storyboard-bg-mode"]').forEach(input => input.addEventListener('change', () => setMode(input.value)));
    modal.querySelectorAll('input[name="storyboard-bg-fit-choice"]').forEach(input => input.addEventListener('change', () => {
      modal.querySelector('#storyboard-bg-fit').value = input.value;
      renderPreview();
    }));
    modal.querySelector('#storyboard-bg-color-text').addEventListener('input', syncColorFromText);
    modal.querySelector('#storyboard-bg-color').addEventListener('input', event => {
      clearFieldError(modal.querySelector('#storyboard-bg-color-text'));
      modal.querySelector('#storyboard-bg-color-text').value = event.target.value.slice(1).toUpperCase();
      renderPreview();
    });
    modal.querySelector('#storyboard-bg-file').addEventListener('change', handleFileSelection);
    const dropzone = modal.querySelector('#storyboard-bg-dropzone');
    ['dragenter', 'dragover'].forEach(name => dropzone.addEventListener(name, event => { event.preventDefault(); dropzone.classList.add('dragover'); }));
    ['dragleave', 'drop'].forEach(name => dropzone.addEventListener(name, event => { event.preventDefault(); dropzone.classList.remove('dragover'); }));
    dropzone.addEventListener('drop', event => {
      const files = Array.from(event.dataTransfer?.files || []).filter(file => file.type.startsWith('image/'));
      if (!files.length) return toast('请拖入有效的图片文件。');
      const transfer = new DataTransfer();
      transfer.items.add(files[0]);
      modal.querySelector('#storyboard-bg-file').files = transfer.files;
      handleFileSelection();
    });
    return modal;
  }

  function normalizedColor() {
    const modal = ensureModal();
    const value = String(modal.querySelector('#storyboard-bg-color-text').value || '').replace(/^#/, '').toUpperCase();
    return /^[0-9A-F]{6}$/.test(value) ? `#${value}` : '#FFFFFF';
  }

  function syncColorFromText() {
    const modal = ensureModal();
    const text = modal.querySelector('#storyboard-bg-color-text');
    clearFieldError(text);
    text.value = text.value.replace(/[^0-9a-f]/gi, '').slice(0, 6).toUpperCase();
    if (text.value.length === 6) modal.querySelector('#storyboard-bg-color').value = `#${text.value}`;
    renderPreview();
  }

  function setMode(mode) {
    const modal = ensureModal();
    modal.dataset.mode = mode === 'image' ? 'image' : 'solid';
    modal.querySelectorAll('[data-mode-card]').forEach(card => {
      const active = card.dataset.modeCard === modal.dataset.mode;
      card.classList.toggle('active', active);
      card.querySelector('input').checked = active;
    });
    modal.querySelector('#storyboard-bg-image-panel').hidden = modal.dataset.mode !== 'image';
    modal.querySelector('#storyboard-bg-solid-panel').hidden = modal.dataset.mode !== 'solid';
    renderPreview();
  }

  function handleFileSelection() {
    const modal = ensureModal();
    const file = modal.querySelector('#storyboard-bg-file').files?.[0];
    if (!file) return;
    if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type) || file.size > 12 * 1024 * 1024) {
      if (modal.dataset.previewObjectUrl) URL.revokeObjectURL(modal.dataset.previewObjectUrl);
      modal.dataset.previewObjectUrl = '';
      modal.querySelector('#storyboard-bg-file-name').textContent = modal.dataset.imageUrl ? '已上传背景图片' : '未选择任何文件';
      renderPreview();
      modal.querySelector('#storyboard-bg-file').value = '';
      return toast('请选择不超过 12 MB 的 JPG、PNG 或 WEBP 图片。', 4500);
    }
    if (modal.dataset.previewObjectUrl) URL.revokeObjectURL(modal.dataset.previewObjectUrl);
    modal.dataset.previewObjectUrl = URL.createObjectURL(file);
    modal.querySelector('#storyboard-bg-file-name').textContent = file.name;
    setMode('image');
  }

  function renderPreview(background) {
    const modal = ensureModal();
    const mode = modal.dataset.mode || background?.mode || 'solid';
    const fit = modal.querySelector('#storyboard-bg-fit').value || background?.image_fit || 'cover';
    const color = normalizedColor();
    const preview = modal.querySelector('#storyboard-bg-preview');
    const imageUrl = modal.dataset.previewObjectUrl || background?.image_url || modal.dataset.imageUrl || '';
    const components = [1, 3, 5].map(at => parseInt(color.slice(at, at + 2), 16) / 255);
    const [r, g, b] = components.map(channel => channel <= 0.04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4);
    const luminance = .2126 * r + .7152 * g + .0722 * b;
    preview.style.color = luminance > .179 ? '#000000' : '#FFFFFF';
    modal.querySelectorAll('[data-fit-card]').forEach(card => {
      const active = card.dataset.fitCard === fit;
      card.classList.toggle('active', active);
      card.querySelector('input').checked = active;
    });
    preview.style.background = color;
    if (mode === 'image' && imageUrl) {
      preview.innerHTML = `<img src="${imageUrl}" alt="最终视频背景预览" style="object-fit:${fit};background:${color}">`;
    } else if (mode === 'image') {
      preview.innerHTML = `<div class="storyboard-bg-preview-placeholder"><span>▧</span><strong>上传后在这里预览</strong><small>预览比例固定为 ${canvasAspectLabel()}</small></div>`;
    } else {
      preview.innerHTML = `<strong>纯色背景预览<br><small>${color}</small></strong>`;
    }
  }

  async function openModal() {
    const projectId = activeProjectId();
    if (!projectId) return toast('请先打开项目。');
    const modal = ensureModal();
    modal.dataset.projectId = String(projectId);
    modal.querySelector('#storyboard-bg-image-panel .storyboard-bg-help').textContent =
      `支持 JPG / PNG / WEBP，建议尺寸 ${canvasSizeLabel()}，大小不超过 12MB`;
    modal.querySelector('#storyboard-bg-dropzone small').textContent = `始终以 ${canvasAspectLabel()} 画面预览`;
    modal.querySelector('.storyboard-bg-preview-meta').textContent = `${canvasAspectLabel()} 预览`;
    if (modal.dataset.previewObjectUrl) URL.revokeObjectURL(modal.dataset.previewObjectUrl);
    modal.dataset.previewObjectUrl = '';
    const session = beginEarlyDialog(modal, '.storyboard-bg-body', '#btn-storyboard-bg-save', openModal);
    const save = modal.querySelector('#btn-storyboard-bg-save');
    save.textContent = '保存设置';
    clearFieldError(modal.querySelector('#storyboard-bg-color-text'));
    modal.querySelector('#storyboard-bg-file').value = '';
    try {
      const result = await apiGet(`/api/projects/${encodeURIComponent(projectId)}/storyboard-background`);
      if (String(activeProjectId()) !== String(projectId) || modal.dataset.projectId !== String(projectId)) return;
      if (!session.current()) return;
      if (!result.background) return session.failed();
      const background = result.background;
      modal.dataset.imageUrl = background.image_url || '';
      modal.querySelector('#storyboard-bg-fit').value = background.image_fit || 'cover';
      const color = String(background.solid_color || '#FFFFFF').toUpperCase();
      modal.querySelector('#storyboard-bg-color').value = color;
      modal.querySelector('#storyboard-bg-color-text').value = color.slice(1);
      modal.querySelector('#storyboard-bg-file').value = '';
      modal.querySelector('#storyboard-bg-file-name').textContent = background.image_exists ? '已上传背景图片' : '未选择任何文件';
      setMode(background.mode || (background.image_exists ? 'image' : 'solid'));
      renderPreview(background);
      session.ready();
    } catch (error) {
      session.failed();
    }
  }

  async function saveBackground() {
    const projectId = activeProjectId();
    if (!projectId) return;
    const modal = ensureModal();
    if (modal.dataset.projectId !== String(projectId)) {
      modal.style.display = 'none';
      return toast('项目已切换，请重新打开背景设置。');
    }
    const session = editableEarlyDialog(modal);
    if (!session) return;
    const button = modal.querySelector('#btn-storyboard-bg-save');
    const mode = modal.dataset.mode || 'solid';
    const file = modal.querySelector('#storyboard-bg-file').files?.[0];
    if (mode === 'image' && !file && !modal.dataset.imageUrl) return toast('请先上传一张背景图片。', 4500);
    const hex = modal.querySelector('#storyboard-bg-color-text');
    if (mode === 'solid' && !/^[A-F0-9]{6}$/i.test(hex.value)) {
      return showFieldError(hex, '请输入完整的 6 位颜色值，例如 7B61FF。');
    }
    const payload = { mode, solid_color: normalizedColor(), image_fit: modal.querySelector('#storyboard-bg-fit').value || 'cover' };
    session.busy(true);
    button.textContent = '保存中...';
    try {
      // First persist the requested fit so the upload endpoint renders the new file correctly.
      await apiPut(`/api/projects/${encodeURIComponent(projectId)}/storyboard-background`, payload);
      if (file) {
        const form = new FormData();
        form.append('file', file);
        await apiPostForm(`/api/projects/${encodeURIComponent(projectId)}/storyboard-background/image`, form);
      }
      const result = await apiPut(`/api/projects/${encodeURIComponent(projectId)}/storyboard-background`, payload);
      if (!session.current()) return;
      if (modal.dataset.previewObjectUrl) URL.revokeObjectURL(modal.dataset.previewObjectUrl);
      modal.dataset.previewObjectUrl = '';
      modal.dataset.imageUrl = result.background?.image_url || modal.dataset.imageUrl || '';
      modal.style.display = 'none';
      toast('最终视频背景已保存。', 3500);
    } catch (error) {
      if (session.current()) toast(`最终视频背景保存失败：${error.message}`, 7000);
    } finally {
      session.busy(false);
      if (session.current()) button.textContent = '保存设置';
    }
  }

  function boot() {
    ensureButton();
  }

  document.addEventListener('DOMContentLoaded', boot);
  if (document.readyState !== 'loading') boot();
})();
