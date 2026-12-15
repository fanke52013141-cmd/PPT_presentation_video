// Optional real Chromium regression. Serves only static assets on loopback;
// every API route is intercepted. No production server, account or model.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');

const staticRoot = path.resolve(process.env.PPT_STUDIO_TEST_STATIC || path.join(__dirname, '..', 'static'));
const mimeTypes = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.png': 'image/png' };
const fixturePng = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/O+YAAAAASUVORK5CYII=', 'base64');

async function main() {
  const server = http.createServer((req, res) => {
    const pathname = decodeURIComponent(new URL(req.url, 'http://localhost').pathname);
    const file = path.resolve(staticRoot, pathname.replace(/^\/+/, '') || 'index.html');
    if (!file.startsWith(staticRoot + path.sep) || !fs.existsSync(file) || !fs.statSync(file).isFile()) return res.writeHead(404).end();
    res.setHeader('Content-Type', mimeTypes[path.extname(file)] || 'application/octet-stream');
    return res.end(fs.readFileSync(file));
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const base = `http://127.0.0.1:${server.address().port}`;
  let browser;
  try {
    browser = await chromium.launch({
      headless: true, executablePath: process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath(),
      args: ['--disable-dev-shm-usage', '--no-sandbox'],
    });
    const page = await browser.newPage({viewport: {width: 1366, height: 768}});
    const unexpected = [];
    const writes = [];
    page.on('pageerror', error => unexpected.push(error.message));
    const project = {
      id: 'fixture', name: 'Early dialog fixture', ai_mode: 'auto',
      current_step: 3, audio_confirmed: true, presentation_mode: 'reveal',
      step_status: {'1': 'completed', '2': 'completed', '3': 'completed', '4': 'completed',
        '5': 'completed', '6': 'completed', '7': 'pending_reconfirmation'},
    };
    const spoken = {id: 'b1', group_id: 'g1', spoken_text: '测试旁白', tts_text: '测试旁白'};
    const slide = {slide_id: 'slide_001', groups: [{
      id: 'g1', narration_beat_id: 'b1', spoken_text: spoken.spoken_text, visible_text: '测试句段',
      box: {x: 5, y: 5, w: 20, h: 20},
    }]};

    page.setDefaultTimeout(10000);
    let releaseFirst;
    const firstRead = new Promise(resolve => { releaseFirst = resolve; });
    let reads = 0, failBackground = true;
    await page.route('**/*', async route => {
      const req = route.request(), url = new URL(req.url());
      if (url.origin !== base) return route.abort();
      if (!url.pathname.startsWith('/api/')) return route.continue();
      if (url.pathname === '/api/projects/fixture') return route.fulfill({json: project});
      if (url.pathname === '/api/accounts/current') return route.fulfill({json: {account: {id: 'default'}}});
      if (url.pathname === '/api/accounts') return route.fulfill({json: {accounts: [{id: 'default'}]}});
      if (url.pathname === '/api/courses/tree') return route.fulfill({json: {courses: [], standalone_projects: [project]}});
      if (url.pathname.endsWith('/slides/slide_001/image')) return route.fulfill({body: fixturePng, contentType: 'image/png'});
      if (url.pathname.endsWith('/steps/2/result')) return route.fulfill({json: {success: true, contract: {slides: [{
        slide_id: 'slide_001', narration_beats: [spoken],
      }]}}});
      if (url.pathname.endsWith('/steps/5/result') && req.method() === 'GET') {
        return route.fulfill({json: {success: true, manifest: {slides: [slide]}, manifest_sha256: 'mask-read'}});
      }
      if (url.pathname.endsWith('/steps/5/result') && req.method() === 'PUT') {
        writes.push({path: url.pathname, body: req.postDataJSON()});
        return route.fulfill({json: {success: true, manifest_sha256: 'mask-written'}});
      }
      if (url.pathname.endsWith('/steps/6/result')) return route.fulfill({json: {success: true, beats: {
        slides: [{slide_id: 'slide_001', beats: [spoken]}],
      }}});
      if (url.pathname.endsWith('/steps/7/audio-status')) return route.fulfill({json: {
        success: true, complete: true, slides: [{slide_id: 'slide_001', audio_exists: true, complete: true}],
      }});
      if (url.pathname.endsWith('/steps/3/images')) return route.fulfill({json: {success: true, images: [{slide_id: 'slide_001'}]}});

      const respond = payload => route.fulfill({json: {success: true, ...payload}});
      if (url.pathname.endsWith('/steps/3/prompts')) return respond({prompts: []});
      if (url.pathname.endsWith('/steps/3/prompt-settings')) {
        const first = ++reads === 1;
        if (first) await firstRead;
        return respond({prompts: {system_content: first ? '已关闭的旧内容' : '本次读取'}});
      }
      if (url.pathname.endsWith('/storyboard-background') && req.method() === 'GET') {
        if (failBackground) return route.fulfill({status: 503, json: {detail: '测试服务异常'}});
        return respond({background: {mode: 'solid', solid_color: '#ABCDEF'}});
      }
      if (url.pathname.endsWith('/ip-characters')) {
        if (req.method() === 'POST') writes.push(url.pathname);
        return respond({data: {enabled: false, characters: []}});
      }
      if (url.pathname.endsWith('/image-style') || url.pathname.endsWith('/image-style/project-templates/one')) {
        return respond({style: {system_content: '已有的风格'}, references: {images: [{index: 0, url: '/api/projects/fixture/slides/slide_001/image'}]}});
      }
      if (url.pathname.endsWith('/image-style/project-templates')) {
        return respond({templates: [{id: 'one', name: '长名称'.repeat(26)}]});
      }
      if (url.pathname.endsWith('/reference-images') && req.method() === 'GET') {
        return respond({references: {images: [{index: 0, url: '/api/projects/fixture/slides/slide_001/image'}]}});
      }
      if (url.pathname.endsWith('/settings/narration-annotation')) {
        return respond({prompts: {system_content: '系统', output_example: '示例'}});
      }
      if (url.pathname.endsWith('/settings/ai-mask')) return respond({settings: {}, prompts: {}});
      if (url.pathname.endsWith('/subtitle-settings')) return respond({fonts: []});
      if (req.method() !== 'GET') writes.push(url.pathname);
      return respond({settings: {}, projects: [], courses: [], items: [], packages: []});
    });

    async function openStep(number) {
      project.current_step = number;
      await page.goto(base + '/index.html', {waitUntil: 'domcontentloaded'});
      await page.getByText('Early dialog fixture', {exact: true}).first().click();
      await page.locator('#step-panel-' + number).waitFor();
    }
    const click = selector => page.locator(selector).first().click();
    const close = () => page.keyboard.press('Escape');
    async function openLegacyMenu() {
      await click('#btn-open-creation-config-management');
      await click('#creation-config-tab-prompts');
      const area = page.locator('#creation-config-legacy-prompts');
      if (!await area.evaluate(node => node.open)) await area.locator('summary').click();
    }
    for (const width of [1366, 1024]) {
      await page.setViewportSize({width, height: width === 1366 ? 768 : 650});
      await page.goto(base + '/index.html', {waitUntil: 'domcontentloaded'});
      await click('#btn-open-model-management');
      const dialog = page.locator('#modal-model-management [role="dialog"]');
      const initial = await dialog.evaluate(el => [el.offsetHeight, el.offsetTop]);
      for (const kind of ['image', 'tts', 'text']) {
        await click(`[data-model-kind="${kind}"]`);
        const current = await dialog.evaluate(el => [el.offsetHeight, el.offsetTop]);
        assert.deepEqual(current, initial);
        if (kind === 'tts') {
          const provider = page.locator('label:has(#model-form-tts-provider) .ppt-select-menu-trigger');
          await provider.click();
          const lastOption = page.getByRole('option', {name: 'ComfyUI / IndexTTS（本地）', exact: true});
          await lastOption.hover();
          await page.mouse.wheel(0, 200);
          await lastOption.click();
          await page.locator('#model-form-comfyui').waitFor();
          assert.deepEqual(await dialog.evaluate(el => [el.offsetHeight, el.offsetTop]), initial);
          assert.equal(await page.locator('#model-form-comfyui').evaluate(el => getComputedStyle(el).backgroundColor), 'rgba(0, 0, 0, 0)');
        }
      }
      await click('#btn-model-management-close-icon');
      await page.locator('#modal-model-management').waitFor({state: 'hidden'});
    }
    await page.setViewportSize({width: 1366, height: 768});
    await openStep(3);
    assert.equal(await page.locator('header.app-header').evaluate(el => el.offsetHeight), 36);
    assert.equal(await page.locator('.stitch-video-play').count(), 0);
    // An old response after closing and reopening must not replace a newer edit.
    assert.equal(await page.locator('#page-workspace #step3-btn-prompt-settings').count(), 0);
    await openLegacyMenu();
    const oldRequest = page.waitForRequest(request => request.url().endsWith('/steps/3/prompt-settings'));
    await click('#creation-config-legacy-image_generation');
    const old = await oldRequest;
    assert.equal(await page.locator('#btn-step3-prompt-save').isDisabled(), true);
    await close();
    await click('#creation-config-legacy-image_generation');
    const prompt = page.locator('#step3-image-system-prompt');
    await page.locator('#btn-step3-prompt-save:enabled').waitFor();
    assert.equal(await prompt.inputValue(), '本次读取');
    await prompt.fill('用户新编辑');
    releaseFirst();
    await (await old.response()).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(await prompt.inputValue(), '用户新编辑');
    await close();
    await close();
    await page.locator('#modal-creation-config-management').waitFor({state:'hidden'});

    for (const viewport of [{width: 1366, height: 768}, {width: 1024, height: 650}]) {
      await page.setViewportSize(viewport);
      for (const [trigger, overlay, header, closeButton] of [
        ['#creation-config-legacy-image_generation', '#modal-step3-prompt-settings', '.prompt-title-row', '[data-modal-close]'],
        ['#step3-btn-image-style-panel', '#modal-style-reference-manager', '.style-ref-header', '#btn-style-ref-x'],
        ['#step3-btn-ip-character', '#modal-ip-character', '.prompt-title-row', '[data-modal-close]'],
      ]) {
        const nested = trigger.startsWith('#creation-config-legacy-');
        if (nested) await openLegacyMenu();
        await click(trigger);
        const dialog = page.locator(overlay + ' [role="dialog"]');
        const closeControl = dialog.locator(header + ' ' + closeButton);
        assert.equal(await closeControl.evaluate(el => el.offsetHeight), 36);
        assert.equal(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
        await closeControl.click();
        await dialog.waitFor({state: 'hidden'});
        if (nested) {
          await close();
          await page.locator('#modal-creation-config-management').waitFor({state:'hidden'});
        }
      }
    }
    await page.setViewportSize({width: 390, height: 844});
    await click('#step3-btn-background-settings');
    const retry = page.locator('#modal-storyboard-background .early-dialog-status button');
    await retry.waitFor();
    assert.equal(await page.locator('#btn-storyboard-bg-save').isDisabled(), true);
    assert.equal(await page.locator('.storyboard-bg-body').isVisible(), false);
    failBackground = false;
    await retry.click();
    await page.locator('#btn-storyboard-bg-save:enabled').waitFor();
    const hex = page.locator('#storyboard-bg-color-text');
    assert.equal(await hex.inputValue(), 'ABCDEF');
    await hex.fill('#123456');
    assert.equal(await hex.inputValue(), '123456');
    await hex.fill('FF');
    await click('#btn-storyboard-bg-save');
    assert.equal(await hex.getAttribute('aria-invalid'), 'true');
    assert.equal(writes.some(url => String(url).endsWith('/storyboard-background')), false);
    await close();

    await click('#step3-btn-ip-character');
    await click('#ip-character-btn-add');
    await click('#ip-character-btn-add');
    assert.equal(await page.locator('.ip-character-card').count(), 2);
    assert.equal(await page.locator('#ip-character-btn-add').isDisabled(), true);
    await page.locator('.ip-char-name').first().fill('首个');
    await page.locator('.ip-char-name').last().fill('未提交草稿');
    await click('.ip-character-btn-save');
    await page.waitForFunction(() => document.querySelector('.ip-character-card-header strong').textContent === '首个');
    assert.equal(await page.locator('.ip-char-name').last().inputValue(), '未提交草稿');
    assert.equal(writes.filter(url => String(url).endsWith('/ip-characters')).length, 1);
    await close();

    await click('#step3-btn-image-style-panel');
    await page.locator('#btn-style-apply:enabled').waitFor();
    const name = page.locator('[data-template-id="one"] .style-template-name');
    await name.press('Enter');
    assert.equal(await name.getAttribute('aria-pressed'), 'true');
    assert.equal(await name.evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
    assert.equal(await page.locator('.style-template-delete').getAttribute('aria-label'), '删除模板 ' + '长名称'.repeat(26));
    const priorWrites = writes.length;
    await click('#btn-style-panel-template-save');
    await page.getByText('保存图片风格模板', {exact: true}).waitFor();
    await close();
    await click('[data-style-tab="manual"]');
    await click('#style-ref-list .style-ref-delete-one');
    await page.locator('#modal-confirm').waitFor();
    await close();
    await click('[data-style-tab="reverse"]');
    const inp = page.locator('#style-panel-reverse-files');
    const files = Array.from({length: 4}, (_, i) => ({name: i + '.png', mimeType: 'image/png', buffer: fixturePng}));
    await inp.setInputFiles(files);
    assert.equal(await inp.evaluate(el => el.files.length), 0);
    await inp.setInputFiles(files.slice(0, 3));
    await page.locator('#style-panel-reverse-preview .style-ref-upload-button').waitFor();
    await click('#btn-style-apply');
    assert.equal(await page.locator('#modal-style-reference-manager').isVisible(), true);
    assert.equal(writes.length, priorWrites);
    await close();

    await openStep(5);
    await click('#step5-btn-new-block');
    const selectedHead = page.locator('.mask-block-card.highlight-glow .mask-block-head');
    const firstBlock = selectedHead.locator('xpath=..');
    const previousIndex = await firstBlock.evaluate(el => [...el.parentElement.children].indexOf(el));
    const selectedColor = await selectedHead.evaluate(el => getComputedStyle(el).backgroundColor);
    await click('#step5-btn-new-block');
    const previousBlock = page.locator('#step5-boxes-list > .mask-block-card').nth(previousIndex);
    assert.equal(await previousBlock.evaluate(el => el.classList.contains('highlight-glow')), false);
    // Selection must move with the active block, not paint the old block as active.
    assert.equal(await selectedHead.count(), 1);
    assert.equal(await selectedHead.evaluate(el => getComputedStyle(el).backgroundColor), selectedColor);
    assert.notEqual(await previousBlock.locator('.mask-block-head').evaluate(el => getComputedStyle(el).backgroundColor), selectedColor);
    await click('#step5-btn-ai-mask-settings');
    const hint = page.locator('#modal-ai-mask-settings .ai-mask-help').first();
    await hint.press('Enter');
    assert.equal(await hint.getAttribute('aria-expanded'), 'true');
    const threshold = page.locator('#ai-mask-param-white_threshold');
    await threshold.fill('9999999');
    await click('#btn-ai-mask-settings-save');
    assert.equal(await threshold.getAttribute('aria-invalid'), 'true');
    const error = await page.locator('#modal-ai-mask-settings .field-error').first().boundingBox();
    assert(error.y >= 0 && error.y + error.height <= 844);
    await close();
    await click('#step5-btn-subtitle-settings');
    const controls = page.locator('#modal-subtitle-settings .subtitle-settings-controls');
    await controls.waitFor();
    const box = await controls.boundingBox();
    assert(box.x >= 0 && box.x + box.width <= 390);
    await close();
    await click('#step5-btn-fullscreen');
    const title = await page.locator('#step5-fullscreen-title').boundingBox();
    const exit = await page.locator('#step5-btn-fullscreen').boundingBox();
    assert(title.x + title.width <= exit.x + 1);
    await close();

    await openStep(6);
    assert.equal(await page.locator('#page-workspace #step6-btn-ai-prompt').count(), 0);
    for (const id of ['step6-btn-init', 'step6-btn-ai-annotate', 'step6-btn-save-and-tts']) {
      assert.equal(await page.locator('#' + id).evaluate(el => {
        const box = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
      }), true, id + ' must be reachable without another action covering it');
    }
    await openLegacyMenu();
    await click('#creation-config-legacy-narration_annotation');
    await page.locator('#btn-step6-ai-prompt-save:enabled').waitFor();
    await page.locator('#step6-tab-system').press('ArrowRight');
    assert.equal(await page.locator('#step6-tab-example').getAttribute('aria-selected'), 'true');
    await click('#step6-tab-system');
    await page.locator('#step6-ai-system-prompt').fill('');
    await click('#step6-tab-preview');
    await click('#btn-step6-ai-prompt-save');
    assert.equal(await page.locator('#step6-tab-system').getAttribute('aria-selected'), 'true');
    assert.equal(await page.locator('#step6-ai-system-prompt').getAttribute('aria-invalid'), 'true');
    assert.deepEqual(unexpected, []);
    console.log('Chromium early dialog retry, isolation, drafts and mobile controls passed.');
  } finally {
    if (browser) await browser.close();
    server.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
