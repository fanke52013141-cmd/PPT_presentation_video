const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const flow = require('../static/flow');
const source = fs.readFileSync(path.join(__dirname, '../static/output_render.js'), 'utf8');
const start = source.indexOf('async function refreshStep8DigitalHumanStatus(');
const end = source.indexOf('function formatProjectTotalElapsed', start);

async function main() {
  const box = {classList: {toggle() {}, add() {}}};
  const message = {};
  let checks = 0;
  const sandbox = {
    document: { documentElement: {dataset: {pptEdition: 'portable'}},
      getElementById: id => id.endsWith('status') ? box : message },
    window: { DigitalHumanPanel: { getOutputStatus: async () => { checks++; return {enabled: true, canRender: false, message: 'blocked'}; } } },
    state: {currentProject: {id: 'fixture'}}, workspaceNavigationVersion: 1,
    isCurrentWorkspaceProject: id => id === 'fixture',
  };
  vm.runInNewContext(source.slice(start, end), sandbox);
  const portable = await sandbox.refreshStep8DigitalHumanStatus();
  assert.equal(portable.canRender, true);
  assert.equal(portable.enabled, false);
  assert.equal(checks, 0);
  assert.equal(flow.nextAfterAnnotations('portable'), 8);
  assert.deepEqual(flow.displayFlow({edition:'portable'}).map(row => row.displayNumber), [1,2,3,4,5,6,8]);

  delete sandbox.document.documentElement.dataset.pptEdition;
  assert.equal(flow.nextAfterAnnotations(), 9);
  const full = await sandbox.refreshStep8DigitalHumanStatus();
  assert.equal(full.canRender, false);
  assert.equal(full.message, 'blocked');
  assert.equal(checks, 1);
  sandbox.window.DigitalHumanPanel = null;
  const unknown = await sandbox.refreshStep8DigitalHumanStatus();
  assert.equal(unknown.unknown, true);
  assert.equal(unknown.canRender, false);
  console.log('Full and portable presenter routing/export gates verified');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
