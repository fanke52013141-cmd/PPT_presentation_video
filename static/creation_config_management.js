// Reusable creation-package and model-connection management.
// Connection records contain only safe metadata. Credentials are submitted to
// the server-side credential boundary and are never rendered back into the UI.

(function () {
  'use strict';

  const state = {
    packages: [],
    connections: [],
    credentials: [],
    styleTemplates: [],
    styleTemplateDetails: new Map(),
    defaultPayload: {},
    defaultPackageId: null,
    defaultPackageVersion: null,
    currentAccountId: null,
    accountRevision: 0,
    loading: false,
    editingPackageId: null,
    editingPackageHash: null,
    editingProjectId: null,
    loadingPackage: null,
    workspaceEntry: 0,
    editingVersion: null,
    editingConnectionId: null,
    activeModelKind: 'text',
    editorDraftRevision: 0,
    editorCleanRevision: 0,
    boundEditorLoad: null,
    refreshPromise: null,
    editorLoadSequence: 0,
    loadedConfigJson: null,
    pendingEditorDefaultsRevision: null,
  };

  const PROMPT_MODULES = [
    ['article_generation', '内容创作'],
    ['storyboard', '演讲稿'],
    ['visualization', '可视化'],
    ['image_generation', '生图'],
    ['ai_mask', 'AI Mask · 候选匹配'],
    ['narration_annotation', '旁白 AI 标注'],
    ['annotation_planning', '勾画重点识别'],
  ];
  // Only these generators consume a configurable example. Imported fields for
  // other engines are preserved verbatim instead of offering no-op controls.
  const EXAMPLE_MODULES = new Set(['storyboard', 'visualization', 'narration_annotation']);
  const STEP2_ALIASES = { storyboard: 'script', visualization: 'visual' };
  const MODEL_BINDING_GROUPS = [
    ['text', '文本模型', 'text'],
    ['image', '图片模型', 'image'],
    ['tts', '语音模型', 'tts'],
  ];
  const TEXT_BINDING_KEYS = [
    'article_generation', 'storyboard', 'visualization', 'ai_mask', 'narration_annotation', 'annotation_planning',
  ];
  const DEFAULT_SUBTITLE = {
    enabled: false,
    font_key: 'lxgw_marker_gothic',
    font_size: 40,
    font_weight: 400,
    bottom: 0,
    horizontal_margin: 110,
    color: '#000000',
    highlight_color: '#000000',
    paging_window_ms: 1300,
    token_highlight: true,
    max_lines: 1,
    line_height: 1.4,
  };
  // Mirrors visual_settings_service.OPEN_SOURCE_CHINESE_FONTS so the creation
  // package preview resolves font keys without a project context.
  const SUBTITLE_FONT_FAMILIES = {
    noto_sans_sc: 'Noto Sans SC',
    noto_serif_sc: 'Noto Serif SC',
    ma_shan_zheng: 'Ma Shan Zheng',
    zcool_xiaowei: 'ZCOOL XiaoWei',
    zcool_qingke: 'ZCOOL QingKe HuangYou',
    zcool_kuaile: 'ZCOOL KuaiLe',
    long_cang: 'Long Cang',
    liu_jian_mao_cao: 'Liu Jian Mao Cao',
    zhi_mang_xing: 'Zhi Mang Xing',
    lxgw_marker_gothic: 'LXGW Marker Gothic',
    lxgw_wenkai_tc: 'LXGW WenKai TC',
    noto_sans_tc: 'Noto Sans TC',
    noto_serif_tc: 'Noto Serif TC',
    lxgw_wenkai: 'LXGW WenKai',
  };
  const SUBTITLE_PREVIEW_SAMPLE = '这是一段视频字幕效果预览';

  function element(id) {
    return document.getElementById(id);
  }

  function toast(message) {
    if (typeof window.showToast === 'function') window.showToast(message);
  }

  function requestError(message, error) {
    const detail = error && error.message ? `：${error.message}` : '';
    toast(`${message}${detail}`);
  }

  function clearValidation(modal) {
    modal?.querySelectorAll('[data-error-id]').forEach(field => window.clearFieldError(field));
    modal?.querySelectorAll('.inline-validation-notice').forEach(notice => { notice.hidden = true; });
  }

  // Saving a model, a style, or a package can take multiple requests. Lock the
  // whole editor, not only the clicked button: a sibling action could otherwise
  // submit the same draft again, or replace its file input before upload.
  function lockEditor(submit, busyText = '保存中…') {
    const modal = submit.closest('.modal-overlay');
    const form = modal.querySelector('.creation-config-management-body, .creation-config-style-body, .config-editor-scroll');
    const actions = [...modal.querySelectorAll('button:enabled')].filter(button => !form.contains(button));
    const label = submit.textContent;
    const hadFocus = document.activeElement === submit;
    modal.setAttribute('aria-busy', 'true');
    form.inert = true;
    actions.forEach(button => { button.disabled = true; });
    submit.textContent = busyText;
    return () => {
      modal.removeAttribute('aria-busy');
      form.inert = false;
      actions.forEach(button => { button.disabled = false; });
      if (submit.textContent === busyText) submit.textContent = label;
      if (modal.id === 'modal-creation-config-management') updateProjectBindingUI();
      if (hadFocus && modal.getClientRects().length) submit.focus({ preventScroll: true });
    };
  }

  function connectionRevision(connection) {
    return connection && typeof connection.revision === 'object'
      ? connection.revision
      : {};
  }

  function button(label, className, onClick) {
    const control = document.createElement('button');
    control.type = 'button';
    control.className = className || 'secondary';
    control.textContent = label;
    control.style.marginTop = '0.65rem';
    control.addEventListener('click', onClick);
    return control;
  }

  const CARD_ACTION_ICONS = {
    edit: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M17 3a2.8 2.8 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3z"></path></svg>',
    copy: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>',
    delete: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 6h18"></path><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"></path><path d="M10 11v6"></path><path d="M14 11v6"></path></svg>'
  };

  function iconActionButton(kind, label, tone, onClick) {
    const control = document.createElement('button');
    control.type = 'button';
    control.className = 'cc-icon-action ' + (tone || '');
    control.title = label;
    control.setAttribute('aria-label', label);
    control.innerHTML = CARD_ACTION_ICONS[kind] || '';
    control.addEventListener('click', onClick);
    return control;
  }

  function objectValue(value) {
    return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
  }

  function clonePayload(value) {
    return JSON.parse(JSON.stringify(objectValue(value)));
  }

  function setStringField(id, value) {
    const field = element(id);
    if (field) field.value = typeof value === 'string' ? value : '';
  }

  function buildStructuredEditor() {
    const promptTarget = element('creation-config-prompt-fields');
    const bindingTarget = element('creation-config-model-binding-fields');
    if (!promptTarget || !bindingTarget || promptTarget.childElementCount || bindingTarget.childElementCount) return;

    PROMPT_MODULES.forEach(([key, label]) => {
      const section = document.createElement('section');
      section.className = 'creation-config-prompt-card';
      section.dataset.creationPromptModule = key;
      const headingRow = document.createElement('div');
      headingRow.className = 'creation-config-prompt-heading';
      const title = document.createElement('strong');
      title.textContent = label;
      const restore = document.createElement('button');
      restore.type = 'button';
      restore.className = 'secondary creation-config-restore-prompt';
      restore.textContent = '恢复默认';
      restore.title = `将${label}的提示词恢复为系统默认值`;
      restore.addEventListener('click', () => restorePromptModule(key, label));
      const actions = document.createElement('div');
      actions.className = 'home-prompt-heading-actions';
      const expand = document.createElement('button');
      expand.type = 'button';
      expand.className = 'secondary home-prompt-expand';
      expand.textContent = '展开编辑';
      expand.setAttribute('aria-expanded', 'false');
      expand.setAttribute('aria-label', `展开编辑${label}的提示词`);
      const controls = [`creation-config-prompt-${key}-system-content`];
      if (EXAMPLE_MODULES.has(key)) controls.push(`creation-config-prompt-${key}-output-example`);
      expand.setAttribute('aria-controls', controls.join(' '));
      expand.addEventListener('click', () => {
        const open = section.classList.toggle('home-prompt-expanded');
        expand.textContent = open ? '收起编辑' : '展开编辑';
        expand.setAttribute('aria-expanded', String(open));
        expand.setAttribute('aria-label', `${open ? '收起' : '展开'}编辑${label}的提示词`);
      });
      actions.append(expand, restore);
      headingRow.append(title, actions);
      const systemLabel = document.createElement('label');
      systemLabel.textContent = key === 'image_generation' ? '创作指引' : '系统提示词';
      const system = document.createElement('textarea');
      system.id = `creation-config-prompt-${key}-system-content`;
      system.rows = 4;
      system.placeholder = '留空沿用已有设置';
      system.spellcheck = false;
      systemLabel.append(system);
      section.append(headingRow, systemLabel);
      if (EXAMPLE_MODULES.has(key)) {
        const exampleLabel = document.createElement('label');
        exampleLabel.textContent = '输出示例（JSON，可选）';
        const example = document.createElement('textarea');
        example.id = `creation-config-prompt-${key}-output-example`;
        example.rows = 3;
        example.spellcheck = false;
        exampleLabel.append(example);
        section.append(exampleLabel);
      }
      promptTarget.append(section);
    });

    MODEL_BINDING_GROUPS.forEach(([key, label, kind]) => {
      const labelNode = document.createElement('label');
      labelNode.className = 'creation-config-binding-field';
      const title = document.createElement('span');
      title.textContent = label;
      const select = document.createElement('select');
      select.id = `creation-config-binding-${key}`;
      select.dataset.kind = kind;
      select.dataset.binding = key;
      labelNode.append(title, select);
      bindingTarget.append(labelNode);
    });
    const note = document.createElement('div');
    note.id = 'creation-config-bindings-empty';
    note.className = 'home-model-binding-note';
    note.hidden = true;
    const text = document.createElement('span');
    text.dataset.missingModelKinds = '';
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'secondary';
    open.textContent = '打开模型设置';
    open.addEventListener('click', () => {
      state.creationConfigBindingTrigger = open;
      state.pendingEditorDefaultsRevision = null;
      const config = element('modal-creation-config-management');
      if (config) config.style.display = 'none';
      openModelManagement();
    });
    note.append(text, open);
    const current = document.createElement('div');
    current.id = 'creation-config-project-models';
    current.className = 'home-model-binding-note';
    current.hidden = true;
    current.setAttribute('role', 'status');
    bindingTarget.after(current, note);
  }

  function renderConnectionSelectors() {
    const missingKinds = [];
    MODEL_BINDING_GROUPS.forEach(([key, label, kind]) => {
      const select = element(`creation-config-binding-${key}`);
      if (!select) return;
      const selected = select.value;
      const empty = document.createElement('option');
      empty.value = '';
      empty.textContent = '不绑定连接';
      select.replaceChildren(empty);
      state.connections
        .filter(connection => connection.kind === kind && connection.state === 'active')
        .forEach(connection => {
          if (!connection.id) return;
          const option = document.createElement('option');
          option.value = connection.id;
          // The selector is a business choice, not a diagnostic screen.  A
          // connection's display name is enough here; provider/model/version
          // remain available in its editor and must not crowd the selection.
          option.textContent = connection.name || '未命名连接';
          select.append(option);
        });
      if ([...select.options].some(option => option.value === selected)) select.value = selected;
      if (select.options.length <= 1) missingKinds.push(label.replace('模型', ''));
    });
    renderProjectModels();
    const note = element('creation-config-bindings-empty');
    if (note) {
      note.hidden = !missingKinds.length;
      const text = note.querySelector('[data-missing-model-kinds]');
      if (text) text.textContent = missingKinds.length ? `暂无可用的${missingKinds.join('、')}模型` : '';
    }
  }

  function connectionValue(reference) {
    if (!reference || typeof reference !== 'object') return '';
    return typeof reference.connection_id === 'string' ? reference.connection_id : '';
  }

  function setBindingValue(key, reference) {
    const select = element(`creation-config-binding-${key}`);
    if (!select) return;
    const value = connectionValue(reference);
    if (value && ![...select.options].some(option => option.value === value)) {
      const historical = document.createElement('option');
      historical.value = value;
      historical.textContent = `当前未启用 · ${value}`;
      select.append(historical);
    }
    select.value = value;
  }

  function currentReferencePolicy() {
    return document.querySelector('input[name="creation-config-reference-policy"]:checked')?.value || 'preferred';
  }

  function updateImageStyleSummary() {
    const minimum = element('creation-config-image-style-minimum');
    if (minimum) minimum.disabled = currentReferencePolicy() !== 'required';
  }

  function updateSubtitleControls() {
    const enabled = !!element('creation-config-subtitle-enabled')?.checked;
    const section = document.querySelector('.creation-config-subtitle-option');
    if (!section) return;
    section.hidden = !enabled;
    section.querySelectorAll('select, input').forEach(control => {
      control.disabled = !enabled;
    });
    requestAnimationFrame(updateCreationConfigSubtitlePreview);
  }

  // Live preview for the creation-package subtitle style: renders the chosen
  // font, size, weight, colors, position, and token-highlight effect on a
  // stage with a design inset so the style is visible before saving.
  function updateCreationConfigSubtitlePreview() {
    const stage = document.querySelector('.creation-config-subtitle-preview-stage');
    const text = element('creation-config-subtitle-preview-text');
    if (!stage || !text) return;
    const subtitle = subtitleFromForm();
    const fontKey = subtitle.font_key || DEFAULT_SUBTITLE.font_key;
    const family = SUBTITLE_FONT_FAMILIES[fontKey] || SUBTITLE_FONT_FAMILIES[DEFAULT_SUBTITLE.font_key];
    const fontSize = Number(subtitle.font_size) || DEFAULT_SUBTITLE.font_size;
    const fontWeight = Number(subtitle.font_weight) || DEFAULT_SUBTITLE.font_weight;
    const bottom = Number(subtitle.bottom) || 0;
    const margin = Number(subtitle.horizontal_margin) || DEFAULT_SUBTITLE.horizontal_margin;
    const maxLines = Math.min(3, Math.max(1, Number(subtitle.max_lines) || 1));
    const lineHeight = Number(subtitle.line_height) || DEFAULT_SUBTITLE.line_height;
    const scale = Math.max(0.2, stage.clientWidth / 1920);
    text.style.fontFamily = `"${family}", "Noto Sans SC", "Microsoft YaHei", sans-serif`;
    text.style.fontSize = `${fontSize * scale}px`;
    text.style.fontWeight = String(fontWeight);
    text.style.bottom = `calc(var(--config-subtitle-preview-inset) + ${bottom * scale}px)`;
    text.style.left = `${margin * scale}px`;
    text.style.right = `${margin * scale}px`;
    text.style.lineHeight = String(lineHeight);
    text.style.WebkitLineClamp = String(maxLines);
    // Token-highlight demo: the played portion uses the highlight color and
    // the remaining characters keep the base subtitle color.
    if (subtitle.token_highlight !== false) {
      const splitAt = Math.max(1, Math.floor(SUBTITLE_PREVIEW_SAMPLE.length / 3));
      const highlighted = document.createElement('span');
      const pending = document.createElement('span');
      highlighted.textContent = SUBTITLE_PREVIEW_SAMPLE.slice(0, splitAt);
      highlighted.style.color = subtitle.highlight_color || DEFAULT_SUBTITLE.highlight_color;
      pending.textContent = SUBTITLE_PREVIEW_SAMPLE.slice(splitAt);
      pending.style.color = subtitle.color || DEFAULT_SUBTITLE.color;
      text.replaceChildren(highlighted, pending);
    } else {
      text.replaceChildren(document.createTextNode(SUBTITLE_PREVIEW_SAMPLE));
      text.style.color = subtitle.color || DEFAULT_SUBTITLE.color;
    }
  }

  function automationModeFromForm() {
    return document.querySelector('input[name="creation-config-automation-mode"]:checked')?.value === 'auto'
      ? 'auto'
      : 'manual';
  }

  function narrationAnnotationFromForm() {
    return document.querySelector('input[name="creation-config-narration-annotation"]:checked')?.value === 'true';
  }

  function maskAnnotationFromForm() {
    return document.querySelector('input[name="creation-config-mask-annotation"]:checked')?.value === 'true';
  }

  function annotationAnnotationFromForm() {
    return document.querySelector('input[name="creation-config-annotation-annotation"]:checked')?.value === 'true';
  }

  function annotationReviewPolicyFromForm() {
    const val = element('creation-config-annotation-review-policy')?.value;
    return val === 'confirm_clean_skip_review' ? 'confirm_clean_skip_review' : 'pause_on_review';
  }

  function digitalHumanGenerationFromForm() {
    return document.querySelector('input[name="creation-config-digital-human-generation"]:checked')?.value === 'true';
  }

  function updateAutomationControls() {
    const automatic = automationModeFromForm() === 'auto';
    const section = document.querySelector('.creation-config-auto-options');
    if (!section) return;
    section.hidden = !automatic;
    section.querySelectorAll('input').forEach(control => {
      control.disabled = !automatic;
    });
  }

  function renderImageStyleSelector() {
    const select = element('creation-config-image-style-template');
    if (!select) return;
    const selected = select.value;
    select.replaceChildren();
    selectableStyleTemplates().forEach(item => {
      if (!item?.id) return;
      const option = document.createElement('option');
      option.value = item.id;
      option.textContent = `${item.built_in ? '系统内置 · ' : ''}${item.name || '未命名风格'}`;
      option.dataset.version = String(item.version || 1);
      select.append(option);
    });
    if ([...select.options].some(option => option.value === selected)) select.value = selected;
    else if (select.options.length) select.selectedIndex = 0;
    updateImageStyleSummary();
    renderImageStyleCards();
  }

  // The legacy hand-drawn preset depends on two bundled references. It is no
  // longer offered in creation packages, so a new package starts with a
  // maintainable built-in style instead.
  function selectableStyleTemplates() {
    return state.styleTemplates.filter(item => item?.id && item.id !== 'handdrawn');
  }

  function renderImageStyleCards() {
    const target = element('creation-config-image-style-cards');
    const select = element('creation-config-image-style-template');
    if (!target || !select) return;
    target.replaceChildren();
    const templates = selectableStyleTemplates();
    const hasSelection = templates.some(item => item?.id === select.value);
    templates.forEach(item => {
      if (!item?.id) return;
      const detail = state.styleTemplateDetails.get(String(item.id));
      const imageInfo = detail?.references?.images?.[0];
      const active = item.id === select.value;
      const wrap = document.createElement('div');
      wrap.className = 'creation-config-image-style-item';
      const card = document.createElement('button');
      card.type = 'button';
      card.className = 'creation-config-image-style-card';
      card.classList.toggle('active', active);
      card.setAttribute('role', 'radio');
      card.setAttribute('aria-checked', String(active));
      card.setAttribute('aria-label', item.name || '未命名风格');
      card.tabIndex = (active || (!hasSelection && !target.childElementCount)) ? 0 : -1;
      card.title = item.summary || item.name || '图片风格';
      const copy = document.createElement('span');
      copy.className = 'creation-config-image-style-copy';
      const name = document.createElement('strong');
      name.textContent = item.name || '未命名风格';
      const pick = () => {
        state.editorDraftRevision += 1;
        updateProjectBindingUI();
        select.value = item.id;
        updateImageStyleSummary();
        syncStructuredFieldsToJson();
        renderImageStyleCards();
        Array.from(target.querySelectorAll('[role="radio"]')).find(option => option.getAttribute('aria-checked') === 'true')?.focus({ preventScroll: true });
      };
      card.addEventListener('click', pick);
      // 内置与自定义风格统一渲染参考图缩略图（2026-10-06 用户裁决：风格资源必须呈现图片）。
      const preview = document.createElement('span');
      preview.className = 'creation-config-image-style-thumb';
      if (imageInfo?.url) {
        const image = document.createElement('img');
        image.src = imageInfo.url;
        image.alt = `${item.name || '图片风格'}参考图`;
        preview.append(image);
        card.append(preview);
      } else {
        preview.textContent = detail ? '暂无参考图' : '预览暂不可用';
        card.append(preview);
      }
      copy.append(name);
      if (active) {
        const chosen = document.createElement('span');
        chosen.className = 'home-image-style-selected';
        chosen.textContent = '已选用';
        chosen.setAttribute('aria-hidden', 'true');
        copy.append(chosen);
      }
      wrap.append(card, copy);
      target.append(wrap);
    });
  }

  function setImageStyleValue(value) {
    const style = objectValue(value);
    const select = element('creation-config-image-style-template');
    let templateId = typeof style.template_id === 'string' ? style.template_id : '';
    if (templateId === 'handdrawn') templateId = '';
    if (select && templateId && ![...select.options].some(option => option.value === templateId)) {
      const historical = document.createElement('option');
      historical.value = templateId;
      historical.dataset.version = String(Number(style.version) || 1);
      historical.textContent = `历史风格资源 · ${templateId}`;
      select.append(historical);
    }
    if (select) {
      select.value = templateId;
      if (!select.value && select.options.length) select.selectedIndex = 0;
    }
    const policy = ['required', 'preferred', 'text_only'].includes(style.reference_policy)
      ? style.reference_policy
      : 'preferred';
    const radio = document.querySelector(`input[name="creation-config-reference-policy"][value="${policy}"]`);
    if (radio) radio.checked = true;
    const minimum = element('creation-config-image-style-minimum');
    if (minimum) minimum.value = String(Math.max(1, Math.min(3, Number(style.minimum_reference_images) || 1)));
    updateImageStyleSummary();
    renderImageStyleCards();
  }

  function createStyleForCreationConfig() {
    const modal = element('modal-creation-config-style');
    if (!modal) return;
    clearValidation(modal);
    element('creation-config-style-name').value = '';
    element('creation-config-style-summary').value = '';
    element('creation-config-style-system-content').value = '';
    const files = element('creation-config-style-reference-files');
    if (files) files.value = '';
    refreshHomeFileStatus(files);
    renderCreationConfigStyleReferencePreview();
    modal.style.display = 'flex';
    window.setTimeout(() => element('creation-config-style-name')?.focus(), 0);
  }

  function closeCreationConfigStyleDialog() {
    const modal = element('modal-creation-config-style');
    if (modal) modal.style.display = 'none';
  }

  function renderCreationConfigStyleReferencePreview() {
    const target = element('creation-config-style-reference-preview');
    const input = element('creation-config-style-reference-files');
    if (!target || !input) return;
    target.replaceChildren();
    const files = Array.from(input.files || []);
    if (!files.length) {
      target.textContent = '未上传参考图';
      return;
    }
    files.slice(0, 3).forEach(file => {
      const preview = document.createElement('img');
      const objectUrl = URL.createObjectURL(file);
      preview.src = objectUrl;
      preview.alt = file.name || '风格参考图预览';
      preview.addEventListener('load', () => URL.revokeObjectURL(objectUrl), { once: true });
      target.append(preview);
    });
  }

  async function submitCreationConfigStyle() {
    if (!window.API) return;
    const name = element('creation-config-style-name')?.value.trim() || '';
    const styleSummary = element('creation-config-style-summary')?.value.trim() || '';
    const systemContent = element('creation-config-style-system-content')?.value.trim() || '';
    const files = Array.from(element('creation-config-style-reference-files')?.files || []);
    if (!name) {
      window.showFieldError(element('creation-config-style-name'), '请输入风格名称');
      return;
    }
    if (!systemContent) {
      window.showFieldError(element('creation-config-style-system-content'), '请输入图片风格提示词');
      return;
    }
    if (files.length > 3) {
      window.showInlineNotice('最多只能上传 3 张参考图，请重新选择。');
      return;
    }
    const submit = element('btn-creation-config-style-submit');
    if (submit.disabled) return;
    const unlock = lockEditor(submit);
    try {
      const form = new FormData();
      form.append('name', name);
      form.append('style_summary', styleSummary);
      form.append('system_content', systemContent);
      files.forEach(file => form.append('files', file));
      const revision = state.accountRevision;
      const response = await window.API.post('/api/image-style/project-templates/with-references', form);
      if (revision !== state.accountRevision) return;
      const template = response?.template;
      if (!template?.id) throw new Error('风格已创建，但没有返回 ID');
      const detail = await window.API.get(`/api/image-style/project-templates/${encodeURIComponent(template.id)}`);
      if (revision !== state.accountRevision) return;
      state.styleTemplates = [...state.styleTemplates, template];
      state.styleTemplateDetails.set(String(template.id), detail);
      renderImageStyleSelector();
      const selector = element('creation-config-image-style-template');
      if (selector) selector.value = template.id;
      updateImageStyleSummary();
      renderImageStyleCards();
      state.editorDraftRevision += 1;
      updateProjectBindingUI();
      syncStructuredFieldsToJson();
      closeCreationConfigStyleDialog();
      toast(files.length ? '新风格及参考图已创建并选用。' : '新风格已创建并选用。');
    } catch (error) {
      requestError('新建风格失败', error);
    } finally {
      unlock();
    }
  }

  function subtitleFromForm(existingValue) {
    const subtitle = { ...DEFAULT_SUBTITLE, ...objectValue(existingValue) };
    subtitle.enabled = !!element('creation-config-subtitle-enabled')?.checked;
    document.querySelectorAll('[data-creation-config-subtitle]').forEach(field => {
      const key = field.dataset.creationConfigSubtitle;
      if (!key) return;
      subtitle[key] = field.type === 'checkbox'
        ? !!field.checked
        : (field.type === 'number' ? Number(field.value) : field.value.trim());
    });
    return subtitle;
  }

  function loadSubtitleIntoForm(value) {
    const subtitle = { ...DEFAULT_SUBTITLE, ...objectValue(value) };
    const subtitleToggle = element('creation-config-subtitle-enabled');
    if (subtitleToggle) subtitleToggle.checked = subtitle.enabled !== false;
    document.querySelectorAll('[data-creation-config-subtitle]').forEach(field => {
      const key = field.dataset.creationConfigSubtitle;
      if (!key) return;
      if (field.type === 'checkbox') field.checked = subtitle[key] !== false;
      else if (subtitle[key] !== undefined && subtitle[key] !== null) field.value = String(subtitle[key]);
    });
    updateSubtitleControls();
  }

  function restorePromptModule(key, label) {
    state.editorDraftRevision += 1;
    updateProjectBindingUI();
    const defaults = objectValue(objectValue(state.defaultPayload).prompts)[key];
    const module = objectValue(defaults);
    setStringField(`creation-config-prompt-${key}-system-content`, module.system_content);
    setStringField(`creation-config-prompt-${key}-output-example`, module.output_example);
    syncStructuredFieldsToJson(key);
    toast(`${label}已恢复默认提示词`);
  }

  function readBindingValue(key) {
    const value = element(`creation-config-binding-${key}`)?.value || '';
    return value ? { connection_id: value } : null;
  }

  function boundedSeedAudioConcurrency(value) {
    if (value === null || value === undefined || String(value).trim() === '') return 5;
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return 5;
    return Math.max(1, Math.min(5, Math.round(numeric)));
  }

  function writeConfigJson(payload) {
    const field = element('creation-config-package-payload');
    if (!field) return;
    field.value = JSON.stringify(payload, null, 2);
    state.loadedConfigJson = field.value;
    window.clearFieldError?.(field);
  }

  function hasPendingConfigJson() {
    const field = element('creation-config-package-payload');
    return field && state.loadedConfigJson !== null && field.value !== state.loadedConfigJson;
  }

  function configJsonError(message) {
    const field = element('creation-config-package-payload');
    const section = field?.closest('details');
    if (section) section.open = true;
    window.showFieldError(field, message);
  }

  function configPayloadForSave() {
    // Raw edits need an explicit load. Never replace malformed or unapplied
    // input with defaults or with an older version of the structured form.
    if (hasPendingConfigJson()) {
      try {
        parseCreationConfigPayload();
        configJsonError('JSON 已修改，请先点击“从 JSON 载入”，核对表单后再保存。');
      } catch (error) {
        configJsonError(error.message);
      }
      return null;
    }
    // Inputs sync as they change. Rebuilding an existing package on rename
    // would discard fields that the compact selectors cannot represent.
    const error = element('creation-config-editing-status');
    if (error?.dataset.configError) throw new Error(error.textContent);
    if (!state.editingPackageId) syncStructuredFieldsToJson();
    return parseCreationConfigPayload();
  }

  function syncStructuredFieldsToJson(changedPrompt, changedBinding) {
    if (hasPendingConfigJson()) return;
    const payload = clonePayload(parseCreationConfigPayload());
    // The UI has one compact text picker; the underlying model can have six
    // different role bindings. Only an explicit picker change may unify them.
    if (changedBinding) {
      const binding = readBindingValue(changedBinding);
      const bindings = objectValue(payload.model_bindings);
      if (changedBinding === 'tts') {
        const tts = objectValue(payload.tts);
        if (binding) tts.connection = binding;
        else delete tts.connection;
        if (Object.keys(tts).length) payload.tts = tts;
        else delete payload.tts;
        delete bindings.tts;
      } else {
        const roles = changedBinding === 'text' ? TEXT_BINDING_KEYS : ['image_generation'];
        roles.forEach(key => {
          if (binding) bindings[key] = binding;
          else delete bindings[key];
        });
      }
      if (Object.keys(bindings).length) payload.model_bindings = bindings;
      else delete payload.model_bindings;
      return writeConfigJson(payload);
    }

    const prompts = objectValue(payload.prompts);
    // Existing packages can contain separate per-stage model bindings and
    // settings not representable by the compact editor. A prompt edit should
    // patch only that module in the current JSON, not round-trip other fields.
    const promptEdit = Boolean(state.editingPackageId && changedPrompt);
    PROMPT_MODULES.forEach(([key]) => {
      if (promptEdit && key !== changedPrompt) return;
      const module = objectValue(prompts[key]);
      const system = element(`creation-config-prompt-${key}-system-content`)?.value.trim() || '';
      const exampleInput = element(`creation-config-prompt-${key}-output-example`);
      const alias = STEP2_ALIASES[key];
      if (system) module.system_content = system;
      else delete module.system_content;
      if (exampleInput) {
        const example = exampleInput.value.trim();
        if (example) module.output_example = example;
        else delete module.output_example;
      }
      // Old imports may contain higher-priority Step 2 field names.
      if (alias) {
        delete module[`${alias}_system`];
        delete module[`${alias}_output_example`];
      }
      if (Object.keys(module).length) prompts[key] = module;
      else delete prompts[key];
    });
    if (Object.keys(prompts).length) payload.prompts = prompts;
    else delete payload.prompts;
    if (promptEdit) return writeConfigJson(payload);

    // Pipeline validation remains internal.  New packages do not persist a
    // second user-authored input/output contract layer.
    delete payload.step_contracts;

    const tts = objectValue(payload.tts);
    const ttsConcurrency = Math.max(1, Math.min(10, Number(element('creation-config-tts-concurrency')?.value) || 4));
    tts.concurrency = ttsConcurrency;
    const seedAudioConcurrency = boundedSeedAudioConcurrency(element('creation-config-seed-audio-concurrency')?.value);
    tts.seed_audio_concurrency = seedAudioConcurrency;
    const ttsRequestsPerMinute = Math.max(1, Math.min(600, Number(element('creation-config-tts-rpm')?.value) || 10));
    tts.requests_per_minute = ttsRequestsPerMinute;
    if (Object.keys(tts).length) payload.tts = tts;
    else delete payload.tts;

    const styleSelect = element('creation-config-image-style-template');
    if (styleSelect?.value) {
      const selectedOption = styleSelect.selectedOptions?.[0];
      const policy = currentReferencePolicy();
      payload.image_style = {
        template_id: styleSelect.value,
        version: Number(selectedOption?.dataset.version) || 1,
        reference_policy: policy,
        minimum_reference_images: policy === 'text_only'
          ? 0
          : Math.max(1, Math.min(3, Number(element('creation-config-image-style-minimum')?.value) || 1)),
      };
    } else {
      delete payload.image_style;
    }

    payload.subtitle = subtitleFromForm(payload.subtitle || payload.subtitles);
    delete payload.subtitles;
    const layoutModeChecked = document.querySelector('input[name="creation-config-layout-mode"]:checked')?.value;
    const layoutDensityChecked = document.querySelector('input[name="creation-config-layout-density"]:checked')?.value;
    payload.layout = {
      mode: layoutModeChecked === 'open_canvas' ? 'open_canvas' : 'classic_ppt',
      density: layoutDensityChecked === 'dense' ? 'dense' : 'standard',
    };
    const slideTitleEl = element('creation-config-slide-title-enabled');
    payload.slide_title = { enabled: slideTitleEl ? !!slideTitleEl.checked : true };
    const autoStyleAnchorEl = element('creation-config-auto-style-anchor');
    if (payload.image_style && typeof payload.image_style === 'object') {
      payload.image_style.auto_style_anchor = autoStyleAnchorEl ? !!autoStyleAnchorEl.checked : true;
    }
    const existingMask = objectValue(payload.mask);
    const defaultRevealEl = element('creation-config-mask-default-reveal');
    payload.mask = {
      ...existingMask,
      enabled: existingMask.enabled !== false,
      default_reveal: defaultRevealEl?.value || existingMask.default_reveal || 'crop_fade_up',
    };
    const existingAudioMix = objectValue(payload.audio_mix);
    const scratchPenMode = element('creation-config-scratch-pen-mode')?.value || 'auto';
    const sfxEl = element('creation-config-sfx-enabled');
    const transitionEl = element('creation-config-transition-type');
    payload.audio_mix = {
      ...existingAudioMix,
      sfx_enabled: sfxEl ? !!sfxEl.checked : true,
      scratch_pen_enabled: scratchPenMode === 'always' ? true : (scratchPenMode === 'off' ? false : null),
      transition_type: transitionEl?.value || existingAudioMix.transition_type || 'crossfade',
    };
    const pauseStep = document.querySelector('[data-creation-config-pause]:checked')?.dataset.creationConfigPause;
    const automation = objectValue(payload.automation);
    const imageConcurrency = Math.max(1, Math.min(12, Number(element('creation-config-image-concurrency')?.value) || 5));
    automation.mode = automationModeFromForm();
    automation.image_concurrency = imageConcurrency;
    automation.ai_narration_annotation = automation.mode === 'auto' && narrationAnnotationFromForm();
    automation.ai_mask_annotation = automation.mode === 'auto' && maskAnnotationFromForm();
    // 勾画标注默认不需要（creation_config_defaults.py 同名字段）；配置包只记录
    // 包级意向，实际是否使用仍由项目内勾画标注步骤的开关决策决定。
    automation.annotation_annotation = automation.mode === 'auto' && annotationAnnotationFromForm();
    automation.annotation_review_policy = annotationReviewPolicyFromForm();
    automation.digital_human_generation = automation.mode === 'auto' && digitalHumanGenerationFromForm();
    if (automation.mode === 'auto' && pauseStep) automation.manual_pause_steps = [pauseStep];
    else delete automation.manual_pause_steps;
    if (Object.keys(automation).length) payload.automation = automation;
    else delete payload.automation;
    const outputFormats = [...document.querySelectorAll('[data-creation-config-output]:checked')]
      .map(input => input.dataset.creationConfigOutput)
      .filter(Boolean);
    payload.render = {
      acceleration: element('creation-config-render-acceleration')?.value || 'auto',
      output_formats: outputFormats.length ? outputFormats : ['video'],
    };

    writeConfigJson(payload);
  }

  function loadPayloadIntoStructured(payload) {
    const value = objectValue(payload);
    const prompts = objectValue(value.prompts);
    PROMPT_MODULES.forEach(([key]) => {
      const module = objectValue(prompts[key]);
      const alias = STEP2_ALIASES[key];
      const systemKey = alias && `${alias}_system` in module ? `${alias}_system` : 'system_content';
      const exampleKey = alias && `${alias}_output_example` in module ? `${alias}_output_example` : 'output_example';
      setStringField(`creation-config-prompt-${key}-system-content`, module[systemKey]);
      setStringField(`creation-config-prompt-${key}-output-example`, module[exampleKey]);
    });
    const bindings = objectValue(value.model_bindings);
    setBindingValue('text', TEXT_BINDING_KEYS.map(key => bindings[key]).find(Boolean));
    setBindingValue('image', bindings.image_generation);
    const tts = objectValue(value.tts);
    setBindingValue('tts', tts.connection || bindings.tts);
    setStringField('creation-config-tts-concurrency', String(Math.max(1, Math.min(10, Number(tts.concurrency) || 4))));
    setStringField('creation-config-seed-audio-concurrency', String(boundedSeedAudioConcurrency(tts.seed_audio_concurrency)));
    setStringField('creation-config-tts-rpm', String(Math.max(1, Math.min(600, Number(tts.requests_per_minute) || 10))));
    setImageStyleValue(value.image_style);
    loadSubtitleIntoForm(value.subtitle || value.subtitles);
    const slideTitleEnabled = objectValue(value.slide_title).enabled !== false;
    const slideTitleToggle = element('creation-config-slide-title-enabled');
    if (slideTitleToggle) slideTitleToggle.checked = slideTitleEnabled;
    const rawLayoutMode = objectValue(value.layout).mode;
    const resolvedLayoutMode = (rawLayoutMode === 'open_canvas' || rawLayoutMode === 'classic_ppt')
      ? rawLayoutMode
      : (slideTitleEnabled ? 'classic_ppt' : 'open_canvas');
    const layoutModeControl = document.querySelector(`input[name="creation-config-layout-mode"][value="${resolvedLayoutMode}"]`);
    if (layoutModeControl) layoutModeControl.checked = true;
    const rawLayoutDensity = objectValue(value.layout).density;
    const resolvedLayoutDensity = rawLayoutDensity === 'dense' ? 'dense' : 'standard';
    const layoutDensityControl = document.querySelector(`input[name="creation-config-layout-density"][value="${resolvedLayoutDensity}"]`);
    if (layoutDensityControl) layoutDensityControl.checked = true;
    const autoStyleAnchorToggle = element('creation-config-auto-style-anchor');
    if (autoStyleAnchorToggle) autoStyleAnchorToggle.checked = objectValue(value.image_style).auto_style_anchor !== false;
    setStringField(
      'creation-config-mask-default-reveal',
      objectValue(value.mask).default_reveal || 'crop_fade_up',
    );
    const audioMix = objectValue(value.audio_mix);
    const penVal = audioMix.scratch_pen_enabled === true ? 'always' : (audioMix.scratch_pen_enabled === false ? 'off' : 'auto');
    setStringField('creation-config-scratch-pen-mode', penVal);
    const sfxToggle = element('creation-config-sfx-enabled');
    if (sfxToggle) sfxToggle.checked = audioMix.sfx_enabled !== false;
    setStringField('creation-config-transition-type', audioMix.transition_type || 'crossfade');
    const automation = objectValue(value.automation);
    const automationMode = automation.mode === 'manual' ? 'manual' : 'auto';
    const modeControl = document.querySelector(`input[name="creation-config-automation-mode"][value="${automationMode}"]`);
    if (modeControl) modeControl.checked = true;
    const annotationControl = document.querySelector(
      `input[name="creation-config-narration-annotation"][value="${automation.ai_narration_annotation === true ? 'true' : 'false'}"]`,
    );
    if (annotationControl) annotationControl.checked = true;
    const maskAnnotationControl = document.querySelector(
      `input[name="creation-config-mask-annotation"][value="${automation.ai_mask_annotation === true ? 'true' : 'false'}"]`,
    );
    if (maskAnnotationControl) maskAnnotationControl.checked = true;
    updateAutomationControls();
    setStringField('creation-config-image-concurrency', String(Math.max(1, Math.min(12, Number(automation.image_concurrency) || 5))));
    const render = objectValue(value.render);
    setStringField('creation-config-render-acceleration', render.acceleration || 'auto');
    const outputFormats = Array.isArray(render.output_formats) && render.output_formats.length
      ? new Set(render.output_formats)
      : new Set(['video']);
    const formats = [...document.querySelectorAll('[data-creation-config-output]')];
    if (!formats.some(input => outputFormats.has(input.dataset.creationConfigOutput))) outputFormats.add('video');
    formats.forEach(input => {
      input.checked = outputFormats.has(input.dataset.creationConfigOutput);
    });
    const pauseSteps = automation.manual_pause_steps;
    const pauses = Array.isArray(pauseSteps) ? new Set(pauseSteps) : new Set();
    document.querySelectorAll('[data-creation-config-pause]').forEach(input => {
      input.checked = pauses.has(input.dataset.creationConfigPause);
    });
    // 勾画标注与其他两项一致地反映配置值；旧包缺省该字段时按「不需要」处理。
    const annotationAnnotationControl = document.querySelector(
      `input[name="creation-config-annotation-annotation"][value="${automation.annotation_annotation === true ? 'true' : 'false'}"]`,
    );
    if (annotationAnnotationControl) annotationAnnotationControl.checked = true;
    const reviewPolicy = automation.annotation_review_policy === 'confirm_clean_skip_review'
      ? 'confirm_clean_skip_review'
      : 'pause_on_review';
    setStringField('creation-config-annotation-review-policy', reviewPolicy);
    const digitalHumanControl = document.querySelector(
      `input[name="creation-config-digital-human-generation"][value="${automation.digital_human_generation === true ? 'true' : 'false'}"]`,
    );
    if (digitalHumanControl) digitalHumanControl.checked = true;
    window.refreshPptSelectMenus?.();
  }

  function loadJsonIntoStructured() {
    let payload;
    try {
      payload = parseCreationConfigPayload();
    } catch (error) {
      configJsonError(error.message);
      return;
    }
    writeConfigJson(payload);
    loadPayloadIntoStructured(payload);
    syncStructuredFieldsToJson();
    toast('已从 JSON 更新结构化表单');
  }

  function workspaceProject() {
    return window.PPTStudio?.runtime?.state?.currentProject;
  }

  function renderProjectModels() {
    // These are the saved, effective project bindings, not the template being edited.
    const row = element('creation-config-project-models');
    if (!row) return;
    const project = workspaceProject();
    const refs = project?.creation_model_bindings;
    row.hidden = !project?.id || refs === undefined || (!project.creation_config && !Object.keys(refs || {}).length);
    row.textContent = '';
    if (row.hidden) return;
    if (!refs) {
      row.textContent = '本项目配置不可读，请先检查配置快照。';
      return;
    }
    const names = new Map(state.connections.map(item => [item.id,
      item.state === 'active' ? item.name : (item.name + '（未启用）')]));
    const name = id => id ? names.get(id) || '连接不可用' : '未绑定';
    const labels = { article_generation: '文章', storyboard: '讲稿', visualization: '可视化',
      ai_mask: 'Mask', narration_annotation: '旁白标注', annotation_planning: '勾画' };
    const byModel = new Map();
    for (const key of TEXT_BINDING_KEYS) {
      const id = refs[key];
      if (!byModel.has(id)) byModel.set(id, []);
      byModel.get(id).push(labels[key]);
    }
    const parts = [...byModel].map(([id, roles]) => (byModel.size === 1 ? '文本' : roles.join('/')) + '：' + name(id));
    parts.push('图片：' + name(refs.image_generation), '语音：' + name(refs.tts));
    row.textContent = '当前项目 · ' + parts.join(' · ');
  }

  function updateProjectBindingUI() {
    renderProjectModels();
    const apply = element('btn-apply-project-config');
    if (!apply) return;
    const project = workspaceProject();
    const packageId = state.editingPackageId;
    const current = project?.creation_config?.package_id;
    const isBound = Boolean(packageId && packageId === current);
    const dirty = state.editorCleanRevision !== state.editorDraftRevision;
    const busy = state.loadingPackage || element('modal-creation-config-management')?.getAttribute('aria-busy') === 'true';
    apply.hidden = !project?.id || !packageId;
    apply.disabled = Boolean(busy || isBound || dirty || !state.editingPackageHash);
    if (!busy) apply.textContent = isBound ? '本项目已应用' : '应用到当前项目';
    const status = element('creation-config-editing-status');
    if (!status || status.dataset.configError) return;
    const name = state.packages.find(item => item.id === current)?.name;
    const scope = current ? `本项目：${name || '原配置快照'}` : '本项目未绑定配置包';
    if (project?.id) {
      status.hidden = false;
      status.textContent = isBound ? '本项目正在使用此包。保存会影响所有使用它的项目。'
        : packageId && dirty ? `${scope}。请先保存配置包，再应用。`
        : packageId ? `${scope}。保存配置包不会切换绑定。` : `${scope}。请选择或创建配置包。`;
    } else if (state.editingProjectId) {
      status.hidden = !packageId;
      status.textContent = packageId ? '保存会影响所有使用此包的项目。' : '';
    }
  }

  async function applyProjectPackage() {
    const apply = element('btn-apply-project-config');
    const project = workspaceProject();
    const id = state.editingPackageId;
    const hash = state.editingPackageHash;
    if (!project?.id || !id || !hash || apply.disabled || hasPendingConfigJson()
        || state.editorCleanRevision !== state.editorDraftRevision) return;
    const sequence = state.editorLoadSequence;
    const entry = state.workspaceEntry;
    const revision = state.accountRevision;
    const isCurrent = () => revision === state.accountRevision && entry === state.workspaceEntry
      && project.id === workspaceProject()?.id && sequence === state.editorLoadSequence
      && id === state.editingPackageId && hash === state.editingPackageHash
      && state.editorDraftRevision === state.editorCleanRevision;
    const url = `/api/projects/${encodeURIComponent(project.id)}`;
    const unlock = lockEditor(apply, '核对中…');
    try {
      const [latest, source] = await Promise.all([
        window.API.get(url, { silent: true }),
        window.API.get(`/api/creation-configs/${encodeURIComponent(id)}`, { silent: true }),
      ]);
      if (!isCurrent()) return;
      const pack = source?.package;
      const version = pack?.versions?.find(item => Number(item.version) === Number(pack.latest_version));
      if (!pack || pack.id !== id || pack.archived || !version || pack.content_hash !== hash
          || latest?.id !== project.id || !Number.isInteger(latest.revision)
          || (latest.creation_config?.package_id || null) !== (project.creation_config?.package_id || null)) {
        throw new Error('项目或配置包已变化，请重新打开项目核对。');
      }
      const from = state.packages.find(item => item.id === latest.creation_config?.package_id);
      const old = latest.creation_config?.package_id ? (from?.name || '原配置快照') : '未绑定';
      const bindings = version.payload?.model_bindings || {};
      const missing = [
        !bindings.article_generation && '文章', !bindings.storyboard && '演讲稿',
        !bindings.visualization && !bindings.storyboard && '可视化', !bindings.image_generation && '生图',
        !version.payload?.tts?.connection && !bindings.tts && '配音',
      ].filter(Boolean);
      const confirmation = [
        `「${latest.name}」：${old} → ${pack.name}`,
        '仅此项目后续生成使用新的文章、分镜、生图、Mask、配音、勾画和输出设置。',
        missing.length ? `包内未绑定模型：${missing.join('、')}。` : '',
        '保留项目覆盖、画风素材和已有作品，不自动生成。音色或字幕变化需重新核对后导出。',
      ].filter(Boolean).join('\n');
      const ok = await window.confirmAction('应用到当前项目？', confirmation, { confirm: '确认应用' });
      if (!ok || !isCurrent()) return;
      apply.textContent = '应用中…';
      const result = await window.API.put(url, {
        config_package_id: id, expected_config_hash: hash, expected_revision: latest.revision,
      }, { silent: true });
      if (!isCurrent()) return;
      if (!result?.success || result.project?.id !== project.id || result.project.creation_config?.package_id !== id) {
        throw new Error('未收到绑定确认，请重新打开项目核对。');
      }
      const active = workspaceProject();
      active.creation_config = result.project.creation_config;
      active.revision = result.project.revision;
      toast(`已应用到「${latest.name}」，未重新生成`);
      await refreshWorkspacePrompts(id);
    } catch (error) {
      if (isCurrent()) requestError('应用配置包失败', error);
    } finally {
      unlock();
    }
  }

  function resetCreationConfigEditor() {
    state.editingPackageId = null;
    state.editingPackageHash = null;
    state.loadingPackage = null;
    state.editingProjectId = workspaceProject()?.id || null;
    state.editingVersion = null;
    state.editorCleanRevision = state.editorDraftRevision;
    clearValidation(element('modal-creation-config-management'));
    const name = element('creation-config-package-name');
    state.editorLoadSequence += 1;
    if (name) { name.value = '新建配置包'; name.readOnly = false; }
    const defaultPayload = clonePayload(state.defaultPayload);
    writeConfigJson(defaultPayload);
    loadPayloadIntoStructured(defaultPayload);
    // 新建配置包默认不绑定任何模型连接：自动预选“第一个启用连接”会让
    // 用户在不知情时把错误的文本/图片/语音模型保存进包里，需要时必须显式选择。
    syncStructuredFieldsToJson();
    const submit = element('btn-create-creation-config');
    if (submit) submit.textContent = '创建配置包';
    const prepareSaveAs = element('btn-prepare-save-creation-config-as');
    if (prepareSaveAs) prepareSaveAs.hidden = true;
    const cancel = element('btn-cancel-creation-config-edit');
    if (cancel) { cancel.hidden = false; cancel.textContent = '放弃修改'; }
    const status = element('creation-config-editing-status');
    if (status) {
      delete status.dataset.configError;
      status.hidden = true;
      status.textContent = '';
    }
    updateProjectBindingUI();
  }

  function renderPackages() {
    const target = element('creation-config-package-list');
    if (!target) return;
    target.replaceChildren();
    if (!state.packages.length) {
      const empty = document.createElement('p');
      empty.className = 'config-editor-note';
      empty.textContent = '暂无创作配置包。';
      target.append(empty);
      return;
    }
    const createPackageCard = packageItem => {
      const isDefault = packageItem.id === state.defaultPackageId;
      const item = document.createElement('article');
      item.className = 'creation-config-package-card';
      const heading = document.createElement('div');
      heading.className = 'creation-config-package-card-heading';
      const title = document.createElement('button');
      title.type = 'button';
      title.className = 'home-package-edit-by-name';
      title.setAttribute('aria-label', `编辑配置包：${packageItem.name || '未命名配置包'}`);
      title.setAttribute('aria-pressed', String(state.editingPackageId === packageItem.id));
      title.textContent = packageItem.name || '未命名配置包';
      title.addEventListener('click', () => editPackage(packageItem));
      heading.append(title);
      const actions = document.createElement('div');
      actions.className = 'creation-config-package-card-actions';
      actions.append(
        iconActionButton('edit', '编辑', '', () => editPackage(packageItem)),
        iconActionButton('copy', '复制', '', () => copyPackage(packageItem)),
        iconActionButton('delete', '删除', 'danger', () => deletePackage(packageItem, { isDefault })),
      );
      item.append(heading, actions);
      return item;
    };
    const grid = document.createElement('div');
    grid.className = 'creation-config-package-grid';
    state.packages.forEach(packageItem => grid.append(createPackageCard(packageItem)));
    target.append(grid);
  }

  function renderConnections() {
    const target = element('model-library-list');
    if (!target) return;
    target.replaceChildren();
    const kind = state.activeModelKind;
    const labels = { text: '文本模型', image: '图片模型', tts: '语音模型' };
    const connections = state.connections.filter(connection => connection.kind === kind);
    if (!connections.length) {
      const empty = document.createElement('p');
      empty.className = 'config-editor-note';
      empty.textContent = `暂无${labels[kind]}`;
      target.append(empty);
      return;
    }
    connections.forEach(connection => {
      const revision = connectionRevision(connection);
      const item = document.createElement('article');
      item.classList.add('model-library-card');
      const heading = document.createElement('div');
      heading.className = 'model-library-card-heading';
      const title = document.createElement('strong');
      title.textContent = connection.name || '未命名模型';
      title.title = title.textContent;
      heading.append(title);
      const actions = document.createElement('div');
      actions.className = 'model-library-card-actions';
      actions.append(iconActionButton('edit', '编辑', '', () => editModelConnection(connection)));
      actions.append(iconActionButton('copy', '复制', '', () => duplicateModelConnection(connection)));
      actions.append(iconActionButton('delete', '删除', 'danger', () => deleteModelConnection(connection)));
      item.append(heading, actions);
      target.append(item);
    });
  }

  function renderCredentials() {
    // API keys and provider tokens are deliberately not a separate user-facing
    // concept. They are stored safely behind each model after the user saves it.
  }

  const MODEL_KIND_COPY = {
    text: {
      title: '新增文本模型',
      action: '另存为文本模型模板',
      name: '例如：豆包写作模型',
      model: '例如：doubao-seed-2-1-turbo-260628',
    },
    image: {
      title: '新增图片模型',
      action: '另存为图片模型模板',
      name: '例如：GPT Image 图片模型',
      model: '例如：gpt-image-2',
    },
    tts: {
      title: '新增语音模型',
      action: '另存为语音模型模板',
      name: '例如：自然讲解语音',
      model: '',
    },
  };

  const OPENAI_COMPATIBLE_PRESETS = {
    openai: { endpoint: 'https://api.openai.com/v1', model: '' },
    openrouter: { endpoint: 'https://openrouter.ai/api/v1', model: '' },
    newapi: { endpoint: '', model: '' },
    litellm: { endpoint: 'http://localhost:4000/v1', model: '' },
    toapis: { endpoint: 'https://toapis.cn', model: 'gpt-image-2-vip' },
    custom: { endpoint: '', model: '' },
  };

  function setHidden(id, hidden) {
    const field = element(id);
    if (field) field.hidden = hidden;
  }

  function currentTtsProvider() {
    return element('model-form-tts-provider')?.value || 'minimax';
  }

  function updateModelProviderPanels() {
    clearValidation(element('modal-model-management'));
    const isTts = state.activeModelKind === 'tts';
    const isComfy = isTts && currentTtsProvider() === 'comfyui_tts';
    const isSeedAudio = isTts && currentTtsProvider() === 'volcengine_seed_audio';
    setHidden('model-form-minimax', !isTts || isComfy || isSeedAudio);
    setHidden('model-form-comfyui', !isComfy);
    setHidden('model-form-seed-audio', !isSeedAudio);
    if (isComfy) refreshComfyUiWorkflowStatus();
    const isToApis = state.activeModelKind === 'image' && element('model-form-protocol')?.value === 'toapis';
    setHidden('model-form-toapis-resolution-row', !isToApis);
    setHidden('model-form-toapis-quality-row', !isToApis);
    window.refreshPptSelectMenus?.();
  }

  function updateModelSetupForm() {
    const kind = state.activeModelKind;
    const copy = MODEL_KIND_COPY[kind];
    document.querySelectorAll('[data-model-kind]').forEach(tab => {
      const active = tab.dataset.modelKind === kind;
      tab.classList.toggle('is-active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
      tab.tabIndex = active ? 0 : -1;
      tab.id = 'model-kind-tab-' + tab.dataset.modelKind;
      tab.setAttribute('aria-controls', 'model-library-list');
      if (active) {
        element('model-library-list')?.setAttribute('role', 'tabpanel');
        element('model-library-list')?.setAttribute('aria-labelledby', tab.id);
      }
    });
    const title = element('model-setup-title');
    const action = element('btn-save-model');
    const editing = state.connections.find(item => item.id === state.editingConnectionId);
    const isEditing = !!editing && editing.kind === kind;
    window.PPTModelTests.mountEditorActions(isEditing ? editing : null);
    if (title) title.textContent = isEditing ? `编辑${{ text: '文本', image: '图片', tts: '语音' }[kind]}模型` : copy.title;
    if (action) action.textContent = isEditing ? '保存修改' : copy.action;
    const name = element('model-form-name');
    const model = element('model-form-model');
    if (name) name.placeholder = copy.name;
    if (model) model.placeholder = copy.model;
    const isTts = kind === 'tts';
    const protocol = element('model-form-protocol');
    const imageOnly = protocol?.querySelector('option[value="toapis"]');
    if (imageOnly) {
      imageOnly.disabled = imageOnly.hidden = kind !== 'image';
      if (imageOnly.hidden && protocol.value === 'toapis') protocol.value = 'custom';
    }
    setHidden('model-form-protocol-row', isTts);
    setHidden('model-form-endpoint-row', isTts);
    setHidden('model-form-api-key-row', isTts);
    setHidden('model-form-model-row', isTts);
    setHidden('model-form-text-context-window-row', kind !== 'text');
    setHidden('model-form-text-max-tokens-row', kind !== 'text');
    setHidden('model-form-text-temperature-row', kind !== 'text');
    setHidden('model-form-image-reference-row', kind !== 'image');
    setHidden('model-form-image-reference-count-row', kind !== 'image');
    setHidden('model-form-tts-provider-row', !isTts);
    const editingStatus = element('model-setup-editing-status');
    if (editingStatus) {
      editingStatus.hidden = !isEditing;
      editingStatus.textContent = isEditing
        ? `正在编辑“${editing.name || '未命名模型'}”；保存会直接更新当前配置。密钥已保存时可留空不改。`
        : '';
    }
    const cancel = element('btn-cancel-model-edit');
    if (cancel) cancel.hidden = !isEditing;
    updateModelProviderPanels();
    renderConnections();
  }

  // New-model tabs share these DOM fields. Isolate drafts without caching any
  // API key or copying a credential from one model kind into another.
  const modelDrafts = new Map();
  const sharedModelFields = ['name', 'protocol', 'endpoint', 'model'];
  function clearModelSecrets() {
    for (const id of ['model-form-api-key', 'model-form-minimax-token', 'model-form-seed-audio-key']) {
      const field = element(id);
      if (!field) continue;
      field.value = '';
      field.placeholder = '保存后不会再次显示';
    }
  }

  function selectModelKind(kind) {
    if (!MODEL_KIND_COPY[kind] || kind === state.activeModelKind) return;
    if (state.editingConnectionId) {
      clearModelForm();
    } else {
      const draft = {};
      for (const key of sharedModelFields) draft[key] = element('model-form-' + key)?.value || '';
      modelDrafts.set(state.activeModelKind, draft);
      clearModelSecrets();
    }
    const next = modelDrafts.get(kind) || { protocol: 'openai' };
    modelDrafts.delete(kind);
    for (const key of sharedModelFields) setStringField('model-form-' + key, next[key] || '');
    state.activeModelKind = kind;
    state.editingConnectionId = null;
    updateModelSetupForm();
  }

  function applyOpenAiCompatiblePreset() {
    const protocol = element('model-form-protocol')?.value;
    const preset = OPENAI_COMPATIBLE_PRESETS[protocol] || OPENAI_COMPATIBLE_PRESETS.custom;
    const endpoint = element('model-form-endpoint');
    const model = element('model-form-model');
    if (endpoint && preset.endpoint) endpoint.value = preset.endpoint;
    if (model && preset.model) model.value = preset.model;
    if (protocol === 'toapis') {
      setStringField('model-form-toapis-resolution', '1k');
      setStringField('model-form-toapis-quality', 'low');
    }
    updateModelProviderPanels();
  }

  // Switching creative accounts does not reload the page. Never reactivate
  // another account's in-memory settings, file inputs, credentials or lists.
  function resetCreationConfigForAccount(accountId, { force = false } = {}) {
    if (!accountId || (!force && accountId === state.currentAccountId)) return;
    const previous = state.currentAccountId;
    state.currentAccountId = accountId;
    if (!force && !previous) return;
    state.accountRevision += 1;
    releaseBoundEditorLoad(state.boundEditorLoad);
    state.loading = false;
    state.packages = [];
    state.connections = [];
    state.credentials = [];
    state.defaultPayload = {};
    state.defaultPackageId = state.defaultPackageVersion = null;
    state.styleTemplates = [];
    state.styleTemplateDetails = new Map();
    state.pendingEditorDefaultsRevision = null;
    modelDrafts.clear();
    state.activeModelKind = 'text';
    cancelModelEdit();
    renderConnectionSelectors();
    renderImageStyleSelector();
    renderPackages();
    resetCreationConfigEditor();
  }

  function refreshCreationConfigManagement() {
    if (state.loading) return state.refreshPromise;
    state.refreshPromise = loadCreationConfigManagement();
    return state.refreshPromise;
  }

  async function loadCreationConfigManagement() {
    if (!window.API) return;
    state.loading = true;
    const revision = state.accountRevision;
    const statuses = [element('model-management-status')].filter(Boolean);
    statuses.forEach(status => { status.textContent = ''; });
    try {
      const [packagesResponse, connectionsResponse, credentialsResponse, defaultsResponse, accountResponse, stylesResponse] = await Promise.all([
        window.API.get('/api/creation-configs'),
        window.API.get('/api/model-connections'),
        window.API.get('/api/credentials'),
        window.API.get('/api/creation-configs/default-payload'),
        window.API.get('/api/accounts/current'),
        window.API.get('/api/image-style/project-templates'),
      ]);
      if (revision !== state.accountRevision) return;
      const accountId = accountResponse?.account?.id;
      if (accountId && state.currentAccountId && accountId !== state.currentAccountId) return;
      if (accountId) state.currentAccountId = accountId;
      state.packages = Array.isArray(packagesResponse?.packages) ? packagesResponse.packages : [];
      state.connections = Array.isArray(connectionsResponse?.connections) ? connectionsResponse.connections : [];
      state.credentials = Array.isArray(credentialsResponse?.credentials) ? credentialsResponse.credentials : [];
      state.defaultPayload = objectValue(defaultsResponse?.payload);
      state.defaultPackageId = typeof accountResponse?.account?.default_creation_config?.package_id === 'string'
        ? accountResponse.account.default_creation_config.package_id
        : null;
      state.defaultPackageVersion = Number.isInteger(Number(accountResponse?.account?.default_creation_config?.version))
        ? Number(accountResponse.account.default_creation_config.version)
        : null;
      state.styleTemplates = Array.isArray(stylesResponse?.templates) ? stylesResponse.templates : [];
      state.styleTemplateDetails = new Map();
      await Promise.all(state.styleTemplates.map(async item => {
        if (!item?.id) return;
        try {
          const detail = await window.API.get(`/api/image-style/project-templates/${encodeURIComponent(item.id)}`);
          if (revision === state.accountRevision) state.styleTemplateDetails.set(String(item.id), detail);
        } catch (_) {
          // A preview failure must not prevent selecting a valid style package.
        }
      }));
      if (revision !== state.accountRevision) return;
      buildStructuredEditor();
      renderConnectionSelectors();
      renderImageStyleSelector();
      renderPackages();
      renderConnections();
      renderCredentials();
      // The network refresh manages lists; it must not replace an active
      // draft. Only a pristine, newly opened editor can receive late defaults.
      const pendingRevision = state.pendingEditorDefaultsRevision;
      state.pendingEditorDefaultsRevision = null;
      if (pendingRevision !== null && pendingRevision === state.editorDraftRevision && !state.editingPackageId) {
        resetCreationConfigEditor();
      }
      // The management screen communicates state through its lists and
      // controls; no redundant aggregate status banner is shown.
      statuses.forEach(status => { status.textContent = ''; });
    } catch (error) {
      if (revision !== state.accountRevision) return;
      statuses.forEach(status => { status.textContent = '加载失败，请检查服务状态后重试。'; });
      requestError('无法加载创作配置管理数据', error);
    } finally {
      if (revision === state.accountRevision) state.loading = false;
    }
  }

  async function copyPackage(packageItem) {
    const fallbackName = `${packageItem.name || '创作配置'} 副本`;
    const name = await window.requestTextInput('复制创作配置包', '复制后的配置包名称', fallbackName);
    if (name === null) return;
    if (!name.trim()) {
      toast('请输入配置包名称');
      return;
    }
    try {
      await window.API.post(`/api/creation-configs/${encodeURIComponent(packageItem.id)}/copy`, {
        name: name.trim(),
      });
      toast('已复制创作配置包');
      await refreshCreationConfigManagement();
      if (typeof window.loadCreationConfigs === 'function') window.loadCreationConfigs();
    } catch (error) {
      requestError('复制配置包失败', error);
    }
  }

  async function editPackage(packageItem, { reload = false } = {}) {
    if (!packageItem?.id) return false;
    if (!reload && state.editingPackageId === packageItem.id) {
      state.editorLoadSequence++;
      state.loadingPackage = null;
      updateProjectBindingUI();
      element('creation-config-package-name')?.focus();
      return;
    }
    const request = ++state.editorLoadSequence;
    const draftRevision = state.editorDraftRevision;
    state.loadingPackage = request;
    updateProjectBindingUI();
    try {
      const response = await window.API.get(`/api/creation-configs/${encodeURIComponent(packageItem.id)}`);
      if (request !== state.editorLoadSequence || draftRevision !== state.editorDraftRevision) return false;
      const current = response?.package;
      const versions = Array.isArray(current?.versions) ? current.versions : [];
      const version = versions.find(item => Number(item.version) === Number(current.latest_version)) || versions.at(-1);
      if (!current || !version || !objectValue(version.payload)) {
        throw new Error('未找到可编辑的创作配置');
      }
      clearValidation(element('modal-creation-config-management'));
      state.editingPackageId = current.id;
      state.editingPackageHash = current.content_hash || version.content_hash || null;
      state.editingProjectId = workspaceProject()?.id || null;
      state.editingVersion = Number(version.version);
      state.editorCleanRevision = state.editorDraftRevision;
      renderPackages();
      const name = element('creation-config-package-name');
      if (name) { name.value = current.name || ''; name.readOnly = false; }
      writeConfigJson(version.payload);
      renderConnectionSelectors();
      loadPayloadIntoStructured(version.payload);
      const submit = element('btn-create-creation-config');
      if (submit) submit.textContent = '保存配置包';
      const status = element('creation-config-editing-status');
      if (status) {
        status.hidden = false;
        delete status.dataset.configError;
        status.textContent = '保存会影响所有使用此包的项目。';
      }
      const prepareSaveAs = element('btn-prepare-save-creation-config-as');
      if (prepareSaveAs) prepareSaveAs.hidden = false;
      const cancel = element('btn-cancel-creation-config-edit');
      if (cancel) { cancel.hidden = false; cancel.textContent = '放弃修改'; }
      element('creation-config-package-name')?.focus();
      return true;
    } catch (error) {
      if (request === state.editorLoadSequence) requestError('加载配置包失败', error);
      return false;
    } finally {
      if (request === state.loadingPackage) {
        state.loadingPackage = null;
        updateProjectBindingUI();
      }
    }
  }

  function parseCreationConfigPayload() {
    const field = element('creation-config-package-payload');
    const raw = field ? field.value.trim() : '';
    if (!raw) throw new Error('配置内容必须是有效 JSON 对象');
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (_) {
      throw new Error('配置内容必须是有效 JSON 对象');
    }
    if (!parsed || Array.isArray(parsed) || typeof parsed !== 'object') {
      throw new Error('配置内容必须是 JSON 对象');
    }
    return parsed;
  }

  async function createCreationConfig() {
    const name = element('creation-config-package-name')?.value.trim() || '';
    if (!name) {
      window.showFieldError(element('creation-config-package-name'), '请输入创作配置包名称');
      return;
    }
    let payload;
    try {
      payload = configPayloadForSave();
      if (!payload) return;
    } catch (error) {
      requestError('无法创建配置包', error);
      return;
    }
    const submit = element('btn-create-creation-config');
    if (submit.disabled) return;
    const unlock = lockEditor(submit);
    const revision = state.accountRevision;
    const savedPackageId = state.editingPackageId;
    try {
      const saved = savedPackageId
        ? await window.API.put(`/api/creation-configs/${encodeURIComponent(state.editingPackageId)}`, { name, payload })
        : await window.API.post('/api/creation-configs', { name, payload });
      if (revision !== state.accountRevision) return;
      const project = workspaceProject();
      const notApplied = project?.id && project.creation_config?.package_id !== saved?.package?.id;
      toast(notApplied ? '配置包已保存，尚未应用到当前项目' : savedPackageId ? '配置包已保存' : '创作配置包已创建');
      await refreshCreationConfigManagement();
      if (typeof window.loadCreationConfigs === 'function') window.loadCreationConfigs();
      if (revision !== state.accountRevision) return;
      if (savedPackageId) {
        state.editorCleanRevision = state.editorDraftRevision;
        state.editingPackageHash = saved?.package?.content_hash || null;
        await refreshWorkspacePrompts(savedPackageId);
        const status = element('creation-config-editing-status');
        if (status) status.textContent = '已保存，已绑定的项目下次生成生效。';
      } else if (project?.id && saved?.package?.id) {
        await editPackage(saved.package);
      } else {
        resetCreationConfigEditor();
      }
    } catch (error) {
      requestError(state.editingPackageId ? '保存当前配置失败' : '创建配置包失败', error);
    } finally {
      unlock();
    }
  }

  async function discardCreationConfigChanges() {
    const current = state.packages.find(item => item.id === state.editingPackageId);
    if (current) {
      if (await editPackage(current, { reload: true })) toast('已放弃未保存的修改');
      return;
    }
    resetCreationConfigEditor();
  }

  async function saveCreationConfigAs() {
    const name = element('creation-config-package-name')?.value.trim() || '';
    if (!name) {
      window.showFieldError(element('creation-config-package-name'), '请输入当前配置包名称');
      return;
    }
    let payload;
    try {
      payload = configPayloadForSave();
      if (!payload) return;
    } catch (error) {
      requestError('无法另存配置', error);
      return;
    }
    const saveAs = element('btn-prepare-save-creation-config-as');
    if (saveAs.disabled) return;
    const unlock = lockEditor(saveAs);
    const revision = state.accountRevision;
    try {
      const saved = await window.API.post('/api/creation-configs', { name, payload });
      toast('已按当前名称另存为新配置包');
      await refreshCreationConfigManagement();
      if (typeof window.loadCreationConfigs === 'function') window.loadCreationConfigs();
      if (revision !== state.accountRevision) return;
      const created = state.packages.find(item => item.id === saved?.package?.id);
      if (created) await editPackage(created);
      else resetCreationConfigEditor();
    } catch (error) {
      requestError('另存为新配置失败', error);
    } finally {
      unlock();
    }
  }

  async function deletePackage(packageItem, { isDefault = false } = {}) {
    if (!packageItem?.id) return;
    const name = packageItem.name || '此创作包';
    const defaultNotice = isDefault
      ? '\n\n这是当前默认创作包。删除后会自动清除默认设置；你之后可以选择其他创作包作为默认。'
      : '';
    const message = `删除创作包“${name}”？\n\n删除后，它将不再用于新项目；已经创建的项目保留自己的配置快照，不受影响。${defaultNotice}`;
    const performDelete = async () => {
      try {
        const result = await window.API.delete(`/api/creation-configs/${encodeURIComponent(packageItem.id)}`);
        if (state.editingPackageId === packageItem.id) resetCreationConfigEditor();
        toast(result?.default_cleared
          ? '已删除默认创作包并清除默认设置；历史项目不受影响'
          : '已删除创作包；历史项目不受影响');
        await refreshCreationConfigManagement();
        if (typeof window.loadCreationConfigs === 'function') window.loadCreationConfigs();
      } catch (error) {
        requestError('删除创作包失败', error);
      }
    };
    if (typeof window.showCustomConfirm === 'function') {
      window.showCustomConfirm('删除创作包', message, performDelete, null, { danger: true });
    } else {
      // The shared modal is loaded before this module in production. This
      // fallback only protects non-production fixture pages.
      if (await window.confirmAction('删除创作包', message, { danger: true })) await performDelete();
    }
  }

  async function duplicateModelConnection(connection) {
    if (!connection?.id) return;
    // 复制后的名称固定为“原名称-副本”。
    const name = `${connection.name || '未命名模型'}-副本`;
    try {
      const created = await window.API.post(
        `/api/model-connections/${encodeURIComponent(connection.id)}/copy`,
        { name },
      );
      toast(`已复制为“${name}”，可在下方修改`);
      await refreshCreationConfigManagement();
      // 复制成功后进入该副本的编辑表单，方便立即做二次修改。
      if (created?.id) {
        state.editingConnectionId = created.id;
        editModelConnection(created);
      }
    } catch (error) {
      requestError('复制模型失败', error);
    }
  }

  async function deleteModelConnection(connection) {
    if (!connection?.id) return;
    const name = connection.name || '此模型';
    const message = `删除模型“${name}”？\n\n删除后，它将从新建和绑定列表中移除，不能再被新的创作包关联。已使用它的创作包与历史项目会保留内部历史记录，不会中断。`;
    const performDelete = async () => {
      const status = element('model-management-status');
      if (status) status.textContent = '';
      try {
        const result = await window.API.delete(`/api/model-connections/${encodeURIComponent(connection.id)}`);
        if (state.editingConnectionId === connection.id) cancelModelEdit();
        toast(result?.retained_for_history
          ? '已删除模型；历史创作包与项目会保留内部记录'
          : '已删除模型；已有项目的配置快照不受影响');
        await refreshCreationConfigManagement();
      } catch (error) {
        requestError('删除模型失败', error);
      }
    };
    if (typeof window.showCustomConfirm === 'function') {
      window.showCustomConfirm('删除模型', message, performDelete, null, { danger: true });
    } else if (await window.confirmAction('删除模型', message, { danger: true })) {
      await performDelete();
    }
  }

  async function saveApiSecret(provider, label, apiKey) {
    const response = await window.API.post('/api/credentials', {
      provider,
      label,
      secret_values: { api_key: apiKey },
    });
    const reference = response?.credential_ref || response?.credential?.credential_ref;
    if (!reference || typeof reference !== 'string') {
      throw new Error('API 密钥已保存，但未能关联到模型');
    }
    return reference;
  }

  function clearModelForm() {
    element('modal-model-management')?.querySelectorAll('[data-error-id]').forEach(field => window.clearFieldError(field));
    clearModelSecrets();
    ['model-form-name', 'model-form-endpoint', 'model-form-model', 'model-form-minimax-voice-id', 'model-form-text-context-window', 'model-form-text-max-tokens', 'model-form-text-temperature']
      .forEach(id => { const field = element(id); if (field) field.value = ''; });
    setStringField('model-form-protocol', 'custom');
    const supportsReferences = element('model-form-image-supports-references');
    if (supportsReferences) supportsReferences.checked = true;
    const maxReferences = element('model-form-image-max-references');
    if (maxReferences) maxReferences.value = '3';
    setStringField('model-form-toapis-resolution', '1k');
    setStringField('model-form-toapis-quality', 'low');
    setStringField('model-form-minimax-endpoint', 'https://api.minimaxi.com/v1/t2a_async_v2');
    setStringField('model-form-minimax-model', 'speech-2.8-hd');
    setStringField('model-form-minimax-speed', '1');
    setStringField('model-form-minimax-volume', '1');
    setStringField('model-form-minimax-pitch', '0');
    setStringField('model-form-comfyui-endpoint', 'http://127.0.0.1:8188');
    setStringField('model-form-seed-audio-endpoint', 'https://openspeech.bytedance.com/api/v3/tts/create');
    setStringField('model-form-seed-audio-model', 'seed-audio-1.0');
    setStringField('model-form-seed-audio-speed', '1');
    setStringField('model-form-seed-audio-volume', '1');
    setStringField('model-form-seed-audio-pitch', '0');
    setStringField('model-form-seed-audio-prompt-prefix', '参考此音频中的人物音色。一个人在做口播短视频，内容如下：');
    ['model-form-comfyui-reference', 'model-form-seed-audio-reference'].forEach(id => {
      const file = element(id);
      if (file) file.value = '';
      refreshHomeFileStatus(file);
    });
  }

  function setNumberField(id, value) {
    const field = element(id);
    if (!field) return;
    field.value = Number.isFinite(Number(value)) ? String(value) : '';
  }

  function readOptionalNumber(id, min, max, label) {
    const field = element(id);
    const raw = field?.value.trim() || '';
    if (!raw && !field?.validity.badInput) return undefined;
    const value = Number(raw);
    if (!raw || !Number.isFinite(value) || value < min || value > max) {
      const error = new RangeError(`${label}应在 ${min} 到 ${max} 之间`);
      error.modelField = field;
      throw error;
    }
    return value;
  }

  function editModelConnection(connection) {
    if (!connection?.id) return;
    const revision = connectionRevision(connection);
    const publicConfig = objectValue(revision.public_config);
    state.activeModelKind = connection.kind;
    state.editingConnectionId = connection.id;
    clearModelForm();
    setStringField('model-form-name', connection.name);
    setStringField('model-form-protocol', publicConfig.preset || 'custom');
    setStringField('model-form-endpoint', revision.endpoint);
    setStringField('model-form-model', revision.model);
    setNumberField('model-form-text-context-window', publicConfig.context_window_tokens);
    setNumberField('model-form-text-max-tokens', publicConfig.max_tokens);
    setNumberField('model-form-text-temperature', publicConfig.temperature);
    const supportsReferences = element('model-form-image-supports-references');
    if (supportsReferences) supportsReferences.checked = publicConfig.supports_reference_images !== false;
    setNumberField('model-form-image-max-references', publicConfig.max_reference_images || 3);
    setStringField('model-form-toapis-resolution', publicConfig.toapis_resolution || '1k');
    setStringField('model-form-toapis-quality', publicConfig.toapis_quality || 'low');
    if (connection.kind === 'tts') {
      setStringField('model-form-tts-provider', revision.provider || 'minimax');
      setStringField('model-form-minimax-endpoint', revision.endpoint || 'https://api.minimaxi.com/v1/t2a_async_v2');
      setStringField('model-form-minimax-model', revision.model || 'speech-2.8-hd');
      setStringField('model-form-minimax-voice-id', publicConfig.voice_id);
      setNumberField('model-form-minimax-speed', publicConfig.speed ?? 1);
      setNumberField('model-form-minimax-volume', publicConfig.volume ?? 1);
      setNumberField('model-form-minimax-pitch', publicConfig.pitch ?? 0);
      setStringField('model-form-comfyui-endpoint', revision.endpoint || 'http://127.0.0.1:8188');
      setStringField('model-form-seed-audio-endpoint', revision.endpoint || 'https://openspeech.bytedance.com/api/v3/tts/create');
      setStringField('model-form-seed-audio-model', revision.model || 'seed-audio-1.0');
      setNumberField('model-form-seed-audio-speed', publicConfig.speed ?? 1);
      setNumberField('model-form-seed-audio-volume', publicConfig.volume ?? 1);
      setNumberField('model-form-seed-audio-pitch', publicConfig.pitch ?? 0);
      try {
        const providerExtra = JSON.parse(String(publicConfig.provider_extra || '{}'));
        const savedPrefix = String(providerExtra.seed_audio_style_instruction || providerExtra.seed_audio_prompt_prefix || '').trim();
        setStringField(
          'model-form-seed-audio-prompt-prefix',
          !savedPrefix || savedPrefix === '参考上传的音频作为人物音色。一个人在做口播短视频，内容如下：'
            ? '参考此音频中的人物音色。一个人在做口播短视频，内容如下：'
            : savedPrefix,
        );
      } catch (_) {
        setStringField('model-form-seed-audio-prompt-prefix', '参考此音频中的人物音色。一个人在做口播短视频，内容如下：');
      }
    }
    const secretField = connection.kind === 'tts' && revision.provider === 'minimax'
      ? element('model-form-minimax-token')
      : connection.kind === 'tts' && revision.provider === 'volcengine_seed_audio'
        ? element('model-form-seed-audio-key')
        : element('model-form-api-key');
    if (secretField && revision.credential_configured) secretField.placeholder = '密钥已保存；留空则不修改';
    updateModelSetupForm();
    element('model-form-name')?.focus();
  }

  function cancelModelEdit() {
    state.editingConnectionId = null;
    clearModelForm();
    updateModelSetupForm();
  }

  async function saveModel() {
    if (element('btn-save-model')?.disabled) return;
    try {
      await submitModelForm();
    } catch (error) {
      if (error.modelField) window.showFieldError(error.modelField, error.message);
      else requestError('保存模型失败', error);
    }
  }

  async function submitModelForm() {
    const kind = state.activeModelKind;
    const editingConnection = state.connections.find(item => item.id === state.editingConnectionId);
    const isEditing = !!editingConnection && editingConnection.kind === kind;
    const name = element('model-form-name')?.value.trim() || '';
    if (!name) {
      window.showFieldError(element('model-form-name'), '请先填写显示名称');
      return;
    }
    let provider = isEditing
      ? (editingConnection?.revision?.provider || 'openai_compatible')
      : 'openai_compatible';
    let model = '';
    let endpoint = '';
    let apiKey = '';
    let publicConfig = isEditing ? clonePayload(editingConnection?.revision?.public_config) : {};
    if (kind === 'tts') {
      provider = currentTtsProvider();
      if (provider === 'minimax') {
        endpoint = element('model-form-minimax-endpoint')?.value.trim() || 'https://api.minimaxi.com/v1/t2a_async_v2';
        apiKey = element('model-form-minimax-token')?.value.trim() || '';
        model = element('model-form-minimax-model')?.value.trim() || 'speech-2.8-hd';
        const voiceId = element('model-form-minimax-voice-id')?.value.trim() || '';
        if (!apiKey && !(isEditing && editingConnection?.revision?.credential_configured)) {
          window.showFieldError(element('model-form-minimax-token'), '请填写 MiniMax API Token');
          return;
        }
        if (!voiceId) {
          window.showFieldError(element('model-form-minimax-voice-id'), '请填写 MiniMax 音色 ID');
          return;
        }
        publicConfig = {
          ...publicConfig,
          voice_id: voiceId,
          speed: readOptionalNumber('model-form-minimax-speed', 0.5, 2, '语速') ?? 1,
          volume: readOptionalNumber('model-form-minimax-volume', 0, 10, '音量') ?? 1,
          pitch: readOptionalNumber('model-form-minimax-pitch', -12, 12, '音调') ?? 0,
        };
      } else if (provider === 'volcengine_seed_audio') {
        endpoint = element('model-form-seed-audio-endpoint')?.value.trim() || 'https://openspeech.bytedance.com/api/v3/tts/create';
        apiKey = element('model-form-seed-audio-key')?.value.trim() || '';
        model = 'seed-audio-1.0';
        if (!apiKey && !(isEditing && editingConnection?.revision?.credential_configured)) {
          window.showFieldError(element('model-form-seed-audio-key'), '请填写豆包音频 API Key');
          return;
        }
        const referenceAudio = element('model-form-seed-audio-reference')?.files?.[0];
        if (!referenceAudio && !publicConfig.clone_voice_id) {
          showFileError('model-form-seed-audio-reference', '请先上传参考音频');
          return;
        }
        publicConfig = {
          ...publicConfig,
          speed: readOptionalNumber('model-form-seed-audio-speed', 0.5, 2, '语速') ?? 1,
          volume: readOptionalNumber('model-form-seed-audio-volume', 0.5, 2, '音量') ?? 1,
          pitch: readOptionalNumber('model-form-seed-audio-pitch', -12, 12, '音调') ?? 0,
          provider_extra: JSON.stringify({
            seed_audio_style_instruction: element('model-form-seed-audio-prompt-prefix')?.value.trim()
              || '参考此音频中的人物音色。一个人在做口播短视频，内容如下：',
          }),
        };
      } else {
        endpoint = element('model-form-comfyui-endpoint')?.value.trim() || 'http://127.0.0.1:8188';
        model = 'IndexTTS-2.5';
        const referenceAudio = element('model-form-comfyui-reference')?.files?.[0];
        if (!referenceAudio && !publicConfig.clone_voice_id) {
          showFileError('model-form-comfyui-reference', '请先上传参考音频');
          return;
        }
      }
    } else {
      endpoint = element('model-form-endpoint')?.value.trim() || '';
      apiKey = element('model-form-api-key')?.value.trim() || '';
      model = element('model-form-model')?.value.trim() || '';
      if (!endpoint) {
        window.showFieldError(element('model-form-endpoint'), '请填写接口地址');
        return;
      }
      if (!apiKey && !(isEditing && editingConnection?.revision?.credential_configured)) {
        window.showFieldError(element('model-form-api-key'), '请填写 API 密钥');
        return;
      }
      if (!model) {
        window.showFieldError(element('model-form-model'), '请填写模型 ID');
        return;
      }
      publicConfig = {
        ...publicConfig,
        protocol: element('model-form-protocol')?.value === 'toapis' ? 'toapis' : 'openai_compatible',
        preset: element('model-form-protocol')?.value || 'custom',
      };
      if (kind === 'text') {
        const contextWindow = readOptionalNumber('model-form-text-context-window', 1024, 2000000, '上下文窗口');
        const maxTokens = readOptionalNumber('model-form-text-max-tokens', 256, 64000, '单次最大输出');
        const temperature = readOptionalNumber('model-form-text-temperature', 0, 2, '温度');
        if (contextWindow !== undefined) publicConfig.context_window_tokens = Math.round(contextWindow);
        if (maxTokens !== undefined) publicConfig.max_tokens = Math.round(maxTokens);
        if (temperature !== undefined) publicConfig.temperature = temperature;
      }
      if (kind === 'image') {
        delete publicConfig.image_size;
        publicConfig.supports_reference_images = !!element('model-form-image-supports-references')?.checked;
        publicConfig.max_reference_images = Math.max(
          1,
          Math.min(6, Number(element('model-form-image-max-references')?.value) || 3),
        );
        if (publicConfig.preset === 'toapis') {
          provider = 'toapis';
          publicConfig.toapis_resolution = element('model-form-toapis-resolution')?.value || '1k';
          publicConfig.toapis_quality = element('model-form-toapis-quality')?.value || 'low';
        } else if (provider === 'toapis') {
          provider = 'openai_compatible';
          delete publicConfig.toapis_resolution;
          delete publicConfig.toapis_quality;
        }
      }
    }
    const submit = element('btn-save-model');
    const unlock = lockEditor(submit);
    try {
      const revision = state.accountRevision;
      const credentialRef = apiKey ? await saveApiSecret(provider, `${name} API 密钥`, apiKey) : null;
      if (revision !== state.accountRevision) return;
      const payload = { name, provider, model, endpoint: endpoint || null, public_config: publicConfig };
      if (!isEditing) payload.kind = kind;
      if (credentialRef) payload.credential_ref = credentialRef;
      const saved = isEditing
        ? await window.API.put(`/api/model-connections/${encodeURIComponent(editingConnection.id)}`, payload)
        : await window.API.post('/api/model-connections', payload);
      if (revision !== state.accountRevision) return;
      if (provider === 'volcengine_seed_audio' || provider === 'comfyui_tts') {
        const reference = provider === 'comfyui_tts'
          ? element('model-form-comfyui-reference')?.files?.[0]
          : element('model-form-seed-audio-reference')?.files?.[0];
        if (reference) {
          const form = new FormData();
          form.append('file', reference);
          await window.API.post(`/api/model-connections/${encodeURIComponent(saved.id)}/reference-audio`, form);
        }
      }
      if (revision !== state.accountRevision) return;
      state.editingConnectionId = null;
      clearModelForm();
      toast(isEditing ? '模型修改已保存' : `${MODEL_KIND_COPY[kind].title.replace('新增', '')}模板已保存`);
      await refreshCreationConfigManagement();
      updateModelSetupForm();
    } finally {
      unlock();
    }
  }

  async function refreshComfyUiWorkflowStatus() {
    const status = element('model-form-comfyui-workflow-status');
    if (!status || !window.API) return;
    try {
      const result = await window.API.get('/api/settings/comfyui-tts-workflow');
      status.textContent = result?.exists ? '已导入工作流' : '未导入工作流';
    } catch (_) {
      status.textContent = '无法读取工作流状态。';
    }
  }

  async function importComfyUiWorkflow() {
    const input = element('model-form-comfyui-workflow-file');
    const status = element('model-form-comfyui-workflow-status');
    const file = input?.files?.[0];
    if (!file) {
      if (input) input.click();
      return;
    }
    const form = new FormData();
    form.append('file', file);
    try {
      const result = await window.API.post('/api/settings/comfyui-tts-workflow', form);
      if (status) status.textContent = `已导入 ${result?.nodes || 0} 个节点`;
      toast('ComfyUI 工作流已导入');
    } catch (error) {
      requestError('ComfyUI 工作流导入失败', error);
    } finally {
      if (input) input.value = '';
    }
  }

  async function refreshWorkspacePrompts(savedPackageId) {
    const runtime = window.PPTStudio?.runtime?.state;
    const project = runtime?.currentProject;
    if (!project?.id || project.creation_config?.package_id !== savedPackageId) return;
    window.invalidateStep3PromptCache?.();
    try {
      const latest = await window.API.get(`/api/projects/${encodeURIComponent(project.id)}`);
      if (runtime.currentProject?.id !== project.id || runtime.currentProject.creation_config?.package_id !== savedPackageId) return;
      if (latest?.creation_config?.package_id === savedPackageId && 'creation_model_bindings' in latest) {
        const previous = runtime.currentProject.creation_model_bindings;
        runtime.currentProject.creation_model_bindings = latest.creation_model_bindings;
        renderProjectModels();
        window.clearStep2ModelRecovery?.(latest.creation_model_bindings, previous);
      }
      if (Array.isArray(latest?.legacy_prompt_modules)) {
        runtime.currentProject.legacy_prompt_modules = latest.legacy_prompt_modules;
        updateLegacyPromptControls(runtime.currentProject);
      }
      if (Number(runtime.currentStep) === 3) await window.refreshStep3Prompts?.();
    } catch (error) {
      requestError('配置已保存，请重新打开项目以刷新提示词', error);
    }
  }

  function releaseBoundEditorLoad(owner) {
    if (!owner || state.boundEditorLoad !== owner) return;
    state.boundEditorLoad = null;
    owner.body.inert = false;
    owner.body.removeAttribute('aria-busy');
    owner.actions.forEach(button => { button.disabled = false; });
  }

  async function openCreationConfigManagement(event) {
    const modal = element('modal-creation-config-management');
    if (!modal) return;
    const project = window.PPTStudio?.runtime?.state?.currentProject;
    const packageId = project?.creation_config?.package_id;
    const dirty = state.editorDraftRevision !== state.editorCleanRevision;
    const projectChanged = state.editingProjectId !== (project?.id || null);
    if (project?.id && dirty && ((packageId && state.editingPackageId !== packageId) || projectChanged)) {
      const discard = await window.confirmAction('切换配置包', '放弃未保存的修改，打开当前项目的创作配置？');
      if (!discard || window.PPTStudio?.runtime?.state?.currentProject?.id !== project.id) return;
    }
    const loadBound = packageId && (!dirty || projectChanged || state.editingPackageId !== packageId);
    if (loadBound) {
      resetCreationConfigEditor();
      state.pendingEditorDefaultsRevision = null;
    } else if ((project?.id && projectChanged) || (modal.style.display === 'none' && !state.editingPackageId && !dirty)) {
      resetCreationConfigEditor();
      state.pendingEditorDefaultsRevision = state.editorDraftRevision;
    }
    modal.style.display = 'flex';
    updateProjectBindingUI();
    if (event?.tab === 'models') {
      selectCreationConfigTab('models');
    } else if (project && event?.currentTarget === element('btn-open-creation-config-management')) {
      selectCreationConfigTab('prompts');
    }
    if (!loadBound) return refreshCreationConfigManagement();

    // The account default may be different. Never let a project open an
    // unrelated package for editing while the active binding is still loading.
    const sequence = state.editorLoadSequence;
    releaseBoundEditorLoad(state.boundEditorLoad);
    const body = element('creation-config-management-body');
    const actions = [...modal.querySelectorAll('.creation-config-package-actions button:enabled')];
    const owner = { body, actions };
    state.boundEditorLoad = owner;
    const status = element('creation-config-editing-status');
    body.inert = true;
    body.setAttribute('aria-busy', 'true');
    actions.forEach(button => { button.disabled = true; });
    status.hidden = false;
    status.textContent = '正在读取项目配置包…';
    try {
      await refreshCreationConfigManagement();
      if (sequence !== state.editorLoadSequence || modal.style.display === 'none') return;
      const bound = state.packages.find(item => item.id === packageId);
      if (!bound) {
        status.textContent = '原配置包不可用，项目沿用已保存的快照。';
      } else if (!await editPackage(bound, { reload: true }) && state.boundEditorLoad === owner) {
        status.textContent = '项目配置包加载失败，请重试。';
      }
    } finally {
      releaseBoundEditorLoad(owner);
    }
  }

  function openModelManagement(options = {}) {
    const modal = element('modal-model-management');
    if (!modal) return;
    // Recovery links may suggest a tab, but never discard an in-progress edit or secret.
    if (options.kind && !state.editingConnectionId && ![...modal.querySelectorAll('input[type="password"]')].some(field => field.value)) {
      selectModelKind(options.kind);
    }
    modal.style.display = 'flex';
    refreshCreationConfigManagement();
  }

  function refreshHomeFileStatus(input) {
    if (!input?.__homeFileStatus) return;
    const files = Array.from(input.files || []);
    input.__homeFileStatus.textContent = !files.length ? '未选择文件' : files.length > 1 ? `已选择 ${files.length} 个文件` : files[0].name;
    input.__homeFileStatus.title = files.map(file => file.name).join('\n');
  }

  function showFileError(id, message) {
    const input = element(id);
    const button = input?.closest('label')?.querySelector('.home-file-input-row button');
    window.showFieldError(button || input, message);
  }

  function localizeHomeFileInput(id, text) {
    const input = element(id);
    if (!input || input.__homeFileStatus) return;
    const row = document.createElement('span');
    row.className = 'home-file-input-row';
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'secondary';
    button.textContent = text;
    const status = document.createElement('span');
    status.id = `${id}-visible-status`;
    status.className = 'home-file-input-status';
    status.setAttribute('role', 'status');
    button.setAttribute('aria-describedby', status.id);
    row.append(button, status);
    input.after(row);
    input.classList.add('home-localized-file-source');
    input.tabIndex = -1;
    input.__homeFileStatus = status;
    button.addEventListener('click', () => input.click());
    input.addEventListener('change', () => {
      refreshHomeFileStatus(input);
      if (input.files?.length) window.clearFieldError(button);
    });
    refreshHomeFileStatus(input);
  }

  function closeCreationConfigManagement() {
    releaseBoundEditorLoad(state.boundEditorLoad);
    state.editorLoadSequence += 1;
    state.pendingEditorDefaultsRevision = null;
    const modal = element('modal-creation-config-management');
    if (modal) modal.style.display = 'none';
  }

  function closeModelManagement() {
    const modal = element('modal-model-management');
    if (modal) modal.style.display = 'none';
  }

  function selectCreationConfigTab(tab) {
    const selected = ['models', 'visual', 'output', 'prompts'].includes(tab) ? tab : 'models';
    document.querySelectorAll('[data-creation-config-tab]').forEach(button => {
      const active = button.dataset.creationConfigTab === selected;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-selected', String(active));
      button.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll('[data-creation-config-panel]').forEach(panel => {
      panel.hidden = panel.dataset.creationConfigPanel !== selected;
    });
    const editorScroll = element('creation-config-editor-scroll');
    if (editorScroll) editorScroll.scrollTop = 0;
    if (selected === 'output') requestAnimationFrame(updateCreationConfigSubtitlePreview);
  }

  function updateLegacyPromptControls(project) {
    const details = element('creation-config-legacy-prompts');
    if (!details) return;
    const keys = Array.isArray(project?.legacy_prompt_modules) ? project.legacy_prompt_modules
      : project?.id && !project.creation_config?.package_id ? PROMPT_MODULES.map(([key]) => key) : [];
    let count = 0;
    PROMPT_MODULES.forEach(([key]) => {
      const button = element(`creation-config-legacy-${key}`);
      if (!button) return;
      button.hidden = !keys.includes(key);
      if (!button.hidden) count++;
    });
    details.open = false;
    details.hidden = !count;
  }

  function initCreationConfigManagementEvents() {
    document.addEventListener('ppt:workspace-opened', () => {
      state.workspaceEntry++;
      updateLegacyPromptControls(workspaceProject());
    });
    document.addEventListener('ppt:workspace-closed', () => {
      state.workspaceEntry++;
      updateLegacyPromptControls(null);
      if (element('modal-creation-config-management')?.style.display === 'flex') closeCreationConfigManagement();
    });
    const save = element('btn-create-creation-config');
    if (save && !element('btn-apply-project-config')) {
      const apply = document.createElement('button');
      apply.id = 'btn-apply-project-config';
      apply.type = 'button';
      apply.className = 'secondary';
      apply.textContent = '应用到当前项目';
      apply.hidden = true;
      apply.addEventListener('click', applyProjectPackage);
      save.before(apply);
    }
    const configEditor = element('modal-creation-config-management');
    const markDraftChanged = event => {
      if (event.target.matches('input, textarea, select')) {
        state.editorDraftRevision += 1;
        updateProjectBindingUI();
      }
    };
    configEditor?.addEventListener('input', markDraftChanged, true);
    configEditor?.addEventListener('change', markDraftChanged, true);
    buildStructuredEditor();
    renderConnectionSelectors();
    localizeHomeFileInput('creation-config-style-reference-files', '选择参考图');
    localizeHomeFileInput('model-form-comfyui-reference', '选择参考音频');
    localizeHomeFileInput('model-form-seed-audio-reference', '选择参考音频');
    const styleBody = document.querySelector('#modal-creation-config-style .creation-config-style-body');
    const styleFiles = element('creation-config-style-reference-files')?.closest('label');
    if (styleBody && styleFiles && !element('home-style-reference-jump')) {
      const jump = document.createElement('button');
      jump.id = 'home-style-reference-jump';
      jump.type = 'button';
      jump.className = 'secondary home-style-reference-jump';
      jump.textContent = '跳到参考图上传';
      jump.addEventListener('click', () => {
        styleFiles.scrollIntoView({ block: 'nearest' });
        styleFiles.querySelector('.home-file-input-row button')?.focus({ preventScroll: true });
      });
      styleBody.firstElementChild?.after(jump);
    }
    const referencePolicy = document.querySelector('.creation-config-policy-row');
    if (referencePolicy && !element('home-reference-policy-heading')) {
      const heading = document.createElement('h6');
      heading.id = 'home-reference-policy-heading';
      heading.className = 'home-reference-policy-heading';
      heading.textContent = '参考图使用方式';
      referencePolicy.before(heading);
      referencePolicy.setAttribute('aria-labelledby', heading.id);
    }
    const jsonEditor = document.querySelector('#modal-creation-config-management .creation-config-json-editor');
    jsonEditor?.addEventListener('toggle', () => {
      if (jsonEditor.open) requestAnimationFrame(() => element('creation-config-package-payload')?.scrollIntoView({ block: 'nearest' }));
    });
    const modelModal = element('modal-model-management');
    if (modelModal) new MutationObserver(() => {
      const trigger = state.creationConfigBindingTrigger;
      if (!trigger || modelModal.style.display !== 'none') return;
      state.creationConfigBindingTrigger = null;
      const config = element('modal-creation-config-management');
      if (config) config.style.display = 'flex';
      requestAnimationFrame(() => trigger.focus({ preventScroll: true }));
    }).observe(modelModal, { attributes: true, attributeFilter: ['style'] });
    element('btn-open-creation-config-management')?.addEventListener('click', openCreationConfigManagement);
    element('btn-open-model-management')?.addEventListener('click', openModelManagement);
    element('btn-creation-config-management-close')?.addEventListener('click', closeCreationConfigManagement);
    element('btn-model-management-close-icon')?.addEventListener('click', closeModelManagement);
    element('btn-model-management-refresh')?.addEventListener('click', refreshCreationConfigManagement);
    element('btn-create-creation-config')?.addEventListener('click', createCreationConfig);
    element('btn-cancel-creation-config-edit')?.addEventListener('click', discardCreationConfigChanges);
    element('btn-prepare-save-creation-config-as')?.addEventListener('click', saveCreationConfigAs);
    function bindTabs(selector, activate) {
      const tabs = [...document.querySelectorAll(selector)];
      tabs.forEach((button, index) => {
        button.addEventListener('click', () => activate(button));
        button.addEventListener('keydown', event => {
          const next = {
            ArrowRight: (index + 1) % tabs.length,
            ArrowLeft: (index + tabs.length - 1) % tabs.length,
            Home: 0,
            End: tabs.length - 1,
          }[event.key];
          if (next === undefined) return;
          event.preventDefault();
          activate(tabs[next]);
          tabs[next].focus({ preventScroll: true });
        });
      });
    }
    bindTabs('[data-creation-config-tab]', tab => selectCreationConfigTab(tab.dataset.creationConfigTab));
    bindTabs('[data-model-kind]', tab => selectModelKind(tab.dataset.modelKind));
    element('creation-config-image-style-cards')?.addEventListener('keydown', event => {
      const options = [...event.currentTarget.querySelectorAll('[role="radio"]')];
      const index = options.indexOf(event.target);
      if (index < 0) return;
      const next = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
      if (!next) return;
      event.preventDefault();
      options[(index + options.length + next) % options.length].click();
      event.currentTarget.querySelector('[aria-checked="true"]')
        ?.closest('.creation-config-image-style-item')?.scrollIntoView({ block: 'nearest' });
    });
    document.querySelectorAll('[data-creation-config-output]').forEach(input => {
      input.addEventListener('click', event => {
        if (document.querySelector('[data-creation-config-output]:checked')) return;
        // Cancel the native toggle so neither the UI nor the payload goes empty.
        event.preventDefault();
        window.showInlineNotice('至少保留一种输出格式。');
      });
    });
    selectCreationConfigTab('models');
    element('btn-creation-config-load-json')?.addEventListener('click', loadJsonIntoStructured);
    element('model-form-protocol')?.addEventListener('change', applyOpenAiCompatiblePreset);
    element('model-form-tts-provider')?.addEventListener('change', updateModelProviderPanels);
    element('creation-config-image-style-template')?.addEventListener('change', () => {
      updateImageStyleSummary();
      renderImageStyleCards();
    });
    element('btn-creation-config-create-style')?.addEventListener('click', createStyleForCreationConfig);
    element('btn-creation-config-style-close')?.addEventListener('click', closeCreationConfigStyleDialog);
    element('btn-creation-config-style-cancel')?.addEventListener('click', closeCreationConfigStyleDialog);
    element('btn-creation-config-style-submit')?.addEventListener('click', submitCreationConfigStyle);
    element('creation-config-style-reference-files')?.addEventListener('change', renderCreationConfigStyleReferencePreview);
    element('creation-config-subtitle-enabled')?.addEventListener('change', updateSubtitleControls);
    document.querySelectorAll('[data-creation-config-subtitle]').forEach(field => {
      field.addEventListener('input', updateCreationConfigSubtitlePreview);
      field.addEventListener('change', updateCreationConfigSubtitlePreview);
    });
    window.addEventListener('resize', updateCreationConfigSubtitlePreview);
    document.querySelectorAll('input[name="creation-config-automation-mode"]').forEach(input => {
      input.addEventListener('change', () => {
        updateAutomationControls();
        syncStructuredFieldsToJson();
      });
    });
    document.querySelectorAll('input[name="creation-config-reference-policy"]').forEach(input => {
      input.addEventListener('change', updateImageStyleSummary);
    });
    element('btn-model-form-comfyui-workflow')?.addEventListener('click', importComfyUiWorkflow);
    element('model-form-comfyui-workflow-file')?.addEventListener('change', importComfyUiWorkflow);
    element('btn-save-model')?.addEventListener('click', saveModel);
    element('btn-cancel-model-edit')?.addEventListener('click', cancelModelEdit);
    updateModelSetupForm();
    updateAutomationControls();
    const syncEditor = event => {
      try {
        const card = event?.target?.closest('[data-creation-prompt-module]');
        syncStructuredFieldsToJson(card?.dataset.creationPromptModule, event?.target?.dataset.binding);
        const status = element('creation-config-editing-status');
        if (status?.dataset.configError) {
          delete status.dataset.configError;
          status.textContent = state.editingPackageId ? '使用此配置包的项目下次生成时生效。' : '';
          status.hidden = !state.editingPackageId;
          updateProjectBindingUI();
        }
      } catch (error) {
        const status = element('creation-config-editing-status');
        if (status) {
          status.dataset.configError = 'true';
          status.hidden = false;
          status.textContent = error?.message || '配置内容格式不正确。';
        }
      }
    };
    element('creation-config-structured-editor')?.addEventListener('input', syncEditor);
    element('creation-config-structured-editor')?.addEventListener('change', syncEditor);
    document.querySelectorAll('input[name="creation-config-layout-mode"]').forEach(input => {
      input.addEventListener('change', () => {
        const slideTitleToggle = element('creation-config-slide-title-enabled');
        if (slideTitleToggle) {
          slideTitleToggle.checked = input.value !== 'open_canvas';
        }
        syncEditor();
      });
    });
    element('modal-creation-config-management')?.addEventListener('click', event => {
      if (event.target?.id === 'modal-creation-config-management' && !event.target.hasAttribute('aria-busy')) closeCreationConfigManagement();
    });
    element('modal-creation-config-style')?.addEventListener('click', event => {
      if (event.target?.id === 'modal-creation-config-style' && !event.target.hasAttribute('aria-busy')) closeCreationConfigStyleDialog();
    });
    element('modal-model-management')?.addEventListener('click', event => {
      if (event.target?.id === 'modal-model-management' && !event.target.hasAttribute('aria-busy')) closeModelManagement();
    });
    resetCreationConfigEditor();
  }

  window.resetCreationConfigForAccount = resetCreationConfigForAccount;
  window.openCreationConfigManagement = openCreationConfigManagement;
  window.openModelManagement = openModelManagement;
  window.closeCreationConfigManagement = closeCreationConfigManagement;
  window.refreshCreationConfigManagement = refreshCreationConfigManagement;
  window.initCreationConfigManagementEvents = initCreationConfigManagementEvents;
})();
