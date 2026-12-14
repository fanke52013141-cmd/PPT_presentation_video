// Step 3 image-generation Prompt loading, preview, editing, reset, and persistence.
// Image grid state lives in images.js; shared modal and API utilities live in ui_foundation.js / workflow_state.js / api_client.js.

let step3PromptReadRevision = 0;

window.invalidateStep3PromptCache = function invalidateStep3PromptCache() {
  step3PromptReadRevision++;
  slidePrompts = [];
  step3BatchPrompt = '';
};

async function refreshStep3Prompts(options = {}) {
  const operation = step3WorkspaceOperation();
  if (!step3OperationIsCurrent(operation)) return [];
  const expected = ++step3PromptReadRevision;
  const promptRes = await API.get(`/api/projects/${operation.projectId}/steps/3/prompts`);
  if (expected !== step3PromptReadRevision || !step3OperationIsCurrent(operation)) return [];
  if (promptRes.success) {
    slidePrompts = promptRes.prompts || [];
    step3BatchPrompt = promptRes.batch_prompt || '';
  }
  if (options.updateOpenEditor) {
    const currentSlideId = document.getElementById('step3-slide-id-label')?.innerText;
    const promptInput = document.getElementById('step3-prompt-input');
    const promptInfo = slidePrompts.find(item => item.slide_id === currentSlideId);
    if (promptInput && promptInfo && currentSlideId && currentSlideId !== '--') {
      promptInput.value = promptInfo.prompt || '';
    }
  }
  return slidePrompts;
}

function currentStep3PromptInfo() {
  const openSlideId = document.getElementById('step3-slide-id-label')?.innerText;
  const fallbackSlideId = state.slides?.[state.activeSlideIndex]?.slide_id || step3ImageOrder?.[0]?.slide_id;
  const slideId = openSlideId && openSlideId !== '--' ? openSlideId : fallbackSlideId;
  return slidePrompts.find(item => item.slide_id === slideId) || slidePrompts[0] || null;
}

function updateStep3PromptFullPreview() {
  const settings = state.step3PromptSettings || {};
  const systemContent = document.getElementById('step3-image-system-prompt')?.value || '';
  const promptInfo = currentStep3PromptInfo();
  const inputPreview = document.getElementById('step3-image-input-preview');
  const fullPreview = document.getElementById('step3-image-full-prompt');
  const protectedPreview = document.getElementById('step3-image-protected-rules');
  const slidePrompt = String(promptInfo?.slide_prompt || '').trim();
  if (inputPreview) {
    const jsonStart = slidePrompt.indexOf('{');
    inputPreview.value = jsonStart >= 0
      ? slidePrompt.slice(jsonStart)
      : JSON.stringify(settings.current_input || settings.input_example || {}, null, 2);
  }
  if (fullPreview) {
    const ipSegment = String(promptInfo?.ip_prompt_segment ?? settings.ip_prompt_segment ?? '').trim();
    const parts = [
      '=== 图片生成 System Content ===',
      systemContent.trim(),
      '=== 当前生效的图片风格 ===',
      String(settings.style_content || '').trim(),
    ];
    if (ipSegment) {
      parts.push('=== IP 形象融入要求 ===', ipSegment);
    }
    parts.push(
      '=== 当前 Slide 输入 ===',
      slidePrompt || `最小单页输入：\n${JSON.stringify(settings.current_input || settings.input_example || {}, null, 2)}`,
      String(settings.protected_rules || '').trim(),
    );
    fullPreview.value = parts.filter(Boolean).join('\n\n');
  }
  if (protectedPreview) protectedPreview.value = String(settings.protected_rules || '').trim();
}

function prepareStep3PromptLayout(modal) {
  const scroll = modal.querySelector('.config-editor-scroll');
  if (!scroll || modal.dataset.earlyPromptLayout) return;
  modal.dataset.earlyPromptLayout = 'true';
  const header = scroll.querySelector('.prompt-title-row');
  header.classList.add('early-prompt-header');
  scroll.before(header);
  scroll.querySelectorAll('label:has(textarea[readonly])').forEach(field => {
    const details = document.createElement('details');
    details.className = 'early-prompt-section';
    const summary = document.createElement('summary');
    summary.textContent = field.querySelector('span').textContent;
    field.before(details);
    details.append(summary, field);
  });
}

async function openStep3PromptSettingsModal() {
  if (!state.currentProject?.id) return;
  const modal = document.getElementById('modal-step3-prompt-settings');
  prepareStep3PromptLayout(modal);
  const systemInput = document.getElementById('step3-image-system-prompt');
  const inputPreview = document.getElementById('step3-image-input-preview');
  const fullPreview = document.getElementById('step3-image-full-prompt');
  const protectedPreview = document.getElementById('step3-image-protected-rules');
  const session = beginEarlyDialog(modal, '.config-editor-scroll',
    '#btn-step3-prompt-save, #btn-step3-prompt-reset', openStep3PromptSettingsModal);
  modal.querySelectorAll('details').forEach(section => { section.open = false; });
  clearFieldError(systemInput);
  systemInput.value = '';
  inputPreview.value = '';
  fullPreview.value = '';
  if (protectedPreview) protectedPreview.value = '';
  try {
    const [result] = await Promise.all([
      API.get(`/api/projects/${state.currentProject.id}/steps/3/prompt-settings`),
      refreshStep3Prompts(),
    ]);
    if (!session.current()) return;
    if (!result.prompts) return session.failed();
    state.step3PromptSettings = result.prompts;
    systemInput.value = state.step3PromptSettings.system_content || '';
    updateStep3PromptFullPreview();
    session.ready();
  } catch (error) {
    session.failed();
  }
}

function closeStep3PromptSettingsModal() {
  const modal = document.getElementById('modal-step3-prompt-settings');
  if (modal) modal.style.display = 'none';
}

function resetStep3PromptSettings() {
  const input = document.getElementById('step3-image-system-prompt');
  if (!input) return;
  clearFieldError(input);
  input.value = state.step3PromptSettings?.default_system_content || '';
  updateStep3PromptFullPreview();
  showToast('已恢复默认内容，保存后生效');
}

async function saveStep3PromptSettings() {
  const session = editableEarlyDialog(document.getElementById('modal-step3-prompt-settings'));
  if (!session) return;
  const input = document.getElementById('step3-image-system-prompt');
  const systemContent = input.value.trim();
  if (!systemContent) return showFieldError(input, '请填写图片生成提示词。');
  session.busy(true);
  try {
    const result = await API.put(
      `/api/projects/${state.currentProject.id}/steps/3/prompt-settings`,
      { prompts: { system_content: systemContent } },
    );
    if (!session.current()) return;
    state.step3PromptSettings = result.prompts || {};
    await refreshStep3Prompts({ updateOpenEditor: true });
    if (!session.current()) return;
    closeStep3PromptSettingsModal();
    showToast('图片生成 Prompt 已保存');
  } finally {
    session.busy(false);
  }
}

window.refreshStep3Prompts = refreshStep3Prompts;

