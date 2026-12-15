(function () {
  'use strict';

  const STATE = {
    projectId: '',
    activeTab: 'template',
    style: {},
    references: { images: [] },
    templates: [],
    templateDetails: new Map(),
    selectedTemplateId: 'handdrawn',
    revision: null,
    drafts: new Map(),
  };

  // Multi-request actions (e.g. collecting named-template images) must not
  // continue in a different project if the user dismisses the editor.
  const stale = Symbol('closed style editor');
  async function scoped(request) {
    const session = earlyDialogSessions.get(ensureModal());
    if (!session?.current()) throw stale;
    const result = await request();
    if (!session.current()) throw stale;
    return result;
  }
  const apiGet = url => scoped(() => window.API.get(url));
  const apiPost = (url, body) => scoped(() => window.API.post(url, body));
  const apiPostForm = apiPost;
  const apiPut = (url, body) => scoped(() => window.API.put(url, body));
  const apiDelete = url => scoped(() => window.API.delete(url));

  function toast(message, duration) {
    if (window.showToast) window.showToast(message, duration || 3000);
    else console.log(message);
  }

  const esc = value => window.escHtml(String(value ?? ''));

  function projectCanvasLabel() {
    const geometry = typeof window.PPTStudio?.runtime?.getProjectCanvasGeometry === 'function'
      ? window.PPTStudio.runtime.getProjectCanvasGeometry()
      : { width: 1920, height: 1080 };
    const width = Math.max(1, Number(geometry.width) || 1920);
    const height = Math.max(1, Number(geometry.height) || 1080);
    const divisor = gcd(width, height) || 1;
    return `${width / divisor}:${height / divisor}${height > width ? ' 竖图' : ' 横图'}`;
  }

  function gcd(a, b) {
    while (b) { const next = a % b; a = b; b = next; }
    return a;
  }

  function step3ImageStyleUrl(projectId, suffix) {
    return `/api/projects/${encodeURIComponent(projectId)}/steps/3/image-style${suffix || ''}`;
  }

  function rememberProjectId(projectId) {
    if (!projectId) return;
    if (STATE.projectId && STATE.projectId !== String(projectId)) {
      STATE.selectedTemplateId = 'handdrawn';
      STATE.activeTab = 'template';
    }
    STATE.projectId = String(projectId);
    sessionStorage.setItem('ppt_project_style_reference_project_id', STATE.projectId);
    sessionStorage.setItem('ppt_image_style_reverse_project_id', STATE.projectId);
  }

  function activeProjectId() {
    const projectId = window.PPTStudio?.runtime?.state?.currentProject?.id;
    return projectId ? String(projectId) : '';
  }

  function bindWorkspaceLifecycle() {
    document.addEventListener('ppt:workspace-opened', event => {
      rememberProjectId(event.detail.projectId);
      ensureStep3EntryButton();
    });
    document.addEventListener('ppt:workspace-closed', () => {
      STATE.projectId = '';
      STATE.selectedTemplateId = 'handdrawn';
      STATE.activeTab = 'template';
      sessionStorage.removeItem('ppt_project_style_reference_project_id');
      sessionStorage.removeItem('ppt_image_style_reverse_project_id');
      closeManager();
    });
  }

  function ensureModal() {
    let modal = document.getElementById('modal-style-reference-manager');
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = 'modal-style-reference-manager';
    modal.className = 'modal-overlay';
    modal.style.display = 'none';
    modal.innerHTML = `
      <div class="modal-content style-ref-modal" role="dialog" aria-modal="true" aria-labelledby="style-ref-title">
        <header class="style-ref-header prompt-title-row" data-dialog-header><h3 id="style-ref-title">图片风格设置</h3><button id="btn-style-panel-reference-prompt" class="secondary" type="button">预览图 Prompt</button><button class="prompt-help-button" type="button" data-prompt-help="step3-style" aria-label="查看图片风格设置的输入输出示例">?</button><button id="btn-style-ref-x" class="style-ref-x icon-button" type="button" aria-label="关闭">×</button></header>
        <nav class="style-ref-tabs" aria-label="图片风格设置方式">
          <button class="style-ref-tab active" type="button" data-style-tab="template">使用模板</button>
          <button class="style-ref-tab" type="button" data-style-tab="manual">手写 System Content</button>
          <button class="style-ref-tab" type="button" data-style-tab="reverse">图片反推</button>
        </nav>
        <main class="style-ref-workbench" data-dialog-body>
          <section class="style-ref-view" data-style-view="template">
            <div class="style-workbench-panel"><h4>选择模板 <small data-style-canvas></small></h4><select id="style-panel-template-select" hidden><option value="current">当前图片风格</option></select><div id="style-template-catalog" class="style-template-catalog"></div></div>
            <div class="style-workbench-panel">
              <label class="style-panel-label" for="style-template-system-content">System Content</label>
              <textarea id="style-template-system-content" class="style-system-textarea" rows="8" readonly placeholder="待选模板"></textarea>
              <div class="style-ref-output-head"><h4>效果预览（生图参考）</h4><div class="style-ref-actions"><button id="btn-style-template-generate" class="style-ref-primary" type="button">生成 3 张预览图</button></div></div>
              <div id="style-template-preview" class="style-ref-preview-grid" data-style-preview-list></div>
            </div>
          </section>
          <section class="style-ref-view" data-style-view="manual" hidden>
            <div class="style-workbench-panel">
              <div class="style-ref-output-head early-style-action-head"><h4>System Content</h4><div class="style-ref-actions"><button id="btn-style-panel-clear-system" class="secondary" type="button">清空内容</button><button id="btn-style-ref-regenerate" class="style-ref-primary" type="button">生成 3 张预览图</button></div></div>
              <div class="style-ref-field"><label class="style-panel-label" for="style-panel-template-name">模板名称（可选）</label><input id="style-panel-template-name" class="style-ref-input" type="text" maxlength="120" placeholder="例如：极简自然产品风格"></div>
              <textarea id="style-panel-system-content" aria-label="手写图片风格系统提示词" class="style-system-textarea" rows="16" spellcheck="false" placeholder="输入图片风格提示词"></textarea>
              <button id="btn-style-panel-save-system" type="button" hidden>保存 System Content</button>
            </div>
            <div class="style-workbench-panel">
              <div class="style-ref-output-head"><h4>效果预览（生图参考）</h4><div class="style-ref-actions"><label class="style-ref-upload-button" for="style-panel-upload-files">⇧ 手动上传参考图</label><input id="style-panel-upload-files" aria-label="手动上传参考图" type="file" accept="image/*" multiple><button id="btn-style-panel-upload-run" type="button" hidden>上传为参考图</button></div></div>
              <div id="style-ref-list" class="style-ref-preview-grid" data-style-preview-list></div>
            </div>
          </section>
          <section id="style-panel-reverse-section" class="style-ref-view" data-style-view="reverse" hidden>
            <div class="style-workbench-panel">
              <div class="style-ref-output-head"><h4>上传参考图 <small id="style-reverse-file-count">0 / 3</small></h4><div class="style-ref-actions"><button id="btn-style-panel-reverse-run" class="style-ref-primary" type="button">反推 System Content</button><button id="btn-style-panel-reverse-prompt" class="secondary" type="button">反推 Prompt</button><button class="prompt-help-button" type="button" data-prompt-help="style-reverse" aria-label="查看参考图反推 Prompt 的输入输出示例">?</button></div></div>
              <input id="style-panel-reverse-files" aria-label="上传或更换反推参考图" type="file" accept="image/*" multiple>
              <div id="style-panel-reverse-preview" class="style-reverse-upload-grid"></div>
              <label class="style-panel-label" for="style-panel-reverse-requirement">补充要求（可选）</label>
              <textarea id="style-panel-reverse-requirement" class="style-system-textarea" rows="5" placeholder="例如：保留光线与色调"></textarea>
              <label hidden><input id="style-panel-reverse-generate-refs" type="checkbox">反推后生成参考图</label>
            </div>
            <div class="style-workbench-panel">
              <div class="style-ref-output-head"><h4>System Content 结果</h4><button id="btn-style-reverse-generate" class="secondary" type="button">生成 3 张预览图</button></div>
              <textarea id="style-panel-reverse-result" aria-label="反推得到的系统提示词" class="style-reverse-result" rows="10" readonly placeholder="待反推"></textarea>
              <div class="style-ref-output-head"><h4>效果预览（生图参考）</h4></div>
              <div id="style-reverse-output-preview" class="style-ref-preview-grid" data-style-preview-list></div>
            </div>
          </section>
        </main>
        <footer class="style-ref-footer" data-dialog-footer><div class="style-ref-footer-left"><button id="btn-style-panel-template-save" class="secondary" type="button">保存为模板</button><button id="btn-style-panel-template-delete" type="button" hidden>删除所选模板</button><button id="btn-style-ref-refresh" type="button" hidden>刷新</button><button id="btn-style-ref-delete-all" type="button" hidden>清空全部</button></div><div class="style-ref-footer-right"><button id="btn-style-ref-close" class="secondary" type="button">取消</button><button id="btn-style-apply" class="style-ref-primary" type="button">应用到本次生成</button></div></footer>
      </div>`;
    document.body.appendChild(modal);

    modal.addEventListener('click', event => { if (event.target === modal) closeManager(); });
    modal.querySelector('#btn-style-ref-x').addEventListener('click', closeManager);
    modal.querySelector('#btn-style-ref-close').addEventListener('click', closeManager);
    modal.querySelectorAll('[data-style-tab]').forEach(button => button.addEventListener('click', () => setActiveTab(button.dataset.styleTab)));
    modal.querySelector('#btn-style-template-generate').addEventListener('click', event => regenerateReferences(event.currentTarget).catch(showError));
    modal.querySelector('#btn-style-panel-template-save').addEventListener('click', () => saveNamedTemplate().catch(showError));
    modal.querySelector('#btn-style-panel-template-delete').addEventListener('click', () => deleteSelectedTemplate().catch(showError));
    modal.querySelector('#btn-style-panel-clear-system').addEventListener('click', () => { modal.querySelector('#style-panel-system-content').value = ''; });
    modal.querySelector('#btn-style-panel-save-system').addEventListener('click', () => applyCurrentMode().catch(showError));
    modal.querySelector('#btn-style-ref-regenerate').addEventListener('click', event => regenerateReferences(event.currentTarget).catch(showError));
    modal.querySelector('#style-panel-upload-files').addEventListener('change', () => uploadManualReferences().catch(showError));
    modal.querySelector('#btn-style-panel-upload-run').addEventListener('click', () => uploadManualReferences().catch(showError));
    modal.querySelector('#style-panel-reverse-files').addEventListener('change', () => {
      renderInlineReversePreview();
      STATE.reverseNeedsRun = true;
    });
    modal.querySelector('#style-panel-reverse-requirement').addEventListener('input', () => { STATE.reverseNeedsRun = true; });
    modal.querySelector('#btn-style-panel-reference-prompt').addEventListener('click', () => openReferencePromptEditor().catch(showError));
    modal.querySelector('#btn-style-panel-reverse-prompt').addEventListener('click', () => openReversePromptEditor().catch(showError));
    modal.querySelector('#btn-style-panel-reverse-run').addEventListener('click', event => runInlineReverse(event.currentTarget).catch(showError));
    modal.querySelector('#btn-style-reverse-generate').addEventListener('click', event => {
      if (!needsReverseRun()) regenerateReferences(event.currentTarget).catch(showError);
    });
    modal.querySelector('#btn-style-ref-refresh').addEventListener('click', () => loadReferences().catch(showError));
    modal.querySelector('#btn-style-ref-delete-all').addEventListener('click', () => deleteAllReferences().catch(showError));
    modal.querySelector('#btn-style-apply').addEventListener('click', event => applyCurrentMode(event.currentTarget).catch(showError));
    renderInlineReversePreview();
    return modal;
  }

  function composeReversePrompt(systemContent, outputExample) {
    return `${String(systemContent || '').trim()}\n\n<OutputExample>\n${String(outputExample || '').trim()}\n</OutputExample>`;
  }

  function updateReversePromptPreview() {
    const modal = document.getElementById('modal-style-reverse-prompt');
    if (!modal) return;
    modal.querySelector('#style-reverse-full-prompt').value = composeReversePrompt(
      modal.querySelector('#style-reverse-system-prompt').value,
      modal.querySelector('#style-reverse-output-example').value,
    );
  }

  function ensureReversePromptEditor() {
    let modal = document.getElementById('modal-style-reverse-prompt');
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = 'modal-style-reverse-prompt';
    modal.className = 'modal-overlay';
    modal.style.display = 'none';
    modal.innerHTML = `
      <div class="modal-content config-editor-modal" role="dialog" aria-modal="true" aria-labelledby="style-reverse-prompt-title">
        <div class="prompt-title-row early-prompt-header" data-dialog-header><h3 id="style-reverse-prompt-title" class="highlight-title">参考图反推 · Prompt</h3><button class="prompt-help-button" type="button" data-prompt-help="style-reverse" aria-label="查看参考图反推的输入输出示例">?</button><button id="btn-style-reverse-prompt-x" type="button" class="icon-button" aria-label="关闭">×</button></div>
        <div class="config-editor-scroll" data-dialog-body>
          <label for="style-reverse-system-prompt">System Content</label>
          <textarea id="style-reverse-system-prompt" rows="14" spellcheck="false"></textarea>
          <label for="style-reverse-output-example">Output Example</label>
          <textarea id="style-reverse-output-example" rows="12" spellcheck="false"></textarea>
          <label for="style-reverse-full-prompt">完整提示词（只读）</label>
          <textarea id="style-reverse-full-prompt" rows="16" readonly spellcheck="false"></textarea>
        </div>
        <div class="config-editor-actions" data-dialog-footer>
          <button id="btn-style-reverse-prompt-reset" class="secondary" type="button">恢复默认</button>
          <button id="btn-style-reverse-prompt-cancel" class="secondary" type="button">取消</button>
          <button id="btn-style-reverse-prompt-save" class="success" type="button">保存当前 Prompt</button>
        </div>
      </div>`;
    document.body.appendChild(modal);
    modal.addEventListener('click', event => { if (event.target === modal) modal.style.display = 'none'; });
    modal.querySelector('#btn-style-reverse-prompt-cancel').addEventListener('click', () => { modal.style.display = 'none'; });
    modal.querySelector('#btn-style-reverse-prompt-x').addEventListener('click', () => { modal.style.display = 'none'; });
    modal.querySelector('#style-reverse-system-prompt').addEventListener('input', updateReversePromptPreview);
    modal.querySelector('#style-reverse-output-example').addEventListener('input', updateReversePromptPreview);
    modal.querySelector('#btn-style-reverse-prompt-reset').addEventListener('click', () => {
      const defaults = modal._promptDefaults || {};
      modal.querySelector('#style-reverse-system-prompt').value = defaults.system_content || '';
      modal.querySelector('#style-reverse-output-example').value = defaults.output_example || '';
      updateReversePromptPreview();
    });
    modal.querySelector('#btn-style-reverse-prompt-save').addEventListener('click', async event => {
      const button = event.currentTarget;
      const session = editableEarlyDialog(modal);
      if (!session) return;
      const systemContent = modal.querySelector('#style-reverse-system-prompt').value.trim();
      const outputExample = modal.querySelector('#style-reverse-output-example').value.trim();
      if (!systemContent || !outputExample) {
        toast('System Content 和 Output Example 不能为空。', 4000);
        return;
      }
      const original = button.textContent;
      session.busy(true);
      button.textContent = '保存中...';
      try {
        await apiPut('/api/settings/image-style-reverse', { prompts: { system_content: systemContent, output_example: outputExample } });
        if (!session.current()) return;
        modal.style.display = 'none';
        toast('参考图反推 Prompt 已保存。', 3500);
      } catch (error) {
        if (session.current()) showError(error);
      } finally {
        session.busy(false);
        if (session.current()) button.textContent = original;
      }
    });
    return modal;
  }

  async function openReversePromptEditor() {
    const modal = ensureReversePromptEditor();
    const session = beginEarlyDialog(modal, '.config-editor-scroll',
      '#btn-style-reverse-prompt-reset, #btn-style-reverse-prompt-save', openReversePromptEditor);
    modal.querySelector('#btn-style-reverse-prompt-save').textContent = '保存当前 Prompt';
    let result;
    try {
      result = await apiGet('/api/settings/image-style-reverse');
    } catch {
      return session.failed();
    }
    if (!session.current()) return;
    if (!result.prompts) return session.failed();
    session.ready();
    const prompts = result.prompts || {};
    modal._promptDefaults = result.defaults || {};
    modal.querySelector('#style-reverse-system-prompt').value = prompts.system_content || '';
    modal.querySelector('#style-reverse-output-example').value = prompts.output_example || '';
    updateReversePromptPreview();
  }

  function ensureReferencePromptEditor() {
    let modal = document.getElementById('modal-style-reference-generation-prompt');
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = 'modal-style-reference-generation-prompt';
    modal.className = 'modal-overlay';
    modal.style.display = 'none';
    modal.innerHTML = `
      <div class="modal-content config-editor-modal" role="dialog" aria-modal="true" aria-labelledby="style-reference-generation-prompt-title">
        <div class="prompt-title-row early-prompt-header" data-dialog-header><h3 id="style-reference-generation-prompt-title" class="highlight-title">风格预览图 · Prompt</h3><button class="prompt-help-button" type="button" data-prompt-help="style-reference-generation" aria-label="查看风格预览图的输入输出示例">?</button><button id="btn-style-reference-generation-x" class="icon-button" type="button" aria-label="关闭">×</button></div>
        <div class="config-editor-scroll" data-dialog-body>
          <label for="style-reference-generation-system-prompt">System Content</label>
          <textarea id="style-reference-generation-system-prompt" rows="14" spellcheck="false"></textarea>
          <label for="style-reference-generation-full-prompt">完整提示词示例（只读）</label>
          <textarea id="style-reference-generation-full-prompt" rows="18" readonly spellcheck="false"></textarea>
        </div>
        <div class="config-editor-actions" data-dialog-footer>
          <button id="btn-style-reference-generation-reset" class="secondary" type="button">恢复默认</button>
          <button id="btn-style-reference-generation-cancel" class="secondary" type="button">取消</button>
          <button id="btn-style-reference-generation-save" class="success" type="button">保存当前 Prompt</button>
        </div>
      </div>`;
    document.body.appendChild(modal);
    modal.addEventListener('click', event => { if (event.target === modal) modal.style.display = 'none'; });
    modal.querySelector('#btn-style-reference-generation-cancel').addEventListener('click', () => { modal.style.display = 'none'; });
    modal.querySelector('#btn-style-reference-generation-x').addEventListener('click', () => { modal.style.display = 'none'; });
    modal.querySelector('#btn-style-reference-generation-reset').addEventListener('click', () => {
      modal.querySelector('#style-reference-generation-system-prompt').value = modal._promptDefaults?.system_content || '';
    });
    modal.querySelector('#btn-style-reference-generation-save').addEventListener('click', async event => {
      const button = event.currentTarget;
      const session = editableEarlyDialog(modal);
      if (!session) return;
      const systemContent = modal.querySelector('#style-reference-generation-system-prompt').value.trim();
      if (!systemContent) {
        toast('System Content 不能为空。', 4000);
        return;
      }
      const original = button.textContent;
      session.busy(true);
      button.textContent = '保存中...';
      try {
        await apiPut('/api/settings/image-style-reference-generation', { prompts: { system_content: systemContent } });
        if (!session.current()) return;
        modal.style.display = 'none';
        toast('风格预览图 Prompt 已保存。', 3500);
      } catch (error) {
        if (session.current()) showError(error);
      } finally {
        session.busy(false);
        if (session.current()) button.textContent = original;
      }
    });
    return modal;
  }

  async function openReferencePromptEditor() {
    const modal = ensureReferencePromptEditor();
    const session = beginEarlyDialog(modal, '.config-editor-scroll',
      '#btn-style-reference-generation-reset, #btn-style-reference-generation-save', openReferencePromptEditor);
    modal.querySelector('#btn-style-reference-generation-save').textContent = '保存当前 Prompt';
    let result;
    try {
      result = await apiGet('/api/settings/image-style-reference-generation');
    } catch {
      return session.failed();
    }
    if (!session.current()) return;
    if (!result.prompts) return session.failed();
    session.ready();
    modal._promptDefaults = result.defaults || {};
    modal.querySelector('#style-reference-generation-system-prompt').value = result.prompts?.system_content || '';
    modal.querySelector('#style-reference-generation-full-prompt').value = result.prompts?.full_prompt_example || '';
  }

  function showError(error) {
    if (error === stale) return;
    toast(error?.message || String(error || '操作失败'), 7000);
  }

  function ensureStep3EntryButton() {
    ensureModal();
    const toolbar = document.querySelector('#step-panel-3 .workflow-toolbar');
    if (!toolbar || document.getElementById('step3-btn-image-style-panel')) return;
    const button = document.getElementById('step3-btn-style') || document.createElement('button');
    button.id = 'step3-btn-image-style-panel';
    button.className = 'secondary';
    button.type = 'button';
    button.textContent = '图片风格';
    button.title = '图片风格设置';
    if (button.dataset.styleManagerBound !== '1') {
      button.dataset.styleManagerBound = '1';
      button.addEventListener('click', () => openManager().catch(showError));
    }
    if (button.parentElement !== toolbar) {
      const confirm = document.getElementById('step3-btn-confirm');
      toolbar.insertBefore(button, confirm || null);
    }
  }

  function setActiveTab(tab) {
    STATE.activeTab = ['template', 'manual', 'reverse'].includes(tab) ? tab : 'template';
    const modal = ensureModal();
    modal.querySelectorAll('[data-style-tab]').forEach(button => {
      const selected = button.dataset.styleTab === STATE.activeTab;
      button.classList.toggle('active', selected);
      button.setAttribute('aria-pressed', String(selected));
    });
    modal.querySelector('.style-ref-workbench').scrollTop = 0;
    modal.querySelectorAll('[data-style-view]').forEach(view => { view.hidden = view.dataset.styleView !== STATE.activeTab; });
  }

  function referenceCardsHtml(images, deletable) {
    const normalized = Array.isArray(images) ? images.slice(0, 3) : [];
    const cards = normalized.map(item => `
      <article class="style-ref-card">
        <img src="${esc(item.url)}" alt="风格参考图 ${esc(item.index)}">
        <div class="style-ref-card-overlay"><button class="style-ref-open" type="button" data-url="${esc(item.url)}" aria-label="预览大图">⌕</button>${deletable ? `<button class="style-ref-delete-one" type="button" data-index="${esc(item.index)}" aria-label="删除参考图">⌫</button>` : ''}</div>
      </article>`);
    for (let index = cards.length; index < 3; index += 1) cards.push(`<article class="style-ref-card"><div class="style-ref-empty-slot">${projectCanvasLabel()} 效果预览<br>等待生成</div></article>`);
    return cards.join('');
  }

  function bindPreviewActions(container, deletable) {
    container.querySelectorAll('.style-ref-open').forEach(button => button.addEventListener('click', () => window.open(button.dataset.url, '_blank', 'noopener')));
    if (deletable) container.querySelectorAll('.style-ref-delete-one').forEach(button => button.addEventListener('click', () => deleteReference(Number(button.dataset.index)).catch(showError)));
  }

  function draftKey() {
    return STATE.activeTab === 'template' ? `template:${STATE.selectedTemplateId}` : STATE.activeTab;
  }

  function clearDrafts() {
    for (const draft of STATE.drafts.values()) {
      for (const image of draft.images) if (image.file) URL.revokeObjectURL(image.url);
    }
    STATE.drafts.clear();
  }

  function stageFiles(files, style = null) {
    const key = draftKey();
    for (const image of STATE.drafts.get(key)?.images || []) if (image.file) URL.revokeObjectURL(image.url);
    STATE.drafts.set(key, {
      style,
      images: files.map((file, i) => ({file, index: i + 1, url: URL.createObjectURL(file)})),
    });
    renderCurrentReferences();
    renderTemplateOutput();
  }

  function renderCurrentReferences() {
    ['style-ref-list', 'style-reverse-output-preview'].forEach(id => {
      const container = document.getElementById(id);
      if (!container) return;
      const key = id === 'style-ref-list' ? 'manual' : 'reverse';
      const images = STATE.drafts.get(key)?.images || STATE.references.images;
      container.innerHTML = referenceCardsHtml(images, true);
      bindPreviewActions(container, true);
    });
  }

  function currentTemplateDetail() {
    if (STATE.selectedTemplateId === 'current') return { style: STATE.style, references: STATE.references };
    return STATE.templateDetails.get(STATE.selectedTemplateId) || { style: {}, references: { images: [] } };
  }

  function renderTemplateOutput() {
    const detail = currentTemplateDetail();
    const textarea = document.getElementById('style-template-system-content');
    if (textarea) textarea.value = detail.style?.system_content || '';
    const preview = document.getElementById('style-template-preview');
    if (preview) {
      const draft = STATE.drafts.get(`template:${STATE.selectedTemplateId}`);
      preview.innerHTML = referenceCardsHtml(draft?.images || detail.references?.images || [], false);
      bindPreviewActions(preview, false);
    }
  }

  function renderTemplates() {
    const catalog = document.getElementById('style-template-catalog');
    const select = document.getElementById('style-panel-template-select');
    if (!catalog || !select) return;
    const entries = [{ id: 'current', name: STATE.style?.style_name || '当前图片风格', reference_count: (STATE.references?.images || []).length }, ...STATE.templates];
    select.innerHTML = entries.map(item => `<option value="${esc(item.id)}">${esc(item.name)}</option>`).join('');
    select.value = STATE.selectedTemplateId;
    catalog.innerHTML = entries.map(item => {
      const detail = item.id === 'current' ? { references: STATE.references } : STATE.templateDetails.get(item.id);
      const image = detail?.references?.images?.[0];
      const thumb = image ? `<img src="${esc(image.url)}" alt="${esc(item.name)} 模板缩略图">` : `<span class="style-template-thumb-placeholder">${projectCanvasLabel()}<br>风格模板</span>`;
      const count = detail?.references?.images?.length ?? item.reference_count ?? 0;
      const lock = item.built_in ? '<span class="style-template-lock">系统锁定</span>' : '';
      return `<article class="style-template-card ${item.id === STATE.selectedTemplateId ? 'active' : ''}" data-template-id="${esc(item.id)}"><span class="style-template-thumb">${thumb}</span><span><span class="style-template-name" title="${esc(item.name)}">${esc(item.name)}</span>${lock}<span class="style-template-meta">风格指引 + ${count} 张参考图</span></span><span class="style-template-check" aria-hidden="true">✓</span>${item.id !== 'current' && !item.built_in ? `<button class="style-template-delete" type="button" aria-label="删除模板 ${esc(item.name)}">删除</button>` : ''}</article>`;
    }).join('');
    catalog.querySelectorAll('.style-template-card').forEach(card => {
      // This card is the only picker. The hidden select mirrors its value.
      const choice = card.querySelector('.style-template-name');
      choice.tabIndex = 0;
      choice.setAttribute('role', 'button');
      choice.setAttribute('aria-pressed', String(card.classList.contains('active')));
      choice.addEventListener('keydown', event => {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        event.preventDefault();
        choice.click();
      });
      card.addEventListener('click', event => {
        if (event.target.closest('.style-template-delete')) return;
        const restoreFocus = document.activeElement === choice;
        STATE.selectedTemplateId = card.dataset.templateId;
        renderTemplates();
        if (restoreFocus) catalog.querySelector('.style-template-card.active .style-template-name')?.focus({preventScroll: true});
      });
    });
    catalog.querySelectorAll('.style-template-delete').forEach(button => button.addEventListener('click', event => {
      event.stopPropagation();
      deleteSelectedTemplate(button.closest('.style-template-card').dataset.templateId).catch(showError);
    }));
    renderTemplateOutput();
  }

  async function loadSystemContent() {
    const projectId = activeProjectId();
    if (!projectId) return;
    const result = await apiGet(step3ImageStyleUrl(projectId));
    if (!result.style) throw new Error('图片风格读取失败');
    STATE.style = result.style || {};
    STATE.revision = result.style_revision || null;
    const input = document.getElementById('style-panel-system-content');
    if (input) input.value = STATE.style.system_content || '';
    const reverse = document.getElementById('style-panel-reverse-result');
    if (reverse) reverse.value = STATE.style.system_content || '';
  }

  async function loadReferences() {
    const projectId = activeProjectId();
    if (!projectId) return;
    const result = await apiGet(step3ImageStyleUrl(projectId, '/reference-images'));
    if (!result.references) throw new Error('参考图读取失败');
    STATE.references = result.references || { images: [] };
    STATE.referenceRevision = result.style_revision || null;
    renderCurrentReferences();
  }

  async function loadTemplates(preferredId) {
    const result = await apiGet('/api/image-style/project-templates');
    if (!Array.isArray(result.templates)) throw new Error('模板读取失败');
    STATE.templates = result.templates || [];
    STATE.templateDetails = new Map();
    await Promise.all(STATE.templates.map(async item => {
      try {
        const detail = await apiGet(`/api/image-style/project-templates/${encodeURIComponent(item.id)}`);
        STATE.templateDetails.set(String(item.id), detail);
      } catch (error) {
        if (error === stale) throw error;
        console.warn('图片风格模板详情加载失败', item.id, error);
      }
    }));
    const builtInDefault = STATE.templates.find(item => item.built_in && String(item.id) === 'handdrawn')
      || STATE.templates.find(item => item.built_in);
    STATE.selectedTemplateId = builtInDefault ? String(builtInDefault.id) : 'current';
    if (preferredId === 'current' || STATE.templateDetails.has(String(preferredId))) {
      STATE.selectedTemplateId = String(preferredId);
    }
    renderTemplates();
  }

  function selectedDesign() {
    const draft = STATE.drafts.get(draftKey());
    let style = STATE.style;
    let images = STATE.references.images;
    if (STATE.activeTab === 'template') {
      const selected = currentTemplateDetail();
      style = selected.style;
      images = selected.references?.images || [];
    } else if (STATE.activeTab === 'manual') {
      const systemContent = document.getElementById('style-panel-system-content').value.trim();
      if (systemContent !== (STATE.style.system_content || '').trim()) {
        style = {
          ...STATE.style, source: 'manual_system_content',
          style_name: document.getElementById('style-panel-template-name').value.trim() || STATE.style.style_name || '手动 System Content',
          system_content: systemContent,
        };
      }
    } else if (draft?.style) {
      style = draft.style;
    }
    return {style, images: draft?.images || images, draft};
  }

  async function regenerateReferences(button) {
    const projectId = activeProjectId();
    const session = editableEarlyDialog(ensureModal());
    if (!projectId || !session || needsReverseRun()) return;
    const {style} = selectedDesign();
    if (!style?.system_content?.trim()) throw new Error('请先选择或填写图片风格。');
    const original = button.textContent;
    session.busy(true);
    button.textContent = '生成中...';
    try {
      const result = await apiPost(step3ImageStyleUrl(projectId, '/reference-images/generate'),
        {count: 3, preview_only: true, style});
      if (!result.preview_only || !result.references?.images?.length) throw new Error('预览图生成失败，请重试。');
      const files = result.references.images.map(item => {
        const bytes = Uint8Array.from(atob(item.png_base64), ch => ch.charCodeAt(0));
        return new File([bytes], `预览图-${item.index}.png`, {type: 'image/png'});
      });
      stageFiles(files, style);
      toast(`已生成 ${files.length} 张预览图，应用后生效。`);
    } finally {
      session.busy(false);
      if (session.current()) button.textContent = original;
    }
  }

  async function uploadManualReferences() {
    const input = document.getElementById('style-panel-upload-files');
    const files = Array.from(input.files || []);
    input.value = '';
    if (!editableEarlyDialog(ensureModal()) || !files.length || STATE.activeTab !== 'manual') return;
    if (files.length > 3) throw new Error('最多只能上传 3 张参考图。');
    if (files.some(file => !file.type.startsWith('image/') || !file.size || file.size > 12 * 1024 * 1024)) {
      throw new Error('请选择有效的图片，每张不超过 12 MB。');
    }
    stageFiles(files);
    toast(`已选择 ${files.length} 张参考图，应用后生效。`);
  }

  function renderInlineReversePreview() {
    const input = document.getElementById('style-panel-reverse-files');
    const preview = document.getElementById('style-panel-reverse-preview');
    if (!input || !preview) return;
    Array.from(preview.querySelectorAll('img[data-object-url]')).forEach(img => URL.revokeObjectURL(img.dataset.objectUrl));
    const files = Array.from(input.files || []);
    if (files.length > 3) {
      input.value = '';
      toast('最多只能上传 3 张参考图，请重新选择。', 4500);
    }
    const selected = Array.from(input.files || []);
    const cards = selected.map(file => {
      const url = URL.createObjectURL(file);
      return `<article class="style-reverse-input-card"><img src="${esc(url)}" data-object-url="${esc(url)}" alt="${esc(file.name)}"></article>`;
    });
    const count = document.getElementById('style-reverse-file-count');
    if (count) count.textContent = `${selected.length} / 3`;
    if (cards.length < 3) cards.push('<label class="style-reverse-upload-empty" for="style-panel-reverse-files"><span aria-hidden="true">＋</span>上传参考图</label>');
    while (cards.length < 3) cards.push(`<article class="style-ref-card"><div class="style-ref-empty-slot">${projectCanvasLabel()} 参考图位置</div></article>`);
    preview.innerHTML = cards.join('');
    if (cards.length === selected.length) {
      const replace = document.createElement('label');
      replace.className = 'style-ref-upload-button';
      replace.htmlFor = input.id;
      replace.textContent = '重新选择';
      preview.append(replace);
    }
  }

  async function runInlineReverse(button) {
    const projectId = activeProjectId();
    const input = document.getElementById('style-panel-reverse-files');
    const files = Array.from(input?.files || []);
    if (!projectId) throw new Error('当前没有可识别的项目。');
    if (!files.length) throw new Error('请先上传 1-3 张示例图。');
    if (files.length > 3) throw new Error('最多只能上传 3 张示例图。');
    const form = new FormData();
    files.forEach(file => form.append('files', file));
    form.append('requirement', document.getElementById('style-panel-reverse-requirement')?.value || '');
    form.append('apply', 'false');
    const session = editableEarlyDialog(ensureModal());
    if (!session) return;
    session.busy(true);
    const original = button?.textContent || '反推 System Content';
    if (button) { button.disabled = true; button.textContent = '反推中...'; }
    try {
      const result = await apiPostForm(step3ImageStyleUrl(projectId, '/reverse'), form);
      if (!result.style?.system_content?.trim()) throw new Error('未能反推出图片风格，请重新选择参考图。');
      document.getElementById('style-panel-reverse-result').value = result.style.system_content;
      stageFiles(files, result.style);
      STATE.reverseNeedsRun = false;
      const warnings = Array.isArray(result.style.warnings) ? result.style.warnings.filter(Boolean) : [];
      toast(warnings.length ? `请先核对：${warnings.join('；')}` : '已生成反推结果，应用后生效。', 4500);
      return result;
    } finally {
      session.busy(false);
      if (session.current() && button) { button.disabled = false; button.textContent = original; }
    }
  }

  async function publishDesign(projectId) {
    const {style, images, draft} = selectedDesign();
    if (STATE.revision !== STATE.referenceRevision) throw new Error('风格已变更，请重新打开并核对。');
    if (STATE.activeTab === 'template' && !draft) {
      if (STATE.selectedTemplateId === 'current') return;
      const version = STATE.revision ? `?expected_style_revision=${encodeURIComponent(STATE.revision)}` : '';
      return apiPost(step3ImageStyleUrl(projectId, `/templates/${encodeURIComponent(STATE.selectedTemplateId)}/apply${version}`), {});
    }
    const hasStyle = Boolean(style?.system_content?.trim());
    if (!hasStyle && (STATE.style.system_content || !draft)) {
      throw new Error('请先填写图片生成 System Content。');
    }
    if (draft && images.some(item => item.file)) {
      const form = new FormData();
      if (hasStyle) form.append('style_json', JSON.stringify(style));
      if (STATE.revision) form.append('expected_style_revision', STATE.revision);
      for (const image of images) form.append('files', image.file);
      return apiPostForm(step3ImageStyleUrl(projectId, '/reference-images'), form);
    }
    if (!draft && style === STATE.style) return;
    return apiPut(step3ImageStyleUrl(projectId), {
      ...(hasStyle ? {style} : {}),
      expected_style_revision: STATE.revision,
      ...(draft ? {retain_reference_indices: images.map(image => image.index)} : {}),
    });
  }

  function needsReverseRun() {
    if (STATE.activeTab !== 'reverse' || !STATE.reverseNeedsRun) return false;
    toast('参考图或补充要求已更改，请先重新反推，再使用新风格。', 4500);
    document.getElementById('btn-style-panel-reverse-run')?.focus();
    return true;
  }

  async function saveNamedTemplate() {
    const session = editableEarlyDialog(ensureModal());
    if (!session || needsReverseRun()) return;
    const projectId = activeProjectId();
    if (!projectId) throw new Error('当前没有可识别的项目。');
    const field = STATE.activeTab === 'manual' ? document.getElementById('style-panel-template-name') : null;
    const {style, images} = selectedDesign();
    if (!images.length) throw new Error('请先生成或上传至少 1 张效果预览，再保存模板。');
    if (!style?.system_content?.trim()) throw new Error('请先填写图片生成 System Content。');
    let name = String(field?.value || '').trim();
    if (!name) name = String(await window.requestTextInput('保存图片风格模板', '模板名称', style.style_name || '') || '').trim();
    if (!name || !session.current()) return;
    // Saving a template is not applying it. Use the independent library endpoint.
    session.busy(true);
    try {
      const form = new FormData();
      form.append('name', name);
      form.append('system_content', style.system_content);
      form.append('style_summary', String(style.style_summary || '').slice(0, 500));
      for (const image of images) {
        if (image.file) form.append('files', image.file);
        else {
          if (!String(image.url).startsWith('/api/')) throw new Error('参考图链接无效，请重新选择。');
          const blob = await scoped(() => window.API.getBinary(image.url));
          form.append('files', blob, `参考图-${image.index}.png`);
        }
      }
      const result = await apiPostForm('/api/image-style/project-templates/with-references', form);
      if (field) field.value = '';
      await loadTemplates(result.template?.id || 'current');
      toast('模板已保存。项目风格未改变。', 4000);
    } finally {
      session.busy(false);
    }
  }

  async function deleteSelectedTemplate(id = STATE.selectedTemplateId) {
    if (!id || id === 'current') throw new Error('请选择一个已保存模板。');
    const session = editableEarlyDialog(ensureModal());
    if (!session || !await window.confirmAction('删除图片风格模板', '确定删除所选图片风格模板？删除后该模板无法恢复，当前项目已应用的风格保持不变。', { danger: true })) return;
    if (!session.current()) return;
    const result = await apiDelete(`/api/image-style/project-templates/${encodeURIComponent(id)}`);
    STATE.templates = result.templates || [];
    STATE.selectedTemplateId = 'current';
    await loadTemplates('current');
    toast('图片风格模板已删除。', 3500);
  }

  async function deleteReference(index) {
    const session = editableEarlyDialog(ensureModal());
    if (!session || !await window.confirmAction('移除参考图', '应用后将不再使用这张参考图，取消设置可恢复。',
      {confirm: '移除', danger: true}) || !session.current()) return;
    const {draft, images} = selectedDesign();
    const removed = images.find(item => item.index === index);
    if (removed?.file) URL.revokeObjectURL(removed.url);
    STATE.drafts.set(draftKey(), {...draft, images: images.filter(item => item.index !== index)});
    renderCurrentReferences();
  }

  async function deleteAllReferences() {
    if (editableEarlyDialog(ensureModal())) stageFiles([], selectedDesign().style);
  }

  async function refreshPrompts() {
    if (typeof window.refreshStep3Prompts === 'function') await window.refreshStep3Prompts({ updateOpenEditor: true });
  }

  async function applyCurrentMode(button) {
    const session = editableEarlyDialog(ensureModal());
    if (!session || needsReverseRun()) return;
    session.busy(true);
    const original = button?.textContent || '应用到本次生成';
    if (button) { button.disabled = true; button.textContent = '应用中...'; }
    try {
      await publishDesign(activeProjectId());
      if (!session.current()) return;
      closeManager();
      try {
        await refreshPrompts();
      } catch {
        toast('风格已保存，页面提示词尚未刷新。请重新打开图片生成页。', 6000);
        return;
      }
      toast('图片风格已应用到本次生成。', 3500);
    } finally {
      session.busy(false);
      if (session.current() && button) button.textContent = original;
    }
  }

  async function openManager() {
    const projectId = activeProjectId();
    if (!projectId) throw new Error('请先进入项目工作区。');
    const modal = ensureModal();
    clearDrafts();
    for (const id of ['btn-style-template-generate', 'btn-style-ref-regenerate', 'btn-style-reverse-generate']) {
      modal.querySelector('#' + id).textContent = '生成 3 张预览图';
    }
    const session = beginEarlyDialog(modal, '.style-ref-workbench',
      '.style-ref-tab, #btn-style-panel-template-save, #btn-style-panel-reference-prompt, #btn-style-apply', openManager);
    modal.querySelector('#btn-style-apply').textContent = '应用到本次生成';
    const reverse = modal.querySelector('#btn-style-panel-reverse-run');
    reverse.textContent = '反推 System Content';
    reverse.disabled = false;
    modal.querySelectorAll('[data-style-canvas]').forEach(node => { node.textContent = projectCanvasLabel(); });
    for (const id of ['style-panel-template-name', 'style-panel-reverse-files', 'style-panel-upload-files', 'style-panel-reverse-requirement']) {
      modal.querySelector('#' + id).value = '';
    }
    renderInlineReversePreview();
    STATE.reverseNeedsRun = false;
    try {
      await Promise.all([loadSystemContent(), loadReferences()]);
      if (!session.current()) return;
      if (STATE.revision !== STATE.referenceRevision) throw new Error('图片风格已变更');
      await loadTemplates(STATE.style.system_content || STATE.references.images.length ? 'current' : undefined);
      if (!session.current()) return;
      setActiveTab(STATE.activeTab);
      session.ready();
    } catch {
      session.failed();
    }
  }

  function closeManager() {
    const modal = document.getElementById('modal-style-reference-manager');
    clearDrafts();
    if (modal) {
      modal.querySelector('#style-panel-reverse-files').value = '';
      renderInlineReversePreview();
      modal.style.display = 'none';
    }
  }

  let booted = false;
  function boot() {
    if (booted) return;
    booted = true;
    ensureModal();
    bindWorkspaceLifecycle();
    ensureStep3EntryButton();
  }

  document.addEventListener('DOMContentLoaded', boot);
  if (document.readyState !== 'loading') boot();
})();
