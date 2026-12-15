// Step 1 article import, topic generation, editing, and prompt settings.

const step1ProjectDrafts = new Map();
const step1GenerationOwners = new Map();
let step1GenerateButtonMarkup = null;
let step1PromptOwner = null;
let step1RenderedProject = null;

function step1DraftFor(projectId = state.currentProject?.id) {
  if (!projectId) return null;
  if (!step1ProjectDrafts.has(projectId)) {
    step1ProjectDrafts.set(projectId, { text: '', savedText: '', topic: '', mode: 'article', revision: 0, pending: null });
  }
  return step1ProjectDrafts.get(projectId);
}

function setStep1DraftText(draft, text) {
  if (draft.text !== text) {
    draft.text = text;
    draft.revision++;
  }
}

function recordStep1ArticleInput() {
  const text = syncStep1MarkdownToSource();
  if (step1RenderedProject === state.currentProject?.id) {
    const draft = step1DraftFor();
    if (draft) setStep1DraftText(draft, text);
  }
  return text;
}

function recordStep1TopicInput(topic) {
  const draft = step1DraftFor();
  if (draft && draft.topic !== topic) {
    draft.topic = topic;
    draft.revision++;
  }
}

function showStep1ArticleDraft(draft) {
  const source = document.getElementById('step1-article-input');
  source.value = draft.text;
  renderStep1MarkdownEditor(draft.text);
  autoResizeTextarea(source);
}

function hasUnsavedStep1Draft() {
  const draft = step1ProjectDrafts.get(state.currentProject?.id);
  return !!draft && draft.text !== draft.savedText;
}

async function guardStep1DraftBeforeLeaving() {
  if (state.currentStep !== 1 || !hasUnsavedStep1Draft()) return true;
  return confirmAction('文章尚未保存', '可以保留当前窗口的草稿后离开；返回本项目可继续编辑。正式保存请使用“进入分镜规划”。', {
    confirm: '保留草稿并离开', cancel: '继续编辑',
  });
}
window.guardStep1DraftBeforeLeaving = guardStep1DraftBeforeLeaving;

function appendStep1InlineMarkdown(target, text) {
  const parts = String(text ?? '').split(/(\*\*[^*]+\*\*|`[^`]+`)/g);
  parts.forEach(part => {
    if (!part) return;
    if (part.startsWith('**') && part.endsWith('**')) {
      const strong = document.createElement('strong');
      strong.textContent = part.slice(2, -2);
      target.appendChild(strong);
    } else if (part.startsWith('`') && part.endsWith('`')) {
      const code = document.createElement('code');
      code.textContent = part.slice(1, -1);
      target.appendChild(code);
    } else {
      target.appendChild(document.createTextNode(part));
    }
  });
}

function renderStep1MarkdownEditor(markdown) {
  const editor = document.getElementById('step1-markdown-editor');
  if (!editor) return;
  editor.replaceChildren();
  const lines = String(markdown ?? '').replace(/\r\n?/g, '\n').split('\n');
  let previousWasBlank = false;
  lines.forEach(line => {
    if (!line.trim()) {
      if (previousWasBlank || (editor.childNodes.length === 0 && lines.length === 1)) return;
      const spacer = document.createElement('div');
      spacer.className = 'step1-md-spacer';
      spacer.dataset.markdownBlock = 'spacer';
      spacer.appendChild(document.createElement('br'));
      editor.appendChild(spacer);
      previousWasBlank = true;
      return;
    }
    previousWasBlank = false;

    const block = document.createElement('div');
    let prefix = '';
    let body = line;
    let type = 'paragraph';
    const heading = line.match(/^(#{1,2})\s+(.*)$/);
    const list = line.match(/^\s*[-*+]\s+(.*)$/);
    if (heading) {
      type = heading[1].length === 1 ? 'h1' : 'h2';
      prefix = `${heading[1]} `;
      body = heading[2];
    } else if (list) {
      type = 'list';
      prefix = '- ';
      body = list[1];
    }
    block.className = `step1-md-block step1-md-${type}`;
    block.dataset.markdownBlock = type;
    if (prefix) {
      const marker = document.createElement('span');
      marker.className = 'step1-markdown-marker';
      marker.dataset.markdownPrefix = prefix;
      marker.setAttribute('contenteditable', 'false');
      marker.setAttribute('aria-hidden', 'true');
      if (type !== 'list') marker.textContent = prefix.trim();
      block.appendChild(marker);
    }
    const content = document.createElement('span');
    content.className = 'step1-md-content';
    appendStep1InlineMarkdown(content, body);
    block.appendChild(content);
    editor.appendChild(block);
  });
  if (!String(markdown ?? '').trim()) editor.replaceChildren();
  updateStep1TopicArticleMeta(markdown);
}

function serializeStep1InlineMarkdown(node) {
  if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
  if (node.nodeType !== Node.ELEMENT_NODE) return '';
  if (node.classList?.contains('step1-markdown-marker')) return '';
  if (node.tagName === 'BR') return '\n';
  const children = Array.from(node.childNodes).map(serializeStep1InlineMarkdown).join('');
  if (node.tagName === 'STRONG' || node.tagName === 'B') return `**${children}**`;
  if (node.tagName === 'CODE') return `\`${children}\``;
  if (node.tagName === 'DIV' || node.tagName === 'P' || node.tagName === 'LI') return `${children}\n`;
  return children;
}

function syncStep1MarkdownToSource() {
  const editor = document.getElementById('step1-markdown-editor');
  const source = document.getElementById('step1-article-input');
  if (!source) return '';
  if (!editor) return source.value || '';
  const markdown = Array.from(editor.childNodes).map(node => {
    if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    if (node.classList.contains('step1-md-spacer')) return '';
    const marker = node.querySelector('.step1-markdown-marker');
    const clone = node.cloneNode(true);
    clone.querySelectorAll('.step1-markdown-marker').forEach(element => element.remove());
    const body = serializeStep1InlineMarkdown(clone).replace(/\n+$/g, '');
    return `${marker?.dataset.markdownPrefix || ''}${body}`;
  }).join('\n').replace(/[\t ]+\n/g, '\n');
  source.value = markdown;
  updateStep1TopicArticleMeta(markdown);
  return markdown;
}

let step1ImportOwner = null;

function step1ImportInProgress() {
  return !!step1ImportOwner && isCurrentWorkspaceProject(step1ImportOwner.projectId, step1ImportOwner.sessionVersion);
}

function updateStep1TopicArticleMeta(markdown = document.getElementById('step1-article-input')?.value || '') {
  const count = document.getElementById('step1-article-count');
  const copyButton = document.getElementById('step1-copy-article');
  const content = String(markdown).trim();
  if (count) count.textContent = content ? `已有文章 · ${content.length} 字符` : '待生成';
  if (copyButton) copyButton.disabled = !content;
  const submit = document.getElementById('step1-btn-submit');
  const generate = document.getElementById('step1-btn-generate-video');
  const hint = document.getElementById('step1-empty-hint');
  const saving = step1ImportInProgress();
  const launching = generate?.dataset.busy === 'true';
  if (submit) {
    submit.disabled = !content || saving || launching;
    submit.setAttribute('aria-busy', String(saving));
  }
  if (generate) {
    generate.disabled = !content || saving || launching || generate.dataset.blocked === 'true'
      || step1GenerationOwners.has(state.currentProject?.id);
    generate.setAttribute('aria-busy', String(saving || launching));
  }
  if (hint) {
    hint.hidden = !!content && !saving;
    hint.textContent = saving ? '保存中…' : state.articleInputMode === 'topic' ? '先输入话题并生成文章' : '先粘贴或输入文章';
  }
}

async function copyStep1Article() {
  const content = syncStep1MarkdownToSource().trim();
  if (!content) return;
  try {
    await navigator.clipboard.writeText(content);
    showToast('文章已复制');
  } catch (error) {
    showToast('复制失败，请检查浏览器剪贴板权限');
  }
}

function pasteStep1PlainText(event) {
  const text = event.clipboardData?.getData('text/plain');
  if (text == null) return;
  event.preventDefault();
  if (document.queryCommandSupported?.('insertText')) {
    document.execCommand('insertText', false, text);
  } else {
    const selection = window.getSelection();
    if (!selection?.rangeCount) return;
    const range = selection.getRangeAt(0);
    range.deleteContents();
    range.insertNode(document.createTextNode(text));
    range.collapse(false);
    selection.removeAllRanges();
    selection.addRange(range);
  }
  recordStep1ArticleInput();
}

function renderStep1GenerateButton() {
  const button = document.getElementById('step1-btn-generate-article');
  if (!button) return;
  if (step1GenerateButtonMarkup === null) step1GenerateButtonMarkup = button.innerHTML;
  const pending = step1GenerationOwners.has(state.currentProject?.id);
  button.disabled = pending;
  button.innerHTML = pending ? '生成中…' : step1GenerateButtonMarkup;
  updateStep1TopicArticleMeta();
}

async function loadStep1Data() {
  renderPageTaskState(document.getElementById('step1-editor-shell'), 'article', null, '');
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  if (!projectId) return;
  const draft = step1DraftFor(projectId);
  step1RenderedProject = projectId;
  const topicInput = document.getElementById('step1-topic-input');
  if (topicInput) {
    topicInput.value = draft.topic;
    const count = document.getElementById('step1-topic-character-count');
    if (count) count.textContent = `${draft.topic.length} / ${topicInput.maxLength}`;
  }
  showStep1ArticleDraft(draft);
  setStep1Mode(draft.mode);
  renderStep1GenerateButton();
  const requestRevision = draft.revision;
  const statusHint = document.getElementById('step1-status-hint');
  if (statusHint) statusHint.innerText = draft.text !== draft.savedText ? '未保存草稿' : '';
  const result = await API.get(`/api/projects/${projectId}/steps/1/result`);
  if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
  const serverText = result.success ? result.brief?.content || '' : '';
  const pristine = draft.revision === requestRevision && draft.text === draft.savedText;
  draft.savedText = serverText;
  if (pristine) {
    setStep1DraftText(draft, serverText);
    showStep1ArticleDraft(draft);
  }
  document.getElementById('step1-res-title').value = result.brief?.title || '';
  document.getElementById('step1-res-summary').value = result.brief?.summary || '';
  document.getElementById('step1-result-box').style.display = 'none';
  if (statusHint) statusHint.innerText = draft.text !== draft.savedText
    ? '未保存草稿'
    : result.commit_pending ? '文章内容已写入，分镜状态尚未更新。请重试保存。'
      : result.success ? '文章已保存，可以继续修改' : '';
}

function setStep1Mode(mode) {
  const normalized = mode === 'topic' ? 'topic' : 'article';
  state.articleInputMode = normalized;
  const draft = step1DraftFor();
  if (draft) draft.mode = normalized;
  document.querySelectorAll('[data-step1-mode]').forEach(button => {
    const active = button.dataset.step1Mode === normalized;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  const modeSwitch = document.querySelector('#step-panel-1 .step1-mode-switch');
  if (modeSwitch) modeSwitch.dataset.activeMode = normalized;
  const importView = document.getElementById('step1-import-view');
  const topicView = document.getElementById('step1-topic-view');
  document.querySelector('#step-panel-1 .step1-content-card')?.classList.toggle('is-topic', normalized === 'topic');
  const editorShell = document.getElementById('step1-editor-shell');
  if (normalized !== 'topic' && editorShell?.querySelector?.('[data-page-task-key="article"][data-task-state="error"]')) {
    renderPageTaskState(editorShell, 'article', null, '');
  }
  const topicEditorSlot = document.getElementById('step1-topic-editor-slot');
  const editorTarget = normalized === 'topic' ? topicEditorSlot : importView;
  if (editorShell && editorTarget && editorShell.parentElement !== editorTarget) {
    editorTarget.appendChild(editorShell);
  }
  if (importView) importView.style.display = normalized === 'article' ? 'flex' : 'none';
  if (topicView) topicView.style.display = normalized === 'topic' ? 'flex' : 'none';
  updateStep1TopicArticleMeta();
}

function bindStep1TopicField() {
  const input = document.getElementById('step1-topic-input');
  const submit = document.getElementById('step1-btn-submit');
  if (submit && !document.getElementById('step1-empty-hint')) {
    const hint = document.createElement('span');
    hint.id = 'step1-empty-hint';
    submit.before(hint);
    submit.setAttribute('aria-describedby', hint.id);
    updateStep1TopicArticleMeta();
  }
  if (!input || input.dataset.counterBound) return;
  input.dataset.counterBound = 'true';
  const count = document.createElement('span');
  count.id = 'step1-topic-character-count';
  count.className = 'step1-topic-character-count';
  input.after(count);
  input.setAttribute('aria-describedby', count.id);
  const update = () => { count.textContent = `${input.value.length} / ${input.maxLength}`; };
  input.addEventListener('input', update);
  update();
}
document.addEventListener?.('DOMContentLoaded', bindStep1TopicField);

function ensureArticleSystemContentModal() {
  let modal = document.getElementById('modal-article-system-content');
  if (modal) return modal;
  modal = document.createElement('div');
  modal.id = 'modal-article-system-content';
  modal.className = 'modal-overlay';
  modal.style.display = 'none';
  modal.innerHTML = `
    <div class="modal-content config-editor-modal prompt-editor-modal" role="dialog" aria-modal="true" aria-labelledby="article-system-heading">
      <header class="prompt-title-row early-prompt-header" data-dialog-header>
        <h3 id="article-system-heading" class="highlight-title">话题生成文章</h3>
        <button class="prompt-help-button" type="button" data-prompt-help="article" aria-label="查看话题生成文章的输入输出示例">?</button>
        <button id="btn-article-system-x" class="icon-button" type="button" aria-label="关闭">×</button>
      </header>
      <div class="config-editor-scroll" data-dialog-body>
        <div class="prompt-editor-intro">
          <label for="article-generation-system-content">系统提示词</label>
          <p id="article-generation-scope" class="prompt-editor-note" role="status"></p>
        </div>
        <textarea id="article-generation-system-content" rows="10" aria-describedby="article-generation-scope" spellcheck="false"></textarea>
      </div>
      <footer class="config-editor-actions" data-dialog-footer>
        <button id="btn-article-system-cancel" class="secondary" type="button">取消</button>
        <button id="btn-article-system-save" class="success" type="button">保存为系统默认</button>
      </footer>
    </div>`;
  document.body.appendChild(modal);
  const close = () => {
    step1PromptOwner = null;
    modal.style.display = 'none';
  };
  modal.addEventListener('click', event => {
    if (event.target === modal) close();
  });
  modal.querySelector('#btn-article-system-cancel').addEventListener('click', close);
  modal.querySelector('#btn-article-system-x').addEventListener('click', close);
  modal.querySelector('#btn-article-system-save').addEventListener('click', async () => {
    const button = modal.querySelector('#btn-article-system-save');
    const owner = step1PromptOwner;
    if (!owner?.editable || !isCurrentWorkspaceProject(owner.projectId, owner.sessionVersion)) return;
    const textarea = modal.querySelector('#article-generation-system-content');
    const systemContent = textarea.value.trim();
    if (!systemContent) {
      showFieldError(textarea, '请输入系统提示词，再保存。');
      return;
    }
    button.disabled = true;
    try {
      await API.put('/api/settings/article-generation', { system_content: systemContent });
      if (step1PromptOwner !== owner || !isCurrentWorkspaceProject(owner.projectId, owner.sessionVersion)) return;
      close();
      showToast('默认文章提示词已保存');
    } catch {
      // The API client reports the failure; keep the current draft open for retry.
    } finally {
      if (step1PromptOwner === owner) button.disabled = false;
    }
  });
  return modal;
}

async function openArticleSystemContentModal() {
  const projectId = state.currentProject?.id;
  if (!projectId) return;
  const owner = {projectId, sessionVersion: workspaceNavigationVersion, editable: false};
  step1PromptOwner = owner;
  const modal = ensureArticleSystemContentModal();
  modal.style.display = 'flex';
  const textarea = modal.querySelector('#article-generation-system-content');
  const button = modal.querySelector('#btn-article-system-save');
  const scope = modal.querySelector('#article-generation-scope');
  const cancel = modal.querySelector('#btn-article-system-cancel');
  clearFieldError(textarea);
  textarea.value = '';
  textarea.readOnly = true;
  button.disabled = true;
  button.hidden = true;
  cancel.textContent = '关闭';
  modal.querySelector('.config-editor-scroll').scrollTop = 0;
  scope.textContent = '正在读取当前项目使用的提示词…';
  let result;
  try {
    result = await API.get(`/api/projects/${projectId}/steps/1/result`);
  } catch {
    if (step1PromptOwner === owner) scope.textContent = '提示词未能加载，请关闭后重试。';
    return;
  }
  if (step1PromptOwner !== owner || !isCurrentWorkspaceProject(projectId, owner.sessionVersion)) return;
  const settings = result.article_generation;
  if (!settings) {
    scope.textContent = '未能确定当前项目的提示词来源';
    return;
  }
  owner.editable = settings.editable === true;
  textarea.value = settings.system_content || '';
  textarea.readOnly = !owner.editable;
  button.disabled = !owner.editable;
  button.hidden = !owner.editable;
  cancel.textContent = owner.editable ? '取消' : '关闭';
  scope.textContent = owner.editable
    ? '修改将影响所有使用系统默认值的项目。'
    : '项目已固定提示词（只读）';
  textarea.scrollTop = 0;
}

async function generateStep1Article() {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  if (!projectId) return;
  const topic = document.getElementById('step1-topic-input')?.value.trim() || '';
  if (!topic) {
    showToast('请先输入一个话题');
    return;
  }
  const draft = step1DraftFor(projectId);
  if (step1GenerationOwners.has(projectId)) return;
  const owner = {projectId, sessionVersion};
  step1GenerationOwners.set(projectId, owner);
  const status = document.getElementById('step1-status-hint');
  const shell = document.getElementById('step1-editor-shell');
  const revision = draft.revision;
  renderStep1GenerateButton();
  renderPageTaskState(shell, 'article', 'running', '正在根据话题生成文章', 'text');
  try {
    const reusing = draft.pending?.topic === topic;
    const result = reusing ? draft.pending : await API.post(
      `/api/projects/${projectId}/steps/1/generate-article`,
      { topic }, { timeoutMs: 300000, silent: true },
    );
    if (typeof result?.content !== 'string' || !result.content.trim()) throw new Error('没有返回文章内容，请重试。');
    draft.pending = {topic, content: result.content};
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (draft.revision !== revision || reusing) {
      const reviewedRevision = draft.revision;
      const replace = await confirmAction('话题文章已生成', '要载入刚生成的文章，替换编辑器中当前的草稿吗？取消后仍可在本次会话中重新载入生成结果。', {
        confirm: '载入生成结果', cancel: '保留当前草稿',
      });
      if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
      if (!replace || draft.revision !== reviewedRevision) {
        status.innerText = '已保留草稿。再次点击生成，可载入已生成的文章。';
        renderPageTaskState(shell, 'article', 'done', '生成结果已保留');
        return;
      }
    }
    setStep1DraftText(draft, draft.pending.content);
    draft.pending = null;
    showStep1ArticleDraft(draft);
    status.innerText = '文章已生成，可编辑后保存';
    renderPageTaskState(shell, 'article', 'done', '文章已生成');
    showToast('AI 文章已生成');
  } catch (error) {
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    renderPageTaskState(shell, 'article', 'error', textGenerationFailure('文章', error));
    appendTextModelRecovery(shell?.querySelector('[data-page-task-key="article"] .page-task-title'), error.message);
  } finally {
    if (step1GenerationOwners.get(projectId) === owner) {
      step1GenerationOwners.delete(projectId);
      if (state.currentProject?.id === projectId) renderStep1GenerateButton();
    }
  }
}

async function submitStep1({ stayOnArticle = false } = {}) {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  if (!projectId) return;
  const content = recordStep1ArticleInput().trim();
  if (!content) {
    showToast('请输入 Markdown 文章内容');
    return;
  }
  if (step1ImportInProgress()) return;
  const draft = step1DraftFor(projectId);
  const revision = draft.revision;
  const owner = { projectId, sessionVersion };
  step1ImportOwner = owner;
  updateStep1TopicArticleMeta(content);
  const release = () => {
    if (step1ImportOwner !== owner) return;
    step1ImportOwner = null;
    if (isCurrentWorkspaceProject(projectId, sessionVersion)) updateStep1TopicArticleMeta();
  };
  const formData = new FormData();
  formData.append('content', content);

  try {
    const result = await API.post(
      `/api/projects/${projectId}/steps/1/import`,
      formData,
    );
    if (!result.success) {
      if (isCurrentWorkspaceProject(projectId, sessionVersion)) showToast('未能确认文章保存结果，已保留草稿，请重试。');
      return;
    }
    draft.savedText = result.brief.content || content;
    if (!isCurrentWorkspaceProject(projectId, sessionVersion)) return;
    if (draft.revision !== revision && draft.text.trim() !== content) {
      document.getElementById('step1-status-hint').innerText = '已保存提交时的版本，之后的修改仍在草稿中';
      if (stayOnArticle) showToast('文章已修改，请先核对最新草稿再生成视频。');
      return;
    }
    setStep1DraftText(draft, draft.savedText);
    document.getElementById('step1-res-title').value = result.brief.title;
    document.getElementById('step1-res-summary').value = result.brief.summary || '';
    document.getElementById('step1-result-box').style.display = 'none';
    document.getElementById('step1-status-hint').innerText = '文章已保存';
    state.currentProject.current_step = Math.max(state.currentProject.current_step, 2);
    state.currentProject.step_status['1'] = 'completed';
    updateStepperUI(1, state.currentProject.step_status);
    // Only an acknowledged, still-current save can authorize the next request.
    if (stayOnArticle) return true;
    showToast('文章已保存，进入分镜规划');
    release();
    await navigateToStep(2);
  } finally {
    release();
  }
}

