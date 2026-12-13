const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const node = () => ({ style: {}, classList: { toggle() {} }, setAttribute() {} });
const buttons = {
  'ai-mode-segment': node(), 'btn-ai-mode-auto': node(), 'btn-ai-mode-manual': node(),
};
const toasts = [], reloads = [], requests = [];
let open = true;
const sandbox = {
  document: {
    getElementById: id => buttons[id],
    body: { classList: { contains: () => open, remove() {}, add() {} } },
  },
  state: { currentProject: { id: 'A', ai_mode: 'auto' }, currentStep: 2 },
  showToast: message => toasts.push(message),
  normalizeVisibleStep: value => value,
  API: { put: (url, body) => new Promise((resolve, reject) => requests.push({ url, body, resolve, reject })) },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/workspace_navigation.js'), 'utf8'), sandbox);
sandbox.navigateToStep = async step => reloads.push(step);
const project = (id, mode) => {
  sandbox.state.currentProject = id ? { id, ai_mode: mode } : null;
  open = Boolean(id);
  vm.runInContext('++aiModeWorkspaceSession; ++workspaceNavigationVersion', sandbox);
  if (id) sandbox.applyProjectAiMode(mode);
};
const isBusy = () => buttons['btn-ai-mode-manual'].disabled;

async function main() {
  const first = sandbox.setProjectAiMode('manual');
  assert.equal(isBusy(), true);
  await sandbox.setProjectAiMode('manual');
  assert.equal(requests.length, 1, 'rapid duplicate click must not start another write');
  project('B', 'auto');
  assert.equal(isBusy(), false);
  const other = sandbox.setProjectAiMode('manual');
  assert.equal(isBusy(), true);
  requests[0].resolve({success: true, ai_mode: 'manual'});
  await first;
  assert.equal(sandbox.state.currentProject.ai_mode, 'auto');
  assert.equal(isBusy(), true, 'A cannot reset B in-flight controls');
  assert.equal(toasts.length, 0);
  assert.equal(reloads.length, 0);
  sandbox.state.currentStep = 3;
  vm.runInContext('++workspaceNavigationVersion', sandbox);
  requests[1].resolve({success: true, ai_mode: 'manual'});
  await other;
  assert.equal(requests[1].url, '/api/projects/B/ai-mode');
  assert.equal(sandbox.state.currentProject.ai_mode, 'manual');
  assert.equal(isBusy(), false);
  assert.equal(reloads.length, 0, 'mode response does not send a user back after switching step');

  project('A', 'auto');
  sandbox.state.currentStep = 2;
  const sameIdOldSession = sandbox.setProjectAiMode('manual');
  project(null);
  project('A', 'auto');
  requests[2].reject(new Error('late previous visit'));
  await sameIdOldSession;
  assert.equal(toasts.length, 1);
  assert.equal(sandbox.state.currentProject.ai_mode, 'auto');
  const fresh = sandbox.setProjectAiMode('manual');
  requests[3].resolve({success: true, ai_mode: 'manual'});
  await fresh;
  assert.deepEqual(reloads, [2]);
  assert.equal(sandbox.state.currentProject.ai_mode, 'manual');
  console.log('AI mode ownership, ordering and single UI write checks passed');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
