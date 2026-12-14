// Step 2 Prompt editor and reusable Prompt-template management.
// Shared state, API helpers, and modal utilities are provided by ui_foundation.js / workflow_state.js / api_client.js.

let step2PromptOwner = null;

function isActiveStep2Prompt(owner) {
  return owner && owner === step2PromptOwner
    && isCurrentWorkspaceProject(owner.projectId, owner.sessionVersion);
}

async function openStoryboardRulesModal(mode = 'script') {
  if (!state.currentProject?.id) return;
  const owner = { projectId: state.currentProject.id, sessionVersion: workspaceNavigationVersion };
  step2PromptOwner = owner;
  const modal = document.getElementById('modal-storyboard-rules');
  bindStep2PromptEditor(modal);
  state.activeStep2PromptMode = mode === 'visual' ? 'visual' : 'script';
  let promptRes, templateRes;
  try {
    [promptRes, templateRes] = await Promise.all([
      API.get(`/api/projects/${owner.projectId}/steps/2/prompts`),
      API.get('/api/step2-prompt-templates'),
    ]);
  } catch {
    return; // API client shows the failure; never open with an earlier project's fields.
  }
  if (!isActiveStep2Prompt(owner)) return;
  state.step2PromptTemplates = Array.isArray(templateRes.templates) ? templateRes.templates : [];
  state.selectedStep2PromptTemplateId = '';
  state.step2PromptCreating = false;
  renderStep2PromptEditor(promptRes);
  renderStep2PromptTemplateOptions('');
  renderStep2PromptTemplateCreation();
  selectPromptTab(modal.querySelector('#step2-tab-system'));
  modal.querySelector('#btn-step2-prompts-save').disabled = false;
  modal.style.display = 'flex';
  modal.querySelector('.config-editor-scroll').scrollTop = 0;
  modal.querySelectorAll('textarea').forEach(field => { field.scrollTop = 0; });
}

function selectPromptTab(tab) {
  for (const button of tab.parentElement.querySelectorAll('[role="tab"]')) {
    const selected = button === tab;
    button.setAttribute('aria-selected', String(selected));
    button.tabIndex = selected ? 0 : -1;
    document.getElementById(button.getAttribute('aria-controls')).hidden = !selected;
  }
}

function bindStep2PromptEditor(modal) {
  if (modal.dataset.promptEditorBound) return;
  modal.dataset.promptEditorBound = 'true';
  modal.querySelector('#btn-storyboard-rules-close').addEventListener('click', closeStoryboardRulesModal);
  bindPromptTabs(modal);
}

function bindPromptTabs(modal) {
  if (modal.dataset.promptTabsBound) return;
  modal.dataset.promptTabsBound = 'true';
  const tabs = [...modal.querySelectorAll('.prompt-editor-tabs [role="tab"]')];
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => selectPromptTab(tab));
    tab.addEventListener('keydown', event => {
      const next = {
        ArrowLeft: (index + tabs.length - 1) % tabs.length,
        ArrowRight: (index + 1) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      }[event.key];
      if (!Number.isInteger(next)) return;
      event.preventDefault();
      selectPromptTab(tabs[next]);
      tabs[next].focus();
    });
  });
}

function step2PromptModeLabel(mode = state.activeStep2PromptMode) {
  return mode === 'visual' ? '可视化 Prompt' : '演讲稿 Prompt';
}

function composeStep2FullPrompt(systemContent, outputExample) {
  const system = String(systemContent || '').trim();
  const example = String(outputExample || '').trim();
  return example ? `${system}\n\n<OutputExample>\n${example}\n</OutputExample>` : system;
}

function updateStep2FullPromptPreviews() {
  const scriptFull = document.getElementById('step2-script-full-prompt');
  const visualFull = document.getElementById('step2-visual-full-prompt');
  if (scriptFull) {
    scriptFull.value = composeStep2FullPrompt(
      document.getElementById('step2-script-system-prompt')?.value,
      document.getElementById('step2-script-output-example')?.value,
    );
  }
  if (visualFull) {
    visualFull.value = composeStep2FullPrompt(
      document.getElementById('step2-visual-system-prompt')?.value,
      document.getElementById('step2-visual-output-example')?.value,
    );
  }
}

function renderStep2PromptEditor(promptRes = {}) {
  const prompts = promptRes.prompts || {};
  const setValue = (id, value) => {
    const element = document.getElementById(id);
    if (element) element.value = value || '';
  };
  setValue('step2-script-system-prompt', prompts.script_system);
  setValue('step2-script-output-example', prompts.script_output_example);
  setValue('step2-visual-system-prompt', prompts.visual_system);
  setValue('step2-visual-output-example', prompts.visual_output_example);
  setValue('step2-script-full-prompt', promptRes.composed?.script_system_content);
  setValue('step2-visual-full-prompt', promptRes.composed?.visual_system_content);
  updateStep2FullPromptPreviews();
  const mode = state.activeStep2PromptMode === 'visual' ? 'visual' : 'script';
  const title = document.getElementById('storyboard-prompt-modal-title');
  const helpButton = document.getElementById('step2-prompt-help');
  if (title) title.textContent = step2PromptModeLabel(mode);
  if (helpButton) helpButton.dataset.promptHelp = mode === 'visual' ? 'step2-visual' : 'step2-script';
  for (const field of document.querySelectorAll('#modal-storyboard-rules [data-prompt-mode]')) {
    field.hidden = field.dataset.promptMode !== mode;
  }
  renderStep2PromptTemplateOptions();
}

function step2PromptFormPayloadForMode(mode = state.activeStep2PromptMode) {
  if (mode === 'visual') {
    return {
      prompt_type: 'visual',
      visual_system: document.getElementById('step2-visual-system-prompt')?.value || '',
      visual_output_example: document.getElementById('step2-visual-output-example')?.value || '',
    };
  }
  return {
    prompt_type: 'script',
    script_system: document.getElementById('step2-script-system-prompt')?.value || '',
    script_output_example: document.getElementById('step2-script-output-example')?.value || '',
  };
}

function applyStep2PromptTemplate(template) {
  if (!template?.prompts) return;
  const prompts = template.prompts;
  if (template.prompt_type === 'visual') {
    const system = document.getElementById('step2-visual-system-prompt');
    const example = document.getElementById('step2-visual-output-example');
    if (system) system.value = prompts.visual_system || '';
    if (example) example.value = prompts.visual_output_example || '';
  } else {
    const system = document.getElementById('step2-script-system-prompt');
    const example = document.getElementById('step2-script-output-example');
    if (system) system.value = prompts.script_system || '';
    if (example) example.value = prompts.script_output_example || '';
  }
  updateStep2FullPromptPreviews();
}

function renderStep2PromptTemplateOptions(selectedId = state.selectedStep2PromptTemplateId || '') {
  const mode = state.activeStep2PromptMode === 'visual' ? 'visual' : 'script';
  const select = document.getElementById('step2-prompt-template-select');
  if (!select) return;
  const templates = (state.step2PromptTemplates || []).filter(template => template.prompt_type === mode);
  select.innerHTML = [
    `<option value="">当前 ${escHtml(step2PromptModeLabel(mode))}</option>`,
    ...templates.map(template =>
      `<option value="${escHtml(template.id)}">${escHtml(template.name)}${template.built_in ? ' · 内置' : ''}</option>`
    ),
  ].join('');
  select.value = templates.some(template => template.id === selectedId) ? selectedId : '';
  state.selectedStep2PromptTemplateId = select.value || '';
  updateStep2PromptTemplateDeleteButton();
}

function renderStep2PromptTemplateCreation() {
  const panel = document.getElementById('step2-prompt-template-create-panel');
  if (panel) panel.style.display = state.step2PromptCreating ? 'grid' : 'none';
  document.getElementById('btn-step2-prompt-template-new').setAttribute('aria-expanded', String(state.step2PromptCreating));
  clearFieldError(document.getElementById('step2-prompt-template-name'));
}

function beginStep2PromptTemplateCreation() {
  state.step2PromptCreating = true;
  state.selectedStep2PromptTemplateId = '';
  const select = document.getElementById('step2-prompt-template-select');
  const nameInput = document.getElementById('step2-prompt-template-name');
  if (select) select.value = '';
  window.refreshPptSelectMenus?.();
  if (nameInput) nameInput.value = '';
  updateStep2PromptTemplateDeleteButton();
  renderStep2PromptTemplateCreation();
  nameInput?.focus();
}

function cancelStep2PromptTemplateCreation() {
  state.step2PromptCreating = false;
  const nameInput = document.getElementById('step2-prompt-template-name');
  if (nameInput) nameInput.value = '';
  if (document.getElementById('step2-prompt-template-create-panel')?.contains(document.activeElement)) {
    document.getElementById('btn-step2-prompt-template-new').focus();
  }
  renderStep2PromptTemplateCreation();
}

function selectedStep2PromptTemplate() {
  const templateId = document.getElementById('step2-prompt-template-select')?.value || state.selectedStep2PromptTemplateId || '';
  return (state.step2PromptTemplates || []).find(template => template.id === templateId) || null;
}

function updateStep2PromptTemplateDeleteButton() {
  const button = document.getElementById('btn-step2-prompt-template-delete');
  if (!button) return;
  const template = selectedStep2PromptTemplate();
  button.disabled = !template || !!template.built_in;
  button.hidden = button.disabled;
  document.getElementById('btn-step2-prompt-template-load').disabled = !template;
}

async function refreshStep2PromptTemplates(selectedId = '') {
  const res = await API.get('/api/step2-prompt-templates');
  state.step2PromptTemplates = Array.isArray(res.templates) ? res.templates : [];
  renderStep2PromptTemplateOptions(selectedId);
  return state.step2PromptTemplates;
}

async function loadSelectedStep2PromptTemplate() {
  const template = selectedStep2PromptTemplate();
  if (!template) {
    showToast('请选择一个 Prompt 模板。');
    return;
  }
  const owner = step2PromptOwner;
  const res = await API.get(`/api/step2-prompt-templates/${encodeURIComponent(template.id)}`);
  if (!isActiveStep2Prompt(owner) || selectedStep2PromptTemplate()?.id !== template.id) return;
  if (res.success && res.template) {
    cancelStep2PromptTemplateCreation();
    applyStep2PromptTemplate(res.template);
    state.selectedStep2PromptTemplateId = res.template.id;
    renderStep2PromptTemplateOptions(res.template.id);
    showToast(`已载入 ${step2PromptModeLabel()} 模板“${res.template.name}”。`);
  }
}

async function saveStep2PromptTemplate() {
  if (!state.step2PromptCreating) {
    beginStep2PromptTemplateCreation();
    return;
  }
  const name = document.getElementById('step2-prompt-template-name')?.value.trim();
  if (!name) {
    showFieldError(document.getElementById('step2-prompt-template-name'), '请填写模板名称。');
    return;
  }
  const payload = {
    name,
    ...step2PromptFormPayloadForMode(),
  };
  const owner = step2PromptOwner;
  const res = await API.post('/api/step2-prompt-templates', payload);
  if (!isActiveStep2Prompt(owner) || !state.step2PromptCreating) return;
  if (res.success) {
    state.step2PromptTemplates = res.templates || [];
    cancelStep2PromptTemplateCreation();
    renderStep2PromptTemplateOptions(res.template?.id || '');
    showToast(`模板“${res.template?.name || name}”已保存。`);
  }
}

async function deleteSelectedStep2PromptTemplate() {
  const template = selectedStep2PromptTemplate();
  if (!template) {
    showToast('请选择要删除的 Prompt 模板。');
    return;
  }
  if (template.built_in) {
    showToast('内置模板不能删除。');
    return;
  }
  const owner = step2PromptOwner;
  const confirmed = await confirmAction('删除 Prompt 模板', `确定删除模板“${template.name}”吗？删除后该模板无法恢复。`, { danger: true });
  if (!confirmed || !isActiveStep2Prompt(owner)) return;
  const res = await API.delete(`/api/step2-prompt-templates/${encodeURIComponent(template.id)}`);
  if (!isActiveStep2Prompt(owner)) return;
  if (res.success) {
    state.step2PromptTemplates = res.templates || [];
    state.selectedStep2PromptTemplateId = '';
    const nameInput = document.getElementById('step2-prompt-template-name');
    if (nameInput) nameInput.value = '';
    renderStep2PromptTemplateOptions();
    document.getElementById('btn-step2-prompt-template-new').focus();
    showToast(`模板“${template.name}”已删除。`);
  }
}

async function saveStep2Prompts() {
  const owner = step2PromptOwner;
  const save = document.getElementById('btn-step2-prompts-save');
  if (!isActiveStep2Prompt(owner) || save.disabled) return;
  const payload = {
    script_system: document.getElementById('step2-script-system-prompt')?.value || '',
    script_output_example: document.getElementById('step2-script-output-example')?.value || '',
    visual_system: document.getElementById('step2-visual-system-prompt')?.value || '',
    visual_output_example: document.getElementById('step2-visual-output-example')?.value || '',
  };
  save.disabled = true;
  try {
    const res = await API.put(`/api/projects/${owner.projectId}/steps/2/prompts`, payload);
    if (!isActiveStep2Prompt(owner) || !res.success) return;
    closeStoryboardRulesModal();
    showToast('提示词已保存。');
  } catch {
    // Preserve the current tab and edits on failure; API client reports the error.
  } finally {
    if (step2PromptOwner === owner) save.disabled = false;
  }
}

function closeStoryboardRulesModal() {
  step2PromptOwner = null;
  cancelStep2PromptTemplateCreation();
  document.getElementById('modal-storyboard-rules').style.display = 'none';
}

