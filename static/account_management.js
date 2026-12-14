// Current creative-account selector. The selected account is stored server-side
// in an HttpOnly cookie; the browser never carries model credentials.

let _accounts = [];
let _editingAccountId = null;
let _deletingAccount = false;
let accountListRevision = 0;
let accountLoadFailed = false;
let agentDialogRevision = 0;
let agentIssuing = false;

// The system bootstrap account remains the same stored account (`default`),
// but its UI label is deliberately stable and shorter than a user-created
// creative-account name.
function accountDisplayName(account) {
  if (account?.id === 'default') return '默认账号';
  return account?.name || account?.id || '默认账号';
}

function closeAccountPicker() {
  const menu = document.getElementById('account-picker-menu');
  const trigger = document.getElementById('account-picker-trigger');
  if (menu) menu.hidden = true;
  trigger?.setAttribute('aria-expanded', 'false');
}

function renderAccountPicker() {
  const select = document.getElementById('current-account-select');
  const menu = document.getElementById('account-picker-menu');
  const trigger = document.getElementById('account-picker-trigger');
  const name = document.getElementById('account-picker-name');
  if (!select || !menu || !trigger) return;

  const currentId = select.value || _accounts[0]?.id;
  const current = _accounts.find(account => account.id === currentId) || _accounts[0];
  const currentName = accountLoadFailed ? '加载失败，重试' : accountDisplayName(current);
  if (name) {
    name.textContent = currentName;
    name.title = currentName;
  }
  trigger.toggleAttribute('data-load-failed', accountLoadFailed);
  trigger.setAttribute('aria-label', accountLoadFailed ? '重新加载创作账号' : '切换创作账号，当前为' + currentName);
  const edit = document.getElementById('btn-edit-current-account');
  if (edit) edit.disabled = !current;
  const agent = document.getElementById('btn-open-agent');
  if (agent) agent.disabled = !current;

  menu.replaceChildren();
  _accounts.forEach(account => {
    const isCurrent = account.id === currentId;
    const row = document.createElement('div');
    row.className = 'account-picker-row';
    const option = document.createElement('button');
    option.type = 'button';
    option.className = 'account-picker-option';
    option.setAttribute('aria-pressed', String(isCurrent));
    option.setAttribute('aria-selected', String(isCurrent));
    const displayName = accountDisplayName(account);
    option.setAttribute('aria-label', `${displayName}，${isCurrent ? '当前使用中' : '可切换到此账号'}`);
    // Identity icon precedes the label; the selected account's icon turns
    // green via aria-selected styling.
    option.innerHTML = [
      '<span class="account-picker-option-icon" aria-hidden="true">',
      '<svg viewBox="0 0 24 24" fill="currentColor" focusable="false">',
      '<path d="M12 12.4a4.2 4.2 0 1 0-4.2-4.2 4.2 4.2 0 0 0 4.2 4.2Zm0 2.1c-3.9 0-7.8 2-7.8 4.7v.7a1 1 0 0 0 1 1h13.6a1 1 0 0 0 1-1v-.7c0-2.7-3.9-4.7-7.8-4.7Z"/>',
      '</svg>',
      '</span>',
      '<span class="account-picker-option-copy"><strong></strong></span>',
    ].join('');
    const optionName = option.querySelector('strong');
    optionName.textContent = displayName;
    optionName.title = displayName;
    option.addEventListener('click', async () => {
      closeAccountPicker();
      trigger.focus({ preventScroll: true });
      if (account.id !== select.value) await selectAccount(account.id);
    });
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'icon-button account-delete-action';
    remove.disabled = _accounts.length <= 1 || _deletingAccount;
    remove.title = _accounts.length <= 1 ? '至少保留一个账号' : `删除账号“${displayName}”`;
    remove.setAttribute('aria-label', remove.title);
    remove.innerHTML = '<svg class="stitch-ic" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8" aria-hidden="true"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>';
    remove.addEventListener('click', () => deleteCreativeAccount(account));
    row.append(option, remove);
    menu.appendChild(row);
  });
  // 菜单末尾常驻“新建账号”，与顶栏的“＋”打开同一个创建弹窗。
  const createRow = document.createElement('button');
  createRow.type = 'button';
  createRow.className = 'account-picker-create';
  createRow.innerHTML = '<span class="sb-icon-fallback">＋</span><span class="sb-icon" aria-hidden="true">person_add</span><span>新建账号</span>';
  createRow.addEventListener('click', () => {
    closeAccountPicker();
    trigger.focus({ preventScroll: true });
    document.getElementById('btn-create-account')?.click();
  });
  menu.appendChild(createRow);
  syncAccountPickerWidth();
}

function syncAccountPickerWidth() {
  const trigger = document.getElementById('account-picker-trigger');
  const label = document.getElementById('account-picker-name');
  if (!trigger || !_accounts.length) return;

  const measure = document.createElement('span');
  const labelStyle = window.getComputedStyle(label || trigger);
  // The menu renders names with its own (usually larger) font; measure with
  // the menu font too so the shared width never truncates either surface.
  const menuName = document.querySelector('.account-picker-option-copy strong');
  const menuStyle = menuName ? window.getComputedStyle(menuName) : null;
  measure.style.cssText = [
    'position:fixed',
    'visibility:hidden',
    'white-space:nowrap',
    'pointer-events:none',
  ].join(';');
  document.body.appendChild(measure);
  const measureWidest = style => {
    measure.style.font = style.font;
    measure.style.letterSpacing = style.letterSpacing;
    return _accounts.reduce((widest, account) => {
      measure.textContent = accountDisplayName(account);
      return Math.max(widest, Math.ceil(measure.getBoundingClientRect().width));
    }, 0);
  };
  let widestName = measureWidest(labelStyle);
  if (menuStyle) widestName = Math.max(widestName, measureWidest(menuStyle));
  measure.remove();

  // This is a sizing hint for the trigger, not a second menu width.
  // The full switcher (including its actions) owns both outer edges.
  const switcher = trigger.closest('.account-switcher');
  const width = Math.ceil(widestName + 98); // Reserve the delete action even while hidden.
  switcher?.style.setProperty('--account-picker-width', `${width}px`);
}

function toggleAccountPicker() {
  const menu = document.getElementById('account-picker-menu');
  const trigger = document.getElementById('account-picker-trigger');
  if (!menu || !trigger) return;
  if (accountLoadFailed) {
    loadAccounts();
    return;
  }
  const willOpen = menu.hidden;
  if (willOpen) {
    menu.hidden = false;
    renderAccountPicker();
    // Scroll only the menu, not the header or the underlying library.
    const current = menu.querySelector('.account-picker-option[aria-selected="true"]')?.closest('.account-picker-row');
    if (current && menu.scrollHeight > menu.clientHeight) {
      menu.scrollTop = Math.max(0, current.offsetTop - Math.max(8, (menu.clientHeight - current.offsetHeight) / 2));
    }
  }
  menu.hidden = !willOpen;
  trigger.setAttribute('aria-expanded', String(willOpen));
}

function ensureAccountDialog() {
  let dialog = document.getElementById('account-create-dialog');
  if (dialog) return dialog;
  dialog = document.createElement('div');
  dialog.id = 'account-create-dialog';
  dialog.className = 'modal-overlay account-create-dialog';
  dialog.style.display = 'none';
  dialog.innerHTML = `
    <div class="modal-content account-create-panel" role="dialog" aria-modal="true" aria-labelledby="account-create-title">
      <div class="modal-header-row" data-dialog-header>
        <div>
          <h3 id="account-create-title" class="highlight-title">创建创作账号</h3>
        </div>
        <button type="button" class="icon-button" data-account-close aria-label="关闭">×</button>
      </div>
      <label class="form-field" data-dialog-body>
        <span>账号名称</span>
        <input id="account-create-name" type="text" maxlength="200" autocomplete="off" placeholder="例如：科普账号 / 课程制作组">
      </label>
      <div class="modal-actions" data-dialog-footer>
        <button type="button" class="secondary" data-account-cancel>取消</button>
        <button type="button" class="success" data-account-submit>创建并切换</button>
      </div>
    </div>`;
  document.body.appendChild(dialog);
  const close = () => {
    if (dialog.querySelector('[data-account-submit]').disabled) return;
    dialog.style.display = 'none';
    window.clearFieldError(document.getElementById('account-create-name'));
    _editingAccountId = null;
  };
  dialog.querySelector('[data-account-close]')?.addEventListener('click', close);
  dialog.querySelector('[data-account-cancel]')?.addEventListener('click', close);
  dialog.addEventListener('click', event => {
    if (event.target === dialog) close();
  });
  dialog.querySelector('[data-account-submit]')?.addEventListener('click', async () => {
    const input = document.getElementById('account-create-name');
    const name = String(input?.value || '').trim();
    if (!name) {
      window.showFieldError(input, '请输入账号名称');
      return;
    }
    const submit = dialog.querySelector('[data-account-submit]');
    const closeButtons = dialog.querySelectorAll('[data-account-cancel], [data-account-close]');
    submit.disabled = true;
    closeButtons.forEach(button => { button.disabled = true; });
    input.readOnly = true;
    const editingAccountId = _editingAccountId;
    try {
      const response = editingAccountId
        ? await API.put(`/api/accounts/${encodeURIComponent(editingAccountId)}`, { name })
        : await API.post('/api/accounts', { name });
      submit.disabled = false;
      close();
      await loadAccounts();
      const select = document.getElementById('current-account-select');
      const accountId = response?.account?.id || response?.id;
      if (!editingAccountId && select && _accounts.some(item => item.id === accountId)) {
        select.value = accountId;
        await selectAccount(accountId);
      } 
    } catch (_) {
      // API client renders the server error; keep the dialog open so the user
      // can correct the name without losing what they entered.
      input.focus();
    } finally {
      submit.disabled = false;
      closeButtons.forEach(button => { button.disabled = false; });
      input.readOnly = false;
    }
  });
  document.getElementById('account-create-name')?.addEventListener('keydown', event => {
    if (event.isComposing) return;
    if (event.key === 'Enter') dialog.querySelector('[data-account-submit]')?.click();
    if (event.key === 'Escape') close();
  });
  return dialog;
}

function ensureAgentTokenDialog() {
  let dialog = document.getElementById('agent-token-dialog');
  if (dialog) return dialog;
  dialog = document.createElement('div');
  dialog.id = 'agent-token-dialog';
  dialog.className = 'modal-overlay account-create-dialog';
  dialog.style.display = 'none';
  dialog.innerHTML = `
    <div class="modal-content account-create-panel" role="dialog" aria-modal="true" aria-labelledby="agent-token-title" aria-describedby="agent-token-hint">
      <div class="modal-header-row" data-dialog-header>
        <div><h3 id="agent-token-title" class="highlight-title">生成 Agent Token</h3></div>
        <button type="button" class="icon-button" data-agent-close aria-label="关闭"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="m6 6 12 12M18 6 6 18"/></svg></button>
      </div>
      <div class="home-agent-token-body" data-dialog-body>
        <p id="agent-token-hint" class="home-agent-token-hint">仅限只读访问当前账号<span id="agent-token-account"></span>的项目。请勿公开 Token。</p>
        <label class="form-field"><span>Token 名称</span><input id="agent-token-name" type="text" maxlength="200" value="PPT Studio Agent"></label>
        <div id="agent-token-result" class="agent-token-result" hidden>
          <label class="form-field"><span>新 Token（关闭后不再显示）</span><textarea id="agent-token-value" rows="3" readonly spellcheck="false"></textarea></label>
          <button type="button" class="secondary" data-agent-copy>复制 Token</button>
          <p class="home-agent-copy-status" role="status"></p>
        </div>
      </div>
      <div class="modal-actions" data-dialog-footer><button type="button" class="secondary" data-agent-cancel>取消</button><button type="button" class="success" data-agent-submit>生成 Token</button></div>
    </div>`;
  document.body.appendChild(dialog);
  const close = () => {
    agentDialogRevision += 1;
    dialog.style.display = 'none';
    dialog.querySelector('#agent-token-value').value = '';
    dialog.querySelector('#agent-token-result').hidden = true;
    dialog.querySelector('.home-agent-copy-status').textContent = '';
  };
  dialog.querySelector('[data-agent-close]')?.addEventListener('click', close);
  dialog.querySelector('[data-agent-cancel]')?.addEventListener('click', close);
  dialog.addEventListener('click', event => { if (event.target === dialog) close(); });
  dialog.querySelector('[data-agent-copy]')?.addEventListener('click', async () => {
    const value = document.getElementById('agent-token-value')?.value || '';
    if (!value) return;
    const revision = agentDialogRevision;
    const status = dialog.querySelector('.home-agent-copy-status');
    try {
      await navigator.clipboard.writeText(value);
      if (revision !== agentDialogRevision) return;
      status.textContent = 'Token 已复制，请妥善保存。';
    } catch (_) {
      if (revision !== agentDialogRevision) return;
      document.getElementById('agent-token-value')?.select();
      status.textContent = '浏览器未授权自动复制，已选中文本，请手动复制。';
    }
  });
  dialog.querySelector('[data-agent-submit]')?.addEventListener('click', async () => {
    const submit = dialog.querySelector('[data-agent-submit]');
    if (agentIssuing) return;
    const revision = agentDialogRevision;
    const isCurrent = () => revision === agentDialogRevision;
    const nameField = dialog.querySelector('#agent-token-name');
    const name = nameField.value.trim() || 'PPT Studio Agent';
    const selectedId = dialog.dataset.accountId;
    nameField.value = name;
    nameField.readOnly = true;
    agentIssuing = true;
    submit.disabled = true;
    submit.textContent = '生成中…';
    let generated = false;
    try {
      const current = await API.get('/api/accounts/current');
      if (!isCurrent()) return;
      const accountId = current?.account?.id;
      if (!accountId) throw new Error('未找到当前创作账号');
      if (selectedId && selectedId !== accountId) {
        await loadAccounts();
        throw new Error('当前账号已变更，请关闭后重新确认账号。');
      }
      const response = await API.post(`/api/accounts/${encodeURIComponent(accountId)}/agent-tokens`, { name });
      if (!isCurrent()) return;
      const token = response?.token?.token || response?.token;
      if (typeof token !== 'string' || !token) throw new Error('服务未返回 Token');
      const result = document.getElementById('agent-token-result');
      const field = document.getElementById('agent-token-value');
      if (field) field.value = token;
      if (result) result.hidden = false;
      generated = true;
      submit.textContent = '已生成';
      dialog.querySelector('[data-agent-cancel]').textContent = '关闭';
      dialog.querySelector('[data-agent-copy]').focus();
      if (typeof window.showToast === 'function') window.showToast('Token 已生成，请立即复制并妥善保存');
    } catch (error) {
      if (isCurrent() && typeof window.showToast === 'function') window.showToast(`Token 生成失败：${error.message || error}`);
    } finally {
      agentIssuing = false;
      submit.disabled = generated && isCurrent();
      if (!submit.disabled) submit.textContent = '生成 Token';
      nameField.readOnly = submit.disabled;
    }
  });
  return dialog;
}

function openAgentTokenDialog() {
  agentDialogRevision += 1;
  const dialog = ensureAgentTokenDialog();
  dialog.returnFocus = document.activeElement;
  const select = document.getElementById('current-account-select');
  dialog.dataset.accountId = select?.value || '';
  const label = select?.selectedOptions[0]?.textContent;
  dialog.querySelector('#agent-token-account').textContent = label ? '“' + label + '”' : '';
  dialog.querySelector('[data-agent-cancel]').textContent = '取消';
  dialog.querySelector('#agent-token-name').readOnly = agentIssuing;
  dialog.style.display = 'flex';
  dialog.querySelector('.home-agent-token-body').scrollTop = 0;
  document.getElementById('agent-token-result')?.setAttribute('hidden', '');
  const value = document.getElementById('agent-token-value');
  if (value) value.value = '';
  const status = dialog.querySelector('.home-agent-copy-status');
  if (status) status.textContent = '';
  const submit = dialog.querySelector('[data-agent-submit]');
  if (submit) {
    submit.disabled = agentIssuing;
    submit.textContent = agentIssuing ? '等待上次请求…' : '生成 Token';
  }
  document.getElementById('agent-token-name')?.focus();
}

async function loadAccounts({ resetConfigs = false } = {}) {
  const revision = ++accountListRevision;
  const select = document.getElementById('current-account-select');
  if (!select) return;
  try {
    const [data, current] = await Promise.all([
      API.get('/api/accounts'),
      API.get('/api/accounts/current')
    ]);
    if (revision !== accountListRevision) return;
    _accounts = Array.isArray(data?.accounts) ? data.accounts : [];
    accountLoadFailed = false;
    const currentId = current?.account?.id || 'default';
    select.replaceChildren();
    _accounts.forEach(account => {
      const option = document.createElement('option');
      option.value = account.id;
      option.textContent = accountDisplayName(account);
      option.selected = account.id === currentId;
      select.appendChild(option);
    });
    renderAccountPicker();
    window.resetCreationConfigForAccount?.(currentId, { force: resetConfigs });
    return true;
  } catch (_) {
    if (revision !== accountListRevision) return;
    _accounts = [];
    accountLoadFailed = true;
    closeAccountPicker();
    select.replaceChildren();
    const option = document.createElement('option');
    option.textContent = '账号加载失败';
    select.appendChild(option);
    renderAccountPicker();
    return false;
  }
}

async function selectAccount(accountId) {
  if (!accountId) return;
  try {
    await API.post(`/api/accounts/${encodeURIComponent(accountId)}/select`, {});
    // A workspace must be reloaded under the new owner; active jobs continue
    // with their persisted project account and configuration snapshot.
    if (typeof exitWorkspace === 'function' && state?.currentProject) exitWorkspace();
    await loadAccounts();
    await loadProjects();
  } catch (_) {
    await loadAccounts();
  }
}

async function deleteCreativeAccount(account) {
  if (_deletingAccount) return;
  if (_accounts.length <= 1) {
    window.showToast('至少保留一个账号');
    return;
  }
  _deletingAccount = true;
  closeAccountPicker();
  try {
    const confirmed = await confirmAction('删除账号确认',
      `确定删除账号“${accountDisplayName(account)}”吗？删除后该账号将无法使用，所属项目和素材仍保留。删除当前账号后会自动切换到剩余账号。`,
      { confirm: '删除账号', danger: true });
    if (!confirmed) return;
    const wasCurrent = document.getElementById('current-account-select')?.value === account.id;
    await API.delete(`/api/accounts/${encodeURIComponent(account.id)}`);
    if (wasCurrent && typeof exitWorkspace === 'function' && state?.currentProject) exitWorkspace();
    await loadAccounts();
    if (wasCurrent) await loadProjects();
    window.showToast('账号已删除');
  } catch (_) {
    // Transport presents errors, including a concurrent last-account deletion.
    await loadAccounts();
  } finally {
    _deletingAccount = false;
    renderAccountPicker();
    document.getElementById('account-picker-trigger')?.focus();
  }
}

async function createCreativeAccount() {
  const dialog = ensureAccountDialog();
  _editingAccountId = null;
  const title = dialog.querySelector('#account-create-title');
  if (title) {
    title.textContent = '创建创作账号';
    title.hidden = false;
  }
  dialog.querySelector('[data-account-submit]').textContent = '创建并切换';
  dialog.style.display = 'flex';
  const input = document.getElementById('account-create-name');
  if (input) {
    input.value = '';
    window.setTimeout(() => input.focus(), 0);
  }
}

function editCurrentCreativeAccount() {
  const select = document.getElementById('current-account-select');
  const currentId = select?.value || _accounts[0]?.id;
  const current = _accounts.find(account => account.id === currentId);
  if (!current) {
    if (typeof window.showToast === 'function') window.showToast('当前账号尚未加载完成');
    return;
  }
  const dialog = ensureAccountDialog();
  _editingAccountId = current.id;
  const title = dialog.querySelector('#account-create-title');
  if (title) {
    title.textContent = '修改创作账号';
    title.hidden = false;
  }
  dialog.querySelector('[data-account-submit]').textContent = '保存修改';
  dialog.style.display = 'flex';
  const input = document.getElementById('account-create-name');
  if (input) {
    input.value = current.name || '';
    window.setTimeout(() => input.focus(), 0);
  }
}

function initAccountManagement() {
  document.getElementById('current-account-select')?.addEventListener('change', event => {
    selectAccount(event.target.value);
  });
  document.getElementById('account-picker-trigger')?.addEventListener('click', event => {
    event.stopPropagation();
    toggleAccountPicker();
  });
  document.addEventListener('click', event => {
    if (!event.target.closest('.account-switcher')) closeAccountPicker();
  });
  const picker = document.getElementById('account-picker-menu');
  const trigger = document.getElementById('account-picker-trigger');
  const navigatePicker = event => {
    if (!picker || !trigger || event.isComposing || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === 'Escape' && !picker.hidden) {
      event.preventDefault();
      event.stopPropagation();
      closeAccountPicker();
      trigger.focus();
      return;
    }
    if (!['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    if (picker.hidden) toggleAccountPicker();
    if (picker.hidden) return;
    const options = [...picker.querySelectorAll('.account-picker-option')];
    if (!options.length) return;
    // Traverse account choices, never a destructive action. Tab still reaches
    // the adjacent delete button and the permanent create-account entry.
    const row = event.target.closest('.account-picker-row');
    const current = options.indexOf(row?.querySelector('.account-picker-option'));
    let next = options.findIndex(option => option.getAttribute('aria-selected') === 'true');
    if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = options.length - 1;
    else if (current >= 0) next = (current + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length;
    const option = options[Math.max(0, next)];
    option.focus({ preventScroll: true });
    // Scroll the padded row, not only the inner button. Otherwise the
    // nearest-edge keyboard focus ring and adjacent delete icon are clipped.
    option.closest('.account-picker-row').scrollIntoView({ block: 'nearest', inline: 'nearest' });
  };
  trigger?.addEventListener('keydown', navigatePicker);
  picker?.addEventListener('keydown', navigatePicker);
  trigger?.closest('.account-switcher')?.addEventListener('focusout', event => {
    if (!picker?.hidden && event.relatedTarget && event.relatedTarget !== trigger &&
        !picker.contains(event.relatedTarget)) closeAccountPicker();
  });
  document.getElementById('btn-create-account')?.addEventListener('click', createCreativeAccount);
  document.getElementById('btn-edit-current-account')?.addEventListener('click', editCurrentCreativeAccount);
  document.getElementById('btn-open-agent')?.addEventListener('click', openAgentTokenDialog);
  document.getElementById('system-settings-open-agent')?.addEventListener('click', openAgentTokenDialog);
}

window.loadAccounts = loadAccounts;
window.initAccountManagement = initAccountManagement;
