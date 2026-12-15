// Real Chromium; every URL is handled in-memory. No server, files outside
// static/, model requests, live accounts, or real token issuance are involved.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

function holdRoute(label, setHandler) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Expected request: ' + label)), 8000);
    setHandler(route => { clearTimeout(timer); resolve(route); });
  });
}

async function main() {
  const browser = await chromium.launch({
    executablePath: process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath(),
    headless: true,
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1024, height: 650 }, reducedMotion: 'reduce' });
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const files = path.resolve(__dirname, '..', 'static');
    const course = { id: 'lesson', name: '旧课名', chapters: [{ id: 'chapter', name: '旧章名', projects: [] }] };
    const courses = [course];
    const created = [];
    const imports = [];
    const standalone = [{ id: 'video', name: '示例', step_status: {} }];
    const writes = [];
    let fail;
    let issuance;
    let packages;
    await page.route('**/*', route => {
      const { hostname, pathname } = new URL(route.request().url());
      if (hostname !== '127.0.0.1') return route.abort();
      if (!pathname.startsWith('/api/')) {
        const file = path.resolve(files, decodeURIComponent(pathname.slice(1)));
        if (!file.startsWith(files + path.sep) || !fs.statSync(file, { throwIfNoEntry: false })?.isFile()) {
          return route.fulfill({ status: 404 });
        }
        return route.fulfill({ path: file });
      }
      const method = route.request().method();
      const ok = json => route.fulfill({ json });
      if (method === 'GET') {
        if (pathname === '/api/courses/tree') return ok({ courses, standalone_projects: standalone });
        if (pathname === '/api/accounts') return ok({ accounts: [
          ...Array.from({ length: 16 }, (_, i) => ({ id: 'fixture-' + i, name: '长账号名称'.repeat(4) + i })),
          { id: 'default' },
        ] });
        if (pathname === '/api/accounts/current') return ok({ account: { id: 'default' } });
        if (pathname === '/api/creation-configs' && packages) return packages(route);
        return ok({ success: true, items: [], packages: [], settings: {}, images: [] });
      }
      if (pathname.endsWith('/agent-tokens')) return issuance(route);
      if (pathname === '/api/config/import-zip') {
        imports.push(route.request().postDataBuffer().toString());
        if (imports.at(-1) === 'bad') return route.fulfill({ status: 400, json: { detail: '配置包损坏' } });
        return ok({ success: true, missing_model_credentials: imports.at(-1) === 'partial' ? 2 : 0 });
      }
      if (method === 'PATCH') {
        const model = pathname === '/api/courses/lesson' ? course : course.chapters[0];
        model.name = route.request().postDataJSON().name;
        return ok({ name: model.name });
      }
      if (method === 'POST' && (pathname === '/api/courses' || pathname === '/api/courses/lesson/chapters')) {
        const entry = { id: 'created-' + created.length, name: route.request().postDataJSON().name, chapters: [], projects: [] };
        created.push([pathname, entry.name]);
        (pathname.endsWith('chapters') ? course.chapters : courses).push(entry);
        return ok(entry);
      }
      writes.push(pathname);
      if (pathname === '/api/projects') {
        const project = { id: 'id' + standalone.length, name: route.request().postDataJSON().name, step_status: {} };
        standalone.push(project);
        if (fail === 'lost') return route.abort();
        return ok({ success: true, project });
      }
      if (fail && pathname.endsWith(fail)) return route.fulfill({ status: 503, json: { detail: '模拟失败' } });
      return ok({ success: true });
    });
    await page.goto('http://127.0.0.1:8796/index.html');
    const by = selector => page.locator(selector).first();
    const press = key => page.keyboard.press(key);
    const focused = selector => by(selector).evaluate(el => el === document.activeElement);
    await by('.home-library-new-video-card').waitFor();

    await by('#account-picker-trigger').click();
    const accountList = by('#account-picker-menu');
    const menuBox = await accountList.boundingBox();
    const selectedBox = await by('.account-picker-option[aria-selected="true"]').boundingBox();
    assert.ok(menuBox.height <= 320 && menuBox.y + menuBox.height < page.viewportSize().height);
    assert.ok(selectedBox.y >= menuBox.y && selectedBox.y + selectedBox.height <= menuBox.y + menuBox.height);
    assert.ok(await accountList.evaluate(el => el.scrollHeight > el.clientHeight && el.scrollWidth <= el.clientWidth));
    await press('Home');
    assert.ok(await focused('.account-picker-option'));
    await press('End');
    assert.ok(await focused('.account-picker-option[aria-selected="true"]'));
    const lastRow = await by('.account-picker-row:has([aria-selected="true"])').boundingBox();
    assert.ok(lastRow.y + lastRow.height <= menuBox.y + menuBox.height);
    await press('Escape');
    assert.equal(await by('#account-picker-menu').isVisible(), false);
    assert.ok(await focused('#account-picker-trigger'));

    await by('#btn-create-account').click();
    await by('[data-account-submit]').click();
    assert.ok(await focused('#account-create-name[aria-invalid="true"]'));
    await press('Escape');
    await by('#btn-edit-current-account').click();
    assert.equal(await page.locator('#account-create-dialog .field-error, #account-create-dialog .inline-validation-notice:visible').count(), 0);
    await press('Escape');

    const exportButton = by('#btn-config-export');
    assert.equal((await exportButton.innerText()).trim(), '配置导出');
    assert.equal(await page.locator('.home-config-export-badge').count(), 0);
    await exportButton.hover();
    await by('#config-export-warning').waitFor();
    assert.match(await by('#config-export-warning').innerText(), /密钥/);
    await exportButton.click();
    await by('#modal-confirm').waitFor();
    assert.match(await by('#confirm-message').innerText(), /密钥/);
    await by('#btn-confirm-no').click();
    assert.ok(!writes.includes('/api/config/export-with-secrets-zip'), 'cancelling must not request the archive');

    const importFixture = async contents => {
      const file = page.waitForEvent('filechooser');
      await by('#btn-config-import').click();
      await (await file).setFiles({ name: '演示.zip', mimeType: 'application/zip', buffer: Buffer.from(contents) });
      await by('#btn-confirm-yes').click();
      await by('#btn-config-import:enabled').waitFor();
    };
    const result = by('#config-import-feedback');
    await importFixture('bad');
    await result.waitFor();
    assert.match(await result.innerText(), /导入失败：配置包损坏/);
    assert.equal(await page.locator('#toast-container .toast').count(), 0);
    await importFixture('ok');
    assert.match(await result.innerText(), /配置已导入并重新加载/);
    assert.equal(await page.getByText(/配置包损坏/).count(), 0);
    assert.equal(await result.getAttribute('role'), 'status');
    await importFixture('partial');
    assert.match(await result.innerText(), /补齐 2 项凭据/);
    assert.equal(await result.getAttribute('role'), 'alert');
    await importFixture('bad');
    assert.equal(await page.locator('#config-import-feedback').count(), 1);
    assert.equal(await page.getByText(/配置已导入/).count(), 0);
    assert.deepEqual(imports, ['bad', 'ok', 'partial', 'bad']);
    await by('#account-picker-trigger').click();
    await accountList.waitFor();
    await press('Escape');

    const openAgent = () => by('#btn-open-agent').click();
    await openAgent();
    const delayed = holdRoute('Agent placeholder', handler => { issuance = handler; });
    await by('[data-agent-submit]').click();
    const held = await delayed;
    await by('[data-agent-cancel]').click();
    await openAgent();
    assert.equal(await by('[data-agent-submit]').isDisabled(), true);
    await held.fulfill({ json: { token: { token: 'not-a-credential' } } });
    await page.waitForSelector('[data-agent-submit]:enabled');
    assert.equal(await by('#agent-token-value').inputValue(), '');
    issuance = route => route.fulfill({ json: { token: { token: 'not-a-credential' } } });
    await by('[data-agent-submit]').click();
    await by('#agent-token-result').waitFor();
    assert.equal(await by('#agent-token-account').textContent(), '“默认账号”');
    assert.equal(await by('#agent-token-name').isEditable(), false);
    await by('[data-agent-close]').click();
    assert.equal(await by('#agent-token-value').inputValue(), '');
    assert.ok(await focused('#btn-open-agent'));

    const search = by('#home-library-search-input');
    await search.focus();
    await search.evaluate(field => {
      field.value = 'shi';
      field.dispatchEvent(new InputEvent('input', { bubbles: true, isComposing: true }));
      if (!field.isConnected) throw new Error('An in-progress Chinese IME target was replaced');
      field.value = '示';
      field.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
    });
    assert.equal(await search.inputValue(), '示');
    assert.ok(await focused('#home-library-search-input'));
    await search.fill('');

    const menu = '.tree-overflow-menu.is-open';
    const addNode = async type => {
      if (type === 'course') await by('.stitch-tree-add-course').click();
      else {
        await by('.stitch-course-header .tree-overflow-trigger').click();
        await by(menu + ' [data-action="add-chapter"]').click();
      }
      await by('.text-input-modal input').waitFor();
    };
    for (const type of ['course', 'chapter']) {
      await addNode(type);
      await press('Enter');
      assert.ok(await focused('.text-input-modal input[aria-invalid="true"]'));
      await by('.text-input-modal input').fill('不应保存');
      await press('Escape');
      await by('.text-input-modal').waitFor({ state: 'detached' });
      assert.equal(created.length, 0, 'Esc cancels before any POST');
    }
    for (const [type, name] of [['course', '测试课程'], ['chapter', '测试章节']]) {
      await addNode(type);
      await by('.text-input-modal input').fill('  ' + name + '  ');
      await press('Enter');
      await by('[data-' + type + '-name="created-' + (type === 'course' ? 0 : 1) + '"]').waitFor();
    }
    assert.deepEqual(created, [['/api/courses', '测试课程'], ['/api/courses/lesson/chapters', '测试章节']]);
    for (const [type, label] of [['course', '新课名'], ['chapter', '新章名']]) {
      const row = type === 'course' ? '.stitch-course-header' : '.chapter-node-header';
      const trigger = by(row + ' .tree-overflow-trigger');
      await trigger.press('Enter');
      await press('Tab');
      assert.ok(await focused(menu + ' button'));
      await by(menu + ' [data-action="edit-' + type + '"]').click();
      assert.equal(await by(menu).isVisible(), false);
      await by('.inline-rename-input').fill(label);
      await press('Enter');
      await by('.inline-rename-input').waitFor({ state: 'detached' });
      const toggle = by(row + ' .tree-toggle');
      await toggle.click();
      assert.equal(await by(row + ' .' + type + '-name').textContent(), label);
      await toggle.click();
    }
    await by('.chapter-node-header .tree-overflow-trigger').click();
    await by(menu + ' [data-action="delete-chapter"]').click();
    await by('#modal-confirm').waitFor();
    assert.equal(await by('#btn-confirm-yes.danger').textContent(), '删除章节');
    assert.equal(await by(menu).isVisible(), false);
    await press('Escape');
    await by('.stitch-video-card').hover();
    await by('.stitch-video-more').click();
    await press('Tab');
    await press('Escape');
    assert.ok(await focused('.stitch-video-more'));
    assert.equal(await by('.stitch-video-menu').isVisible(), false);

    await by('.stitch-video-more').click();
    await by('.stitch-video-menu [data-action=edit-project]').click();
    await by('#edit-project-name').fill('');
    await by('#btn-edit-submit').click();
    assert.ok(await focused('#edit-project-name[aria-invalid=true]'));
    await by('#edit-project-name').fill('已更正');
    assert.equal(await page.locator('#modal-edit-project .field-error').count(), 0);
    await press('Escape');

    // Capture navigation, but let the real create handler prepare and submit
    // every request; the editor itself has an independent integration suite.
    await page.evaluate(() => { window.enterWorkspace = id => { window.lastEntered = id; }; });
    const create = () => by('.home-library-new-video-card').click();
    const submit = by('#btn-create-submit');
    const deferredPackages = holdRoute('creation packages', handler => { packages = handler; });
    await create();
    const pendingPackages = await deferredPackages;
    assert.ok(await submit.isDisabled());
    packages = null;
    await pendingPackages.fulfill({ json: { packages: [] } });
    await submit.click();
    assert.ok(await focused('#input-project-name[aria-invalid=true]'));
    assert.notEqual(await by('#modal-create .field-error').textContent(), '');
    assert.equal(writes.length, 0);
    const duration = by('[data-select-menu-for="input-project-target-duration"] .ppt-select-menu-trigger');
    await duration.click();
    await press('End');
    await press('Enter');
    assert.equal(await by('#input-project-target-duration').inputValue(), '30');
    await by('#btn-create-cancel').click();
    for (const fault of ['project-profile', 'steps/1/import', 'lost']) {
      fail = fault;
      const previous = standalone.length;
      await create();
      assert.equal(await by('#input-project-target-duration').inputValue(), '');
      await by('#input-project-name').fill('本地验证 ' + fault);
      await by('#input-project-article').fill('非付费示例文章');
      await by('[data-value="manual"]').click();
      await submit.click();
      await page.waitForFunction(() => document.getElementById('create-project-destination').textContent.includes('项目已创建')
        || document.getElementById('create-project-destination').textContent.includes('未确认'));
      if (fault === 'lost') {
        assert.ok(await submit.isDisabled());
        await by('#btn-create-cancel').click();
      } else {
        fail = null;
        await submit.click();
        await page.waitForFunction(id => window.lastEntered === id, 'id' + previous);
      }
      assert.equal(standalone.length, previous + 1);
    }
    assert.deepEqual(writes, [
      '/api/projects', '/api/projects/id1/project-profile', '/api/projects/id1/project-profile', '/api/projects/id1/steps/1/import',
      '/api/projects', '/api/projects/id2/project-profile', '/api/projects/id2/steps/1/import', '/api/projects/id2/steps/1/import',
      '/api/projects',
    ]);
    assert.deepEqual(errors, []);
    console.log('Home actions passed: menus, rename, late placeholder, create retries and unknown acknowledgement.');
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
