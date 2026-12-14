// The same editor DOM is reused across projects. A late response only owns
// the opening that requested it, never a later visit to the same project.
const earlyDialogSessions = new WeakMap();

function beginEarlyDialog(modal, bodySelector, actionSelector, retry) {
  const projectId = state.currentProject?.id;
  const version = workspaceNavigationVersion;
  const body = modal.querySelector(bodySelector);
  const actions = [...modal.querySelectorAll(actionSelector)];
  const notice = document.createElement('div');
  notice.className = 'early-dialog-status';
  notice.setAttribute('role', 'status');
  notice.textContent = '正在读取设置…';
  modal.querySelector('.early-dialog-status')?.remove();
  body.before(notice);
  const session = {
    locked: true,
    current: () => earlyDialogSessions.get(modal) === session
      && modal.style.display === 'flex' && isCurrentWorkspaceProject(projectId, version),
    busy(value) {
      if (!session.current()) return;
      session.locked = value;
      body.inert = value;
      body.setAttribute('aria-busy', String(value));
      for (const button of actions) button.disabled = value;
    },
    ready() {
      if (!session.current()) return;
      notice.remove();
      body.removeAttribute('data-early-loading');
      body.scrollTop = 0;
      session.busy(false);
    },
    failed() {
      if (!session.current()) return;
      notice.textContent = '无法读取设置，未修改原有内容。';
      const again = document.createElement('button');
      again.className = 'secondary';
      again.type = 'button';
      again.textContent = '重新加载';
      again.addEventListener('click', retry, { once: true });
      notice.append(again);
      body.setAttribute('aria-busy', 'false');
    },
  };
  earlyDialogSessions.set(modal, session);
  body.setAttribute('data-early-loading', '');
  modal.style.display = 'flex';
  session.busy(true);
  return session;
}

function editableEarlyDialog(modal) {
  const session = earlyDialogSessions.get(modal);
  return session?.current() && !session.locked
    ? session : null;
}
