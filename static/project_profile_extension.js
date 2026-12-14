(function () {
  'use strict';

  const PROFILE_STATE = {
    creationConfigs: null,
    defaultCreationConfig: null,
    creating: false,
    loading: false,
    syncing: false,
    pending: null,
    revision: 0,
    aiModeRequest: 0,
    // 用户手动点选"创建方式"后置 true，避免创作包同步覆盖显式选择；
    // 切换创作包或重新打开弹窗时重置。
    aiModeTouched: false,
  };

  const DEFAULT_QUALITY_GATES = {
    pause_on_storyboard_validation_error: true,
    pause_on_image_generation_failure: true,
    pause_on_ai_mask_low_confidence: true,
    pause_on_tts_failure: true,
    pause_on_render_failure: true,
  };

  function apiGet(url) {
    return window.API.get(url);
  }

  function apiPost(url, body) {
    return window.API.post(url, body);
  }

  function apiPut(url, body) {
    return window.API.put(url, body);
  }

  function toast(message, duration) {
    if (window.showToast) window.showToast(message, duration || 3000);
    else console.log(message);
  }

  const esc = value => window.escHtml(String(value ?? ''));

  async function loadCreationConfigs(revision) {
    try {
      const [response, accountResponse] = await Promise.all([
        apiGet('/api/creation-configs'),
        apiGet('/api/accounts/current'),
      ]);
      if (revision !== PROFILE_STATE.revision) return [];
      const defaultConfig = accountResponse?.account?.default_creation_config;
      PROFILE_STATE.defaultCreationConfig = defaultConfig?.package_id
        ? {
            packageId: defaultConfig.package_id,
            version: Number(defaultConfig.version) || null,
          }
        : null;
      PROFILE_STATE.creationConfigs = orderCreationConfigs(
        Array.isArray(response?.packages) ? response.packages : [],
        PROFILE_STATE.defaultCreationConfig,
      );
    } catch (_) {
      if (revision !== PROFILE_STATE.revision) return [];
      // A package is optional; leaving the list empty preserves ordinary
      // project creation when the package registry is unavailable.
      PROFILE_STATE.creationConfigs = [];
      PROFILE_STATE.defaultCreationConfig = null;
    }
    return PROFILE_STATE.creationConfigs;
  }


  function optionCards(items, field, selectedId) {
    return (items || []).map(item => `
      <label class="project-profile-card-option ${item.id === selectedId ? 'active' : ''}" data-profile-option="${esc(field)}" data-value="${esc(item.id)}">
        <input class="project-profile-choice-input" type="radio" name="project-profile-${esc(field)}" value="${esc(item.id)}" ${item.id === selectedId ? 'checked' : ''}>
        <strong>${esc(item.name)}</strong>
        ${item.detail ? `<span>${esc(item.detail)}</span>` : ''}
      </label>
    `).join('');
  }

  function availableCreationConfigs(packages) {
    return (packages || []).filter(item => (
      item
      && !item.archived
      && typeof item.id === 'string'
      && item.id
    ));
  }

  function orderCreationConfigs(packages, defaultConfig) {
    const defaultId = defaultConfig?.packageId;
    return [...(packages || [])].sort((left, right) => {
      if (left.id === defaultId) return -1;
      if (right.id === defaultId) return 1;
      return 0;
    });
  }

  function creationConfigOptions(packages, defaultConfig = PROFILE_STATE.defaultCreationConfig) {
    const available = availableCreationConfigs(packages);
    if (!available.length) return '<option value="">暂无可用创作配置包</option>';
    const options = [];
    available.forEach(item => {
      // 标注账号默认包：新建项目弹窗会按当前账号预选默认包，其语音/图片
      // 模型会随之生效，不标注时用户容易在没注意的情况下建错项目。
      const isDefault = item.id === defaultConfig?.packageId;
      options.push(
        `<option value="${esc(item.id)}">${esc(item.name || '未命名配置包')}${isDefault ? '（当前默认）' : ''}</option>`
      );
    });
    return options.join('');
  }

  function refreshCreationConfigChoices(packages, { preferDefault = false } = {}) {
    // The former creation-config-choice-grid card wall is deliberately
    // replaced by a single shared menu; the original select retains its value.
    const select = document.getElementById('input-creation-config');
    if (!select) return;
    const defaultConfig = PROFILE_STATE.defaultCreationConfig;
    const available = availableCreationConfigs(orderCreationConfigs(packages, defaultConfig));
    const defaultId = available.some(item => item.id === defaultConfig?.packageId)
      ? defaultConfig.packageId
      : '';
    const selected = !preferDefault && available.some(item => item.id === select.value)
      ? select.value
      : (defaultId || available[0]?.id || '');
    select.innerHTML = creationConfigOptions(available, defaultConfig);
    select.value = selected;
    select.disabled = !available.length;
    window.refreshPptSelectMenus?.();
  }

  window.refreshCreationConfigChoices = refreshCreationConfigChoices;

  function renderModal(creationConfigs) {
    const modal = document.getElementById('modal-create');
    const content = modal?.querySelector('.modal-content');
    if (!modal || !content || content.dataset.projectProfileWizard === '1') return;
    content.dataset.projectProfileWizard = '1';
    content.className = 'modal-content project-profile-modal';
    content.setAttribute('role', 'dialog');
    content.setAttribute('aria-modal', 'true');
    content.setAttribute('aria-labelledby', 'project-profile-title');
    content.innerHTML = `
      <header class="modal-header-row">
        <h3 id="project-profile-title" class="highlight-title">新建视频项目</h3>
        <button type="button" class="icon-button" data-modal-close aria-label="关闭">×</button>
      </header>
      <div class="project-profile-scroll">
        <div id="create-running-hint" class="project-profile-running-hint" hidden></div>
        <p id="create-project-destination" class="project-profile-destination" role="status" tabindex="-1"></p>
        <section class="project-profile-section">
          <h4>1. 基础信息</h4>
          <label for="input-project-name">项目名称</label>
          <input type="text" id="input-project-name" placeholder="例如：AI 大模型原理解析">
          <label for="input-project-desc">项目描述</label>
          <textarea id="input-project-desc" rows="1" placeholder="可选：说明项目用途、受众或备注。"></textarea>
          <label for="input-project-article">可选文章内容</label>
          <textarea id="input-project-article" rows="4" placeholder="粘贴文章，或留空后在项目里补充。"></textarea>
        </section>
        <section class="project-profile-section" id="create-creation-config-section">
          <h4>2. 创作配置包</h4>
          <label class="project-profile-field-label" for="input-creation-config">选择创作配置包</label>
          <select id="input-creation-config" aria-label="选择创作配置包">${creationConfigOptions(creationConfigs)}</select>
        </section>
        <section class="project-profile-section" id="create-target-duration-section">
          <h4>3. 目标视频时长</h4>
          <label for="input-project-target-duration">时长</label>
          <select id="input-project-target-duration">
            <option value="" selected>不设置（默认）</option>
            <option value="600">10 分钟</option><option value="570">9 分 30 秒</option><option value="540">9 分钟</option>
            <option value="510">8 分 30 秒</option><option value="480">8 分钟</option><option value="450">7 分 30 秒</option>
            <option value="420">7 分钟</option><option value="390">6 分 30 秒</option><option value="360">6 分钟</option>
            <option value="330">5 分 30 秒</option><option value="300">5 分钟</option><option value="270">4 分 30 秒</option>
            <option value="240">4 分钟</option><option value="210">3 分 30 秒</option><option value="180">3 分钟</option>
            <option value="150">2 分 30 秒</option><option value="120">2 分钟</option><option value="90">1 分 30 秒</option>
            <option value="60">1 分钟</option><option value="30">30 秒</option>
          </select>
        </section>
        <section class="project-profile-section" id="create-ai-mode-section">
          <h4>4. 创建方式</h4>
          <div class="project-profile-mode-grid" role="radiogroup" aria-label="创建方式">
            ${optionCards([
              { id: 'auto', name: '自动模式' },
              { id: 'manual', name: '手动模式' },
            ], 'ai_mode', 'auto')}
          </div>
        </section>
        <section class="project-profile-section project-profile-aspect-section">
          <h4>5. 画面比例</h4>
          <div class="project-profile-mode-grid" role="radiogroup" aria-label="画面比例">
            ${optionCards([
              { id: 'landscape_16_9', name: '横屏 16:9' },
              { id: 'portrait_9_16', name: '竖屏 9:16' },
            ], 'canvas_profile', 'landscape_16_9')}
          </div>
        </section>
      </div>
      <div class="config-editor-actions">
        <span id="create-action-hint" role="status"></span>
        <button id="btn-create-cancel" class="secondary" type="button">取消</button>
        <button id="btn-create-submit" class="success" type="button" aria-describedby="create-action-hint">创建项目</button>
      </div>
    `;
    bindModalEvents();
    refreshCreationConfigChoices(creationConfigs, { preferDefault: true });
  }

  function activateOption(field, value) {
    document.querySelectorAll(`[data-profile-option="${field}"]`).forEach(card => {
      const checked = card.dataset.value === value;
      card.classList.toggle('active', checked);
      card.querySelector('input[type="radio"]').checked = checked;
    });
  }

  function selectedOption(field, fallback) {
    return document.querySelector(`[data-profile-option="${field}"].active`)?.dataset.value || fallback;
  }

  function bindModalEvents() {
    document.querySelectorAll('[data-profile-option]').forEach(card => {
      card.addEventListener('click', () => {
        // Clicking the already-selected radio does not dispatch change.
        if (card.dataset.profileOption !== 'ai_mode' || card.querySelector('input').disabled) return;
        PROFILE_STATE.aiModeTouched = true;
        PROFILE_STATE.syncing = false;
        updateCreateActions();
      });
      card.addEventListener('change', () => {
        const field = card.getAttribute('data-profile-option');
        activateOption(field, card.dataset.value);
        if (field === 'ai_mode') {
          PROFILE_STATE.aiModeTouched = true;
          updateCreateActions();
        }
      });
    });

    document.getElementById('input-creation-config')?.addEventListener('change', () => {
      // 切换创作包时以新包的 automation.mode 为准，清除此前的手动覆盖。
      PROFILE_STATE.aiModeTouched = false;
      syncAiModeFromSelectedCreationConfig();
    });

    document.getElementById('btn-create-cancel').addEventListener('click', closeCreateModal);
    document.querySelector('#modal-create [data-modal-close]').addEventListener('click', closeCreateModal);
    document.getElementById('input-project-article').addEventListener('input', updateCreateActions);
    document.getElementById('btn-create-submit')?.addEventListener('click', event => {
      event.preventDefault();
      event.stopPropagation();
      createProjectWithProfile().catch(error => toast(`❌ 打开项目失败：${error.message}`, 7000));
    }, true);
  }

  async function syncAiModeFromSelectedCreationConfig() {
    // 创作包的 automation.mode 是项目自动化意图的来源：选中 manual 包时
    // "创建方式"自动切到手动，避免项目以 auto 模式静默启动一键流程。
    if (PROFILE_STATE.aiModeTouched) return;
    const packageId = document.getElementById('input-creation-config')?.value || '';
    if (!packageId) return;
    const request = ++PROFILE_STATE.aiModeRequest;
    PROFILE_STATE.syncing = true;
    updateCreateActions();
    try {
      const response = await apiGet(`/api/creation-configs/${encodeURIComponent(packageId)}`);
      if (request !== PROFILE_STATE.aiModeRequest || PROFILE_STATE.aiModeTouched ||
          document.getElementById('input-creation-config')?.value !== packageId) return;
      const versions = Array.isArray(response?.package?.versions) ? response.package.versions : [];
      if (!versions.length) return;
      const latest = versions.reduce((max, item) => (
        Number(item?.version) > Number(max?.version) ? item : max
      ), versions[0]);
      const mode = latest?.payload?.automation?.mode;
      activateOption('ai_mode', mode === 'manual' ? 'manual' : 'auto');
    } catch (_) {
      // 读取创作包失败时保持当前卡片状态，不阻断项目创建。
    } finally {
      if (request === PROFILE_STATE.aiModeRequest) {
        PROFILE_STATE.syncing = false;
        updateCreateActions();
      }
    }
  }

  function collectProfile(aiMode) {
    return {
      version: 'project_profile_v1',
      canvas_profile: selectedOption('canvas_profile', 'landscape_16_9'),
      // Generation switches and pause points remain package-owned. This value
      // mirrors the project's explicit creation mode for profile consumers.
      automation_mode: aiMode === 'manual' ? 'manual_review' : 'auto',
      quality_gates: { ...DEFAULT_QUALITY_GATES },
      last_used_storyboard_template_id: '',
      notes: 'Lightweight profile only. The selected creation package owns prompts, models, image style, and reference images.',
    };
  }

  function selectedCreationConfig() {
    const select = document.getElementById('input-creation-config');
    return select?.value ? { id: select.value } : null;
  }

  function shouldGenerateVideo(article) {
    const profile = PROFILE_STATE.pending?.profile;
    return Boolean(article) && (profile ? profile.automation_mode === 'auto' : selectedOption('ai_mode', 'auto') === 'auto');
  }

  function updateCreateActions() {
    const { creating, loading, syncing, pending } = PROFILE_STATE;
    const submit = document.getElementById('btn-create-submit');
    const cancel = document.getElementById('btn-create-cancel');
    const hasArticle = Boolean(document.getElementById('input-project-article')?.value.trim());
    const generateVideo = shouldGenerateVideo(hasArticle);
    const hint = document.getElementById('create-action-hint');
    hint.textContent = loading || syncing || pending?.unknown ? ''
      : generateVideo ? '将按配置调用模型，可能产生费用。'
        : hasArticle ? '仅导入文章，不启动生成。' : '先建草稿，补充文章后再生成。';
    submit.disabled = creating || loading || syncing || Boolean(pending?.unknown);
    submit.textContent = creating ? '正在保存…' : loading || syncing ? '读取配置中…'
      : pending?.unknown ? '结果待核对' : generateVideo ? pending ? '重试保存并生成视频' : '创建并生成视频'
        : !pending ? hasArticle ? '创建项目' : '创建草稿'
        : !pending.profileSaved ? '重试保存配置' : hasArticle ? '重试导入文章' : '进入项目';
    cancel.textContent = pending ? '返回项目库' : '取消';
    cancel.disabled = creating;
    document.querySelector('#modal-create [data-modal-close]').disabled = creating;
  }

  function lockSavedFields(locked) {
    // The project already exists after POST. A retry must not silently create a
    // new one, nor imply that changing a previously committed field is saved.
    document.querySelectorAll('#modal-create input, #input-project-desc, #input-project-target-duration').forEach(node => {
      node.disabled = locked;
    });
    const config = document.getElementById('input-creation-config');
    config.disabled = locked || !availableCreationConfigs(PROFILE_STATE.creationConfigs).length;
    window.refreshPptSelectMenus?.();
  }

  async function refreshLibrary() {
    try {
      if (window.loadProjects) await window.loadProjects();
      else await window.CourseTree?.load?.();
    } catch (_) { /* The library owns its refresh error. */ }
  }

  function closeCreateModal() {
    if (PROFILE_STATE.creating) return;
    const refresh = Boolean(PROFILE_STATE.pending);
    PROFILE_STATE.revision += 1;
    PROFILE_STATE.aiModeRequest += 1;
    PROFILE_STATE.pending = null;
    window.__pendingProjectParent = null;
    window.__pendingProjectParentName = null;
    document.getElementById('modal-create').style.display = 'none';
    if (refresh) void refreshLibrary();
  }

  async function createProjectWithProfile() {
    const state = PROFILE_STATE;
    if (state.creating || state.loading || state.syncing || state.pending?.unknown) return;
    const nameField = document.getElementById('input-project-name');
    const name = nameField.value.trim();
    if (!name) {
      toast('⚠️ 请输入项目名称');
      nameField.setAttribute('aria-invalid', 'true');
      nameField.focus();
      return;
    }
    const article = document.getElementById('input-project-article').value.trim();
    const generateVideo = shouldGenerateVideo(article);
    const destination = document.getElementById('create-project-destination');
    const fields = document.querySelector('#modal-create .project-profile-scroll');
    state.creating = true;
    fields.inert = true;
    updateCreateActions();
    let projectId;
    try {
      if (!state.pending) {
        const aiMode = selectedOption('ai_mode', 'auto');
        const profile = collectProfile(aiMode);
        const creationConfig = selectedCreationConfig();
        const duration = document.getElementById('input-project-target-duration').value;
        const response = await apiPost('/api/projects', {
          name,
          description: document.getElementById('input-project-desc').value.trim(),
          ai_mode: aiMode,
          canvas_profile: profile.canvas_profile,
          target_duration_sec: duration ? Number(duration) : null,
          ...(creationConfig ? { config_package_id: creationConfig.id } : {}),
          ...(window.__pendingProjectParent || {}),
        });
        const id = response?.project?.id;
        if (!id) throw new Error('创建请求未返回项目编号');
        // Retain the confirmed ID only for this open dialog, never across users.
        state.pending = { id, profile, profileSaved: false };
        window.__pendingProjectParent = null;
        window.__pendingProjectParentName = null;
      }
      const pending = state.pending;
      const base = `/api/projects/${encodeURIComponent(pending.id)}`;
      if (!pending.profileSaved) {
        await apiPut(`${base}/project-profile`, { profile: pending.profile });
        pending.profileSaved = true;
      }
      if (article) {
        const form = new FormData();
        form.append('content', article);
        const imported = await apiPost(`${base}/steps/1/import`, form);
        if (!imported?.success) throw new Error('未收到文章导入确认');
      }
      projectId = pending.id;
      state.pending = null;
    } catch (error) {
      // A lost response tells us nothing about whether the server committed.
      // Don't replay an ambiguous POST with a fresh project identifier.
      if (!state.pending && !error?.status) state.pending = { unknown: true };
      const { pending } = state;
      if (pending) {
        lockSavedFields(true);
        destination.textContent = pending.unknown
          ? '创建结果未确认，请返回项目库核对，避免重复创建。'
          : pending.profileSaved
            ? '项目已创建，文章尚未导入。重试只导入文章，不会重复创建。'
            : '项目已创建，配置尚未保存。重试将继续保存，不会重复创建。';
        destination.scrollIntoView({ block: 'nearest' });
      }
      toast(`❌ ${pending ? '保存未完成' : '创建失败'}：${error.message}`, 7000);
    } finally {
      state.creating = false;
      fields.inert = false;
      updateCreateActions();
    }
    if (!projectId) {
      const target = state.pending ? destination : nameField;
      target.focus();
      return;
    }
    document.getElementById('modal-create').style.display = 'none';
    const revision = state.revision;
    await refreshLibrary();
    if (state.revision === revision && typeof window.enterWorkspace === 'function') {
      await window.enterWorkspace(projectId, { generateVideo });
    }
  }

  async function refreshRunningAutomationHint(revision) {
    // 提示条（方案②）：打开创建弹窗时统计当前账号仍在运行的全自动任务，
    // 提前告知新任务在输出阶段会排队，避免多账号并行时互相等待的困惑。
    const hint = document.getElementById('create-running-hint');
    if (!hint) return;
    try {
      const res = await apiGet('/api/one-click-statuses');
      if (revision !== PROFILE_STATE.revision) return;
      const items = Array.isArray(res?.items) ? res.items : [];
      const running = items.filter(item => item.status === 'running');
      if (running.length > 0) {
        const names = running.map(item => item.project_name).filter(Boolean).slice(0, 3);
        const suffix = running.length > names.length ? ' 等' : '';
        hint.textContent = `⏳ 当前有 ${running.length} 个全自动任务进行中（${names.join('、')}${suffix}）。新项目提交后会在生成与输出阶段自动排队，无需等待。`;
        hint.hidden = false;
      } else {
        hint.textContent = '';
        hint.hidden = true;
      }
    } catch {
      if (revision !== PROFILE_STATE.revision) return;
      hint.textContent = '';
      hint.hidden = true;
    }
  }

  async function enhanceCreateModal() {
    const state = PROFILE_STATE;
    if (state.creating) return;
    const revision = ++state.revision;
    state.pending = null;
    state.loading = true;
    state.syncing = false;
    state.aiModeTouched = false;
    state.aiModeRequest += 1;
    const destination = document.getElementById('create-project-destination');
    destination.textContent = `保存到：${window.__pendingProjectParentName || '独立视频'}`;
    activateOption('ai_mode', 'auto');
    activateOption('canvas_profile', 'landscape_16_9');
    ['input-project-name', 'input-project-desc', 'input-project-article', 'input-project-target-duration'].forEach(id => {
      document.getElementById(id).value = '';
    });
    document.getElementById('input-project-name').removeAttribute('aria-invalid');
    const notice = document.querySelector('#modal-create .inline-validation-notice');
    if (notice) notice.hidden = true;
    document.querySelector('#modal-create .project-profile-scroll').scrollTop = 0;
    state.creationConfigs = [];
    lockSavedFields(false);
    refreshCreationConfigChoices([]);
    updateCreateActions();
    const creationConfigs = await loadCreationConfigs(revision);
    if (state.revision !== revision) return;
    refreshCreationConfigChoices(creationConfigs, { preferDefault: true });
    state.loading = false;
    updateCreateActions();
    syncAiModeFromSelectedCreationConfig();
    refreshRunningAutomationHint(revision);
  }

  function boot() {
    const createButton = document.getElementById('btn-create-project');
    if (!createButton || !document.getElementById('modal-create') || createButton.__profileConfigBound) return;
    createButton.__profileConfigBound = true;
    renderModal([]);
    createButton.addEventListener('click', () => enhanceCreateModal().catch(error => toast(`❌ 初始化失败：${error.message}`)));
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
