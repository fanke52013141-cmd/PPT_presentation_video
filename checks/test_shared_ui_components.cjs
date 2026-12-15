// Real Chromium regression checks. API calls are mocked; no live projects or providers are touched.
// Run with playwright available on NODE_PATH (the Codex bundled runtime supplies it).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { chromium } = require('playwright');
const root = path.resolve(process.env.PPT_STUDIO_TEST_STATIC || path.join(__dirname, '..', 'static'));

async function main() {
  const server = http.createServer((req, res) => {
    const relative = decodeURIComponent(new URL(req.url, 'http://localhost').pathname).replace(/^\/+/, '') || 'index.html';
    const target = path.resolve(root, relative);
    if (!target.startsWith(root + path.sep) || !fs.existsSync(target) || !fs.statSync(target).isFile()) {
      res.writeHead(404).end(); return;
    }
    const types = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png' };
    res.setHeader('Content-Type', types[path.extname(target)] || 'application/octet-stream');
    res.end(fs.readFileSync(target));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  let browser;
  try {
    browser = await chromium.launch({headless: true, executablePath: process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath()});
    for (const [width, height] of [[1366,768], [1024,650], [390,844]]) {
      const page = await browser.newPage({viewport: {width, height}, reducedMotion: 'reduce'});
      const errors = [];
      page.setDefaultTimeout(8000);
      page.on('pageerror', error => errors.push(error.message));
      const project = {id:'fixture', name:'审查用竖版项目', ai_mode:'auto', current_step:3, canvas_profile:'portrait_9_16',
        step_status:{1:'completed', 2:'completed', 3:'in_progress'}};
      await page.route('**/*', route => {
        const url = new URL(route.request().url());
        if (url.hostname !== '127.0.0.1') return route.abort();
        if (!url.pathname.startsWith('/api/')) return route.continue();
        if (url.pathname === '/api/courses/tree') return route.fulfill({json:{courses:[], standalone_projects:[project]}});
        if (url.pathname === '/api/accounts/current') return route.fulfill({json:{account:{id:'default', name:'默认账号'}}});
        if (url.pathname === '/api/accounts') return route.fulfill({json:{accounts:[{id:'default', name:'默认账号'}]}});
        if (url.pathname === '/api/projects/fixture') return route.fulfill({json:project});
        if (url.pathname.endsWith("/steps/3/prompts")) return route.fulfill({json:{success:true, prompts:[]}});
        return route.fulfill({json:{success:true, configs:[], models:[], packages:[], images:[], templates:[], settings:{}, prompts:{}}});
      });
      await page.goto(`http://127.0.0.1:${server.address().port}/index.html`);
      if (width === 390) {
        // Read the first layout in the same turn as insertion. Waiting for
        // visibility alone can miss an off-screen start on a faster runner.
        const toast = page.locator('#toast-container .toast');
        const header = await page.locator('header.app-header').boundingBox();
        for (const motion of ['no-preference', 'reduce']) {
          await page.emulateMedia({reducedMotion: motion});
          const initial = await page.evaluate(mode => {
            showToast('账号切换失败：示例服务暂时不可用，请重试。' + (mode === 'reduce' ? '' : '连接超时。'));
            const card = document.querySelector('#toast-container .toast');
            const box = card.getBoundingClientRect();
            const rail = card.parentElement.getBoundingClientRect();
            return {top: box.top, bottom: box.bottom, left: box.left, right: box.right,
              railLeft: rail.left, railRight: rail.right, opacity: getComputedStyle(card).opacity};
          }, motion);
          assert.ok(initial.top > header.y + header.height && initial.bottom <= height,
            'the first error frame must fit below the header: ' + JSON.stringify(initial));
          assert.ok(initial.left >= initial.railLeft && initial.right <= initial.railRight,
            'the notice must not be clipped on either side');
          if (motion === 'reduce') assert.equal(initial.opacity, '1', 'reduced motion shows the error immediately');
          await toast.waitFor();
          const notice = await toast.boundingBox();
          assert.ok(notice.y > header.y + header.height, 'global failure notice must not cover narrow header controls');
          assert.ok(notice.y + notice.height <= height);
          if (motion === 'reduce' && process.env.PPT_UI_AUDIT_SHOTS) await page.screenshot({path:path.join(process.env.PPT_UI_AUDIT_SHOTS, 'toast-390.png')});
          await toast.evaluate(node => node.remove());
        }
      }
      await page.getByText(project.name, {exact:true}).first().click();
      await page.locator('#step-panel-3').waitFor();
      assert.equal(await page.locator('#page-workspace #step3-btn-prompt-settings').count(), 0);
      const configure = page.locator('#btn-open-creation-config-management');
      await configure.waitFor();
      if (width === 390) {
        const rail = page.locator('#page-workspace > .sidebar');
        if (process.env.PPT_UI_AUDIT_SHOTS) await page.screenshot({path:path.join(process.env.PPT_UI_AUDIT_SHOTS, 'narrow-rail-390.png')});
        assert.ok((await rail.boundingBox()).height < 65, 'do not let a desktop sidebar consume the narrow viewport');
        const current = rail.getByRole('button', {name:/图片生成/});
        assert.equal(await current.getAttribute('aria-current'), 'step');
        assert.equal(await rail.locator('.step-item[data-state="completed"] .step-complete:visible').count(), 2);
        await current.focus();
        await page.keyboard.press('Home');
        assert.equal(await rail.getByRole('button', {name:/导入文章/}).evaluate(node => node === document.activeElement), true);
      }
      // Project-specific editing for pre-package projects lives inside the
      // configuration drawer, not in the image-generation toolbar.
      await configure.click();
      await page.locator('#creation-config-tab-prompts').click();
      await page.locator('#creation-config-legacy-prompts > summary').click();
      const entry = page.locator('#creation-config-legacy-image_generation');
      await entry.click();
      const prompt = page.locator('#modal-step3-prompt-settings');
      const help = prompt.locator('[data-prompt-help]');
      await help.click();
      const helpModal = page.locator('#modal-prompt-io-help');
      await helpModal.waitFor();
      const folder = process.env.PPT_UI_AUDIT_SHOTS;
      if (folder) await page.screenshot({path:path.join(folder,`prompt-help-${width}.png`)});
      assert.match(await page.locator('#prompt-io-output-summary').textContent(), /跟随项目画布/);
      assert.match(await page.locator('#prompt-io-output-example').textContent(), /竖版为 1080×1920/);
      const helpBody = helpModal.locator('.prompt-io-help-grid');
      const before = await helpModal.locator('#btn-prompt-io-help-close').boundingBox();
      assert.equal(before.width, 36);
      await helpBody.hover();
      await page.mouse.wheel(0, 1800);
      if (width === 390) {
        await page.waitForFunction(() => document.querySelector('.prompt-io-help-grid').scrollTop > 0);
      }
      assert.deepEqual(await helpModal.locator('#btn-prompt-io-help-close').boundingBox(), before);
      await page.keyboard.press('Escape');
      await helpModal.waitFor({state:'hidden'});
      assert.equal(await help.evaluate(node => node === document.activeElement), true, 'restore nested help opener');
      await page.keyboard.press('Escape');
      await prompt.waitFor({state:'hidden'});
      assert.equal(await entry.evaluate(node => node === document.activeElement), true, 'restore configuration opener');

      // Component-level stress fixture inside the real overlay/style layers.
      // Endpoint-specific data coverage is separate from these edge cases.
      await entry.click();
      await prompt.locator('.config-editor-scroll').evaluate(host => {
        const select = document.createElement('select');
        select.id = 'qa-long-select';
        select.setAttribute('aria-label', '长列表测试');
        for (let i = 0; i < 24; i++) select.add(new Option('测试选项 ' + i, String(i)));
        // Inner cancel controls must not steal Escape from the dialog itself.
        const cancelGroup = document.createElement('button');
        cancelGroup.id = 'qa-cancel-field-edit';
        cancelGroup.textContent = '取消本项编辑';
        cancelGroup.addEventListener('click', () => { cancelGroup.dataset.clicked = 'true'; });
        host.prepend(select, cancelGroup);
        window.refreshPptSelectMenus();
      });
      const trigger = prompt.locator('[data-select-menu-for="qa-long-select"] > .ppt-select-menu-trigger');
      await trigger.click();
      const list = page.locator('.ppt-select-menu-popover:visible');
      assert.equal(await list.getByRole('option').count(), 24);
      const bounds = await list.boundingBox();
      assert.ok(bounds.x >= 7 && bounds.x + bounds.width <= width - 7);
      assert.ok(bounds.y >= 7 && bounds.y + bounds.height <= height - 7);
      await list.hover();
      await page.mouse.wheel(0, 1800);
      await page.waitForFunction(() => document.querySelector('.ppt-select-menu-popover:popover-open').scrollTop > 400);
      await list.getByRole('option', {name:'测试选项 23', exact:true}).click();
      assert.equal(await page.locator('#qa-long-select').inputValue(), '23');
      await trigger.click();
      await page.keyboard.press('Home');
      await page.keyboard.press('Enter');
      assert.equal(await page.locator('#qa-long-select').inputValue(), '0');
      await trigger.click();
      await page.locator('#qa-long-select').evaluate(node => node.replaceChildren());
      await page.waitForFunction(() => document.querySelector('.ppt-select-menu-popover:popover-open')?.textContent === '暂无选项');
      if (folder) await page.screenshot({path:path.join(folder,`empty-menu-${width}.png`)});
      await page.keyboard.press('Escape');
      await list.waitFor({state:'hidden'});
      assert.equal(await prompt.isVisible(), true, 'first Escape closes only the open dropdown');
      assert.equal(await trigger.evaluate(node => node === document.activeElement), true);
      await page.keyboard.press('Escape');
      await prompt.waitFor({state:'hidden'});
      assert.equal(await prompt.locator('#qa-cancel-field-edit').getAttribute('data-clicked'), null);
      await page.keyboard.press('Escape');
      await page.locator('#modal-creation-config-management').waitFor({state:'hidden'});
      assert.equal(await configure.evaluate(node => node === document.activeElement), true, 'restore workspace opener');
      // Navigate via the actual step controls, not show/hide injection. This is
      // the empty project transition smoke; populated fixtures are in other suites.
      const steps = [1, 2, 3, 5, 6, 10, 9, 8];
      for (const step of steps) {
        const button = page.locator(`.step-item[data-step="${step}"]`);
        await button.click();
        const panel = page.locator(`#step-panel-${step}`);
        await panel.waitFor();
        await page.waitForFunction(id => document.querySelector(`.step-item[data-step="${id}"]`)?.getAttribute('aria-current') === 'step', step);
        assert.deepEqual(await page.locator('.step-panel:visible').evaluateAll(panels => panels.map(node => node.id)), [`step-panel-${step}`]);
        // A clipped button can still be "visible" or accept a click on its edge.
        // Check the actual header bounds and center point after every step switch.
        for (const id of ['btn-open-creation-config-management', 'btn-back-home']) {
          assert(await page.locator('#'+id).evaluate(node => {
            const r = node.getBoundingClientRect(), h = node.closest('header').getBoundingClientRect();
            return r.top >= h.top-1 && r.bottom <= h.bottom+1 && r.left >= 0 && r.right <= innerWidth+1 &&
              node.contains(document.elementFromPoint(r.left+r.width/2, r.top+r.height/2));
          }), id+' clipped or covered at '+width+'px step '+step);
        }
      }
      if (width === 390) {
        await page.setViewportSize({width: 320, height});
        await page.locator('.step-item[data-step="1"]').click();
        await page.evaluate(() => navigateToStep(8));
        const list = page.locator('.stepper');
        const bounds = await list.boundingBox();
        const last = await list.locator('.step-item[data-step="8"]').boundingBox();
        assert.ok(last.x + last.width <= bounds.x + bounds.width + 1, 'current step is revealed after automatic navigation');
      }
      assert.deepEqual(errors, []);
      console.log(`Shared UI Chromium: ${width}×${height}, all 8 step switches, help/focus, dropdown and empty state`);
      await page.close();
    }
  } finally {
    await browser?.close();
    await new Promise(resolve => server.close(resolve));
  }
}
main().catch(error => { console.error(error); process.exitCode=1; });
