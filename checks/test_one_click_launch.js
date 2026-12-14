// Real workspace and dialogs, with in-memory routes only. Never contact a model.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

async function run() {
  const browser = await chromium.launch({
    executablePath: process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath(), headless: true,
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1024, height: 650 }, reducedMotion: 'reduce', serviceWorkers: 'block' });
    page.setDefaultTimeout(9000);
    const errors = [], writes = [], projects = new Map(), statuses = new Map();
    page.on('pageerror', error => errors.push(error.message));
    const root = path.resolve(__dirname, '../static');
    let holdSave;
    await page.route('**/*', async route => {
      const req = route.request();
      const { hostname, pathname } = new URL(req.url());
      if (hostname !== '127.0.0.1') return route.abort();
      if (!pathname.startsWith('/api/')) {
        const file = path.resolve(root, decodeURIComponent(pathname.slice(1)));
        if (!file.startsWith(root + path.sep) || !fs.statSync(file, { throwIfNoEntry: false })?.isFile()) {
          return route.fulfill({ status: 404 });
        }
        return route.fulfill({ path: file });
      }
      const ok = json => route.fulfill({ json });
      const method = req.method();
      if (method !== 'GET') writes.push(pathname);
      if (pathname === '/api/courses/tree') return ok({ courses: [], standalone_projects: [...projects.values()] });
      if (pathname === '/api/accounts/current') return ok({ account: { id: 'default' } });
      if (pathname === '/api/projects' && method === 'POST') {
        const { name, ai_mode } = req.postDataJSON();
        const project = { id: name, name, ai_mode, current_step: 1, step_status: {} };
        projects.set(name, project);
        return ok({ success: true, project });
      }
      const [, id, action] = pathname.match(/^\/api\/projects\/([^/]+)\/?(.*)$/) || [];
      const project = projects.get(id);
      if (project) {
        if (!action) return ok(project);
        if (action === 'ai-mode') {
          project.ai_mode = req.postDataJSON().ai_mode;
          return ok({ success: true, ai_mode: project.ai_mode });
        }
        if (action === 'steps/1/import') {
          if (holdSave) await holdSave();
          project.step_status['1'] = 'completed';
          project.content = '正文';
          return ok({ success: true, brief: { title: '示例', content: project.content } });
        }
        if (action === 'steps/1/result') return ok({ success: !!project.content, brief: { content: project.content } });
        if (action === 'one-click-generate/status') {
          return ok({ success: true, status: statuses.get(id) || { project_id: id, status: 'idle' } });
        }
        if (action === 'one-click-generate') {
          const status = { project_id: id, status: 'paused', current_stage: 'preflight',
            stages: [{ id: 'preflight', status: 'failed', blocking_errors: ['未配置 LLM API Key', '未配置图片模型', '未配置 TTS'] }] };
          statuses.set(id, status);
          return ok({ success: true, status });
        }
      }
      return ok({ success: true, accounts: [], items: [], packages: [], settings: {}, images: [] });
    });
    const el = selector => page.locator(selector).first();
    const launches = () => writes.filter(url => url.endsWith('/one-click-generate'));
    const home = async () => { await el('#btn-back-home').click(); await el('#page-home').waitFor(); };
    const create = async (name, content = '', manual = false) => {
      await el('[aria-label^="新建视频"]:visible').click();
      await el('#btn-create-submit:enabled').waitFor();
      await el('#input-project-name').fill(name);
      if (content) await el('#input-project-article').fill(content);
      if (manual) await el('[data-profile-option="ai_mode"][data-value="manual"]').click();
      assert.equal(await el('#btn-create-submit').textContent(), !content ? '创建草稿' : manual ? '创建项目' : '创建并生成视频');
      const read = page.waitForResponse(res => res.url().endsWith('/' + name + '/one-click-generate/status'));
      await el('#btn-create-submit').click();
      await read;
    };
    const preflight = el('#one-click-preflight-notice');
    const generate = el('#step1-btn-generate-video');
    const editor = el('#step1-markdown-editor');
    await page.goto('http://127.0.0.1:8796/index.html');
    await create('direct', '正文');
    await preflight.waitFor();
    await el('#one-click-preflight-notice button').click();
    await el('[data-resolve="models"]').waitFor();
    assert.ok(await el('#btn-one-click-pause').isHidden());
    assert.ok(await el('#btn-one-click-restart').isHidden());
    assert.ok(await el('[data-copy-error]').evaluate(node => node.scrollWidth <= node.clientWidth + 1));
    await el('#btn-one-click-close-icon').click();
    await home();
    await create('draft');
    assert.ok(await preflight.isHidden(), 'previous project failure must not bleed into this draft');
    assert.ok(await generate.isDisabled());
    await editor.fill('正文');
    await generate.click();
    // The dialog opens only after the fresh one-click status response.
    await page.locator('#confirm-message').filter({ hasText: /保存当前文章.*费用/ }).waitFor();
    await el('#btn-confirm-no').click();
    assert.equal(writes.filter(url => url.includes('/draft/steps/1/import')).length, 0, 'cancel must not persist');
    assert.equal(launches().length, 1);
    await generate.evaluate(button => { button.click(); button.click(); });
    await el('#btn-confirm-yes').click();
    await preflight.waitFor();
    assert.deepEqual(writes.slice(-2), ['/api/projects/draft/steps/1/import', '/api/projects/draft/one-click-generate']);
    await home();
    await create('manual', '正文', true);
    assert.ok(await generate.isHidden());
    await el('#btn-one-click-generate').click();
    await el('[data-resolve="auto"]').waitFor();
    assert.ok(await el('#btn-one-click-start').isHidden());
    await el('[data-resolve="auto"]').click();
    await el('#btn-one-click-start:visible').waitFor();
    assert.equal(await el('#btn-one-click-start').textContent(), '生成视频');
    await el('#btn-one-click-close-icon').click();
    await home();
    await create('changing');
    await editor.fill('正文');
    let release;
    const saving = new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('No article import before generation')), 9000);
      holdSave = () => new Promise(done => { clearTimeout(timer); release = done; resolve(); });
    });
    await generate.click();
    await el('#btn-confirm-yes').click();
    await saving;
    await editor.fill('提交流程中又改了文章');
    release();
    await el('#step1-btn-generate-video:enabled').waitFor();
    assert.equal(await editor.innerText(), '提交流程中又改了文章');
    holdSave = null;
    await el('#step1-btn-submit').click();
    await el('#step-panel-2:visible').waitFor();
    await home();
    for (const [id, state] of [['manual', 'idle'], ['direct', 'failed']]) {
      statuses.set(id, { project_id: id, status: state, current_stage: state === 'failed' ? 'images' : '' });
      await page.evaluate(id => window.enterWorkspace(id), id);
      await el('#btn-one-click-generate').click();
      await page.waitForFunction(text => document.querySelector('#btn-one-click-start').textContent === text,
        state === 'idle' ? '生成视频' : '智能继续');
      assert.equal(await el('#btn-one-click-restart').isVisible(), state === 'failed');
      await el('#btn-one-click-close-icon').click();
      await home();
    }
    assert.deepEqual(launches(), ['/api/projects/direct/one-click-generate', '/api/projects/draft/one-click-generate']);
    assert.deepEqual(errors, []);
    console.log('One-click launch passed: direct, draft, cancel, double click, edit during save, manual, reopen and preflight.');
  } finally {
    await browser.close();
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
