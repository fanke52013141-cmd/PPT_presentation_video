// Real Chromium CSS ownership regression using only local fixtures.
// Usage: PPT_STUDIO_TEST_BROWSER=/path/to/chromium node checks/test_home_title_style_boundary.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');

const root = path.resolve(__dirname, '..', 'static');
const types = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' };
const title = '长项目标题：' + '不是所有标题都能在一行显示'.repeat(12);

async function main() {
  const server = http.createServer((req, res) => {
    const relative = decodeURIComponent(new URL(req.url, 'http://localhost').pathname).replace(/^\/+/, '') || 'index.html';
    const file = path.resolve(root, relative);
    if (!file.startsWith(root + path.sep) || !fs.existsSync(file) || !fs.statSync(file).isFile()) {
      res.writeHead(404).end(); return;
    }
    res.setHeader('Content-Type', types[path.extname(file)] || 'application/octet-stream');
    res.end(fs.readFileSync(file));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await chromium.launch({ headless: true, executablePath: process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath() });
    const page = await browser.newPage({ reducedMotion: 'reduce' });
    page.setDefaultTimeout(7000);
    await page.route('**/*', route => {
      const { hostname, pathname } = new URL(route.request().url());
      if (hostname !== '127.0.0.1') return route.abort();
      if (pathname === '/api/courses/tree') {
        const project = (id, name) => ({ id, name, ai_mode: 'manual', step_status: { 1: 'completed' }, current_step: 2 });
        return route.fulfill({ json: { courses: [], standalone_projects: [project('long', title), project('short', '短标题')] } });
      }
      if (pathname === '/api/accounts/current') return route.fulfill({ json: { account: { id: 'default' } } });
      if (pathname === '/api/accounts') return route.fulfill({ json: { accounts: [{ id: 'default' }] } });
      if (pathname.startsWith('/api/')) return route.fulfill({ json: { success: true, settings: {}, packages: [], configs: [] } });
      return route.continue();
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/index.html`);
    const longCard = page.locator('.stitch-video-card').filter({ hasText: title });
    const shortCard = page.locator('.stitch-video-card').filter({ hasText: '短标题' });
    await longCard.waitFor();
    const observed = [];
    const readTitle = card => card.evaluate(node => {
      const name = node.querySelector('.stitch-video-name');
      const style = getComputedStyle(name);
      const relativeY = selector => {
        const el = node.querySelector(selector);
        return Number((el.getBoundingClientRect().top - node.getBoundingClientRect().top).toFixed(3));
      };
      return {
        title: name.title, text: name.textContent,
        display: style.display, clamp: style.webkitLineClamp, whiteSpace: style.whiteSpace,
        overflow: style.overflow, wrap: style.overflowWrap, ellipsis: style.textOverflow,
        height: style.height, lineHeight: style.lineHeight, minBlock: style.minBlockSize,
        maxBlock: style.maxBlockSize, size: style.fontSize, weight: style.fontWeight, color: style.color,
        coverHeight: Number(node.querySelector('.stitch-video-preview').getBoundingClientRect().height.toFixed(3)),
        progressY: relativeY('.stitch-video-progress-row'), titleY: relativeY('.stitch-video-name'),
        offsetHeight: name.offsetHeight, scrollHeight: name.scrollHeight,
      };
    });
    for (const [width, height] of [[1366, 768], [1024, 650], [390, 840]]) {
      await page.setViewportSize({ width, height });
      await page.mouse.move(0, 0);
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      const normal = await readTitle(longCard);
      const short = await readTitle(shortCard);
      assert.equal(normal.title, title);
      assert.equal(normal.text, title);
      assert.equal(normal.clamp, '2');
      assert.equal(normal.whiteSpace, 'normal');
      assert.equal(normal.ellipsis, 'ellipsis');
      assert.equal(normal.wrap, 'anywhere');
      assert.ok(normal.scrollHeight > normal.offsetHeight);
      assert.equal(normal.offsetHeight, short.offsetHeight, 'long title must not expand its reserved box');
      assert.ok(Math.abs((normal.progressY - normal.coverHeight) - (short.progressY - short.coverHeight)) < 0.1, 'progress offset from the cover must not move');
      await longCard.hover();
      const hover = await readTitle(longCard);
      assert.ok(hover.color);
      assert.ok(Math.abs((hover.progressY - hover.coverHeight) - (normal.progressY - normal.coverHeight)) < 0.1);
      observed.push({ width, value: normal, short, hoverColor: hover.color });
    }
    await page.setViewportSize({ width: 1366, height: 768 });
    await longCard.hover();
    await longCard.locator('.stitch-video-more').click();
    await longCard.getByRole('button', { name: '编辑' }).click();
    const modal = page.locator('#modal-edit-project');
    await modal.waitFor();
    assert.equal(await modal.locator('#edit-project-name').inputValue(), title);
    const confirm = modal.locator('#btn-edit-submit');
    await confirm.evaluate(async button => {
      button.disabled = true;
      // Sample the disabled state, not an arbitrary intermediate transition frame.
      getComputedStyle(button).backgroundColor;
      await Promise.allSettled(button.getAnimations().map(animation => animation.finished));
    });
    observed.push({ dialog: {
      title: await modal.locator('#edit-project-title').textContent(),
      name: await modal.locator('#edit-project-name').inputValue(),
      disabledStyle: await confirm.evaluate(button => {
        const s = getComputedStyle(button);
        return { disabled: button.disabled, opacity: s.opacity, color: s.color, background: s.backgroundColor };
      }),
    } });
    if (process.env.PPT_CAPTURE_HOME_TITLE_STYLE === '1') {
      console.log(JSON.stringify(observed, null, 2));
    } else {
      console.log('Homepage title style checked at 1366, 1024 and 390 px, including the edit dialog.');
    }
  } finally {
    if (browser) await browser.close();
    server.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
