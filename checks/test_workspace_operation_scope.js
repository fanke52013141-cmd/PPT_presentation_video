// Real Chromium with local static assets, an intercepted API and no outside requests.
// Run with: PPT_STUDIO_TEST_BROWSER=/path/to/chromium node checks/test_workspace_operation_scope.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { chromium } = require('playwright');

const root = path.resolve(__dirname, '..', 'static');
const pageTypes = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css',
  '.svg': 'image/svg+xml', '.png': 'image/png' };
const deferred = () => {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
};

async function main() {
  const server = http.createServer((req, res) => {
    const relative = decodeURIComponent(new URL(req.url, 'http://localhost').pathname).replace(/^\/+/, '') || 'index.html';
    const target = path.resolve(root, relative);
    if (!target.startsWith(root + path.sep) || !fs.existsSync(target) || !fs.statSync(target).isFile()) {
      return res.writeHead(404).end();
    }
    res.setHeader('Content-Type', pageTypes[path.extname(target)] || 'application/octet-stream');
    return res.end(fs.readFileSync(target));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await chromium.launch({ headless: true, executablePath: process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath() });
    const page = await browser.newPage({ viewport: { width: 1366, height: 768 } });
    page.setDefaultTimeout(6000);
    const statusReads = [];
    const productionWrites = [];
    const scriptWrites = [];
    let failDraft = false;
    let savedScript = 'Original script';
    const scriptPlan = narration => ({ title: 'Fixture', slides: [
      { slide_id: 'slide_001', slide_title: 'Slide fixture', narration },
    ] });
    const releaseA = deferred();
    const gotA = deferred();
    const gotB = deferred();
    const project = id => ({ id, name: 'Fixture ' + id, ai_mode: 'auto', current_step: 2,
      step_status: { 1: 'completed', 2: 'in_progress' } });
    await page.route('**/*', async route => {
      const url = new URL(route.request().url());
      if (url.hostname !== '127.0.0.1') return route.abort();
      if (url.pathname === '/api/courses/tree') {
        const past = { latest_output_at: '2026-01-01T00:00:00', latest_output_type: 'video' };
        return route.fulfill({ json: { courses: [], standalone_projects: [
          ...['A', 'B'].map(project),
          { ...project('Stale'), ...past, step_status: { 1: 'completed', 2: 'completed', 8: 'pending_reconfirmation' } },
          { ...project('Legacy'), ...past, step_status: {} },
        ] } });
      }
      const stateMatch = /^\/api\/projects\/([AB])\/one-click-generate\/status$/.exec(url.pathname);
      if (stateMatch) {
        const key = stateMatch[1];
        statusReads.push(key);
        if (key === 'A') {
          gotA.resolve();
          await releaseA.promise;
        } else {
          gotB.resolve();
        }
        try {
          return await route.fulfill({ json: { success: true, status: {
            project_id: key, status: key === 'A' ? 'idle' : 'paused', stages: [],
          } } });
        } catch (error) {
          // Workspace closure may cancel the obsolete A request proactively.
          if (key !== 'A') throw error;
          return;
        }
      }
      if (/\/one-click-(?:generate|pause)$/.test(url.pathname) && route.request().method() === 'POST') {
        productionWrites.push(url.pathname);
        return route.fulfill({ json: { success: true, status: { status: 'running', stages: [] } } });
      }
      if (url.pathname === '/api/projects/B/steps/2/script/result') {
        if (route.request().method() === 'PUT') {
          const next = route.request().postDataJSON().slides[0].narration;
          scriptWrites.push(next);
          if (failDraft) return route.fulfill({ status: 500, json: { detail: 'Temporary fixture save failure' } });
          savedScript = next;
        }
        return route.fulfill({ json: { success: true, script_plan: scriptPlan(savedScript) } });
      }
      if (/^\/api\/projects\/[AB]$/.test(url.pathname)) {
        return route.fulfill({ json: project(url.pathname.slice(-1)) });
      }
      if (url.pathname === '/api/accounts/current') return route.fulfill({ json: { account: { id: 'default' } } });
      if (url.pathname === '/api/accounts') return route.fulfill({ json: { accounts: [{ id: 'default' }] } });
      if (url.pathname.startsWith('/api/')) {
        return route.fulfill({ json: { success: false, settings: {}, packages: [], projects: [], accounts: [] } });
      }
      return route.continue();
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/index.html`);
    const homeProject = name => page.locator('#page-home .stitch-video-name').filter({ hasText: new RegExp('^Fixture ' + name + '$') });
    const progress = name => page.getByRole('progressbar', { name: 'Fixture ' + name + ' 完成进度' });
    await progress('Stale').waitFor();
    assert.ok(Number(await progress('Stale').getAttribute('aria-valuenow')) < 100);
    assert.equal(await progress('Legacy').getAttribute('aria-valuenow'), '100');
    assert.match(await progress('Legacy').getAttribute('aria-valuetext'), /7 \/ 7/);
    await homeProject('A').click();
    await gotA.promise;
    await page.locator('#btn-back-home').click();
    await homeProject('B').click();
    await gotB.promise;
    await page.waitForFunction(() => document.querySelector('#one-click-status')?.textContent.includes('已暂停'));
    releaseA.resolve();
    // Cover the former 500 ms double-patching window and give the old response
    // enough time to arrive. All real writes are intercepted even on old code.
    await page.waitForTimeout(650);
    assert.deepEqual(statusReads, ['A', 'B'], 'one initial status request per workspace');
    assert.deepEqual(productionWrites, [], 'late idle must not resume a different, paused project');
    assert.match(await page.locator('#one-click-status').textContent(), /已暂停/);

    // Inject a failed editor flush at its public boundary; exercise the exact
    // Back Home button and verify that no lifecycle event is emitted.
    await page.evaluate(() => {
      window.fixtureOriginalStep2Flush = window.flushStep2PendingSaves;
      window.flushStep2PendingSaves = async () => false;
      window.closedForTest = 0;
      document.addEventListener('ppt:workspace-closed', () => { window.closedForTest += 1; });
    });
    await page.locator('#btn-back-home').click();
    await page.getByText('当前修改保存失败，已保留草稿。请重试保存后再离开。').waitFor();
    assert.equal(await page.evaluate(() => window.PPTStudio.runtime.state.currentProject.id), 'B');
    assert.equal(await page.evaluate(() => window.closedForTest), 0);
    assert.equal(await page.locator('#btn-confirm-yes').textContent(), '放弃并离开');
    assert.equal(await page.locator('#btn-confirm-no').textContent(), '继续编辑');
    await page.locator('#btn-confirm-no').click();
    await page.evaluate(() => { window.flushStep2PendingSaves = window.fixtureOriginalStep2Flush; });
    await page.locator('#btn-back-home').click();
    await page.waitForFunction(() => !window.PPTStudio.runtime.state.currentProject);
    assert.equal(await page.evaluate(() => window.closedForTest), 1);
    const openB = () => homeProject('B').click();
    await openB();
    await page.waitForFunction(() => !document.getElementById('page-workspace').inert
      && window.PPTStudio.runtime.state.step2ScriptPlan?.slides[0]?.narration === 'Original script');
    const script = page.locator('#step2-script-slides textarea[data-script-field="narration"]');
    await script.fill('Saved before leaving');
    await page.locator('#btn-back-home').click();
    await page.waitForFunction(() => !window.PPTStudio.runtime.state.currentProject);
    assert.deepEqual(scriptWrites, ['Saved before leaving'], 'pure narration change is persisted exactly once');
    await openB();
    await page.waitForFunction(() => !document.getElementById('page-workspace').inert
      && window.PPTStudio.runtime.state.step2ScriptPlan?.slides[0]?.narration === 'Saved before leaving');

    failDraft = true;
    // Keep the edit and navigation in the same browser turn: the scenario
    // tests a failed navigation flush, not a separate 700 ms autosave attempt.
    await script.evaluate(input => {
      input.value = 'Keep this on failure';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      document.getElementById('btn-back-home').click();
    });
    await page.locator('#btn-confirm-no').click();
    assert.equal(await script.inputValue(), 'Keep this on failure');
    assert.equal(await page.evaluate(() => window.PPTStudio.runtime.state.currentProject.id), 'B');
    failDraft = false;
    await page.locator('#btn-back-home').click();
    await page.waitForFunction(() => !window.PPTStudio.runtime.state.currentProject);
    assert.deepEqual(scriptWrites, ['Saved before leaving', 'Keep this on failure', 'Keep this on failure']);
    console.log('Workspace lifecycle checks passed: cross-project scope, one status request per entry, pure-draft save, and retry.');
  } finally {
    if (browser) await browser.close();
    server.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
