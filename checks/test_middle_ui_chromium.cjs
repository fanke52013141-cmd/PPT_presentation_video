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
      id: 'fixture', name: 'Mid-workflow fixture', ai_mode: 'manual',
      current_step: 5, audio_confirmed: true, presentation_mode: 'reveal',
      step_status: {'1': 'completed', '2': 'completed', '3': 'completed', '4': 'completed',
        '5': 'completed', '6': 'completed', '7': 'pending_reconfirmation'},
    };
    const spoken = {id: 'b1', group_id: 'g1', spoken_text: '测试旁白', tts_text: '测试旁白'};
    const slide = {slide_id: 'slide_001', groups: [{
      id: 'g1', narration_beat_id: 'b1', spoken_text: spoken.spoken_text, visible_text: '测试句段',
      box: {x: 5, y: 5, w: 20, h: 20},
    }]};
    await page.route('**/*', route => {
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
      if (url.pathname.endsWith('/steps/7/confirm')) {
        writes.push({path: url.pathname, body: req.postDataJSON()});
        return route.fulfill({json: {success: true}});
      }
      if (req.method() !== 'GET') writes.push({path: url.pathname, body: req.postDataJSON()});
      return route.fulfill({json: {success: false, settings: {}, projects: [], courses: [], items: [], packages: []}});
    });

    await page.goto(base + '/index.html', {waitUntil: 'domcontentloaded'});
    await page.locator('text="Mid-workflow fixture"').first().click();
    const maskConfirm = page.locator('#step5-btn-confirm-next');
    await maskConfirm.waitFor({state: 'visible'});
    assert.equal(writes.length, 0, 'opening the Mask workspace does not ask the model to run');
    await maskConfirm.click();
    const dialog = page.locator('#btn-confirm-no');
    await dialog.waitFor({state: 'visible'});
    await dialog.click();
    assert.equal(writes.length, 0, 'cancel must not write a manifest or clear audio');
    const ready = page.waitForRequest(req => req.method() === 'PUT' && req.url().endsWith('/steps/5/result'));
    await maskConfirm.click();
    await page.locator('#btn-confirm-yes').click();
    await ready;
    const next = page.locator('#step6-btn-audio-confirm-next');
    await next.waitFor({state: 'visible'});
    await page.waitForFunction(() => !document.querySelector('#step6-btn-audio-confirm-next')?.disabled);
    const posted = page.waitForResponse(res => res.request().method() === 'POST' && res.url().endsWith('/steps/7/confirm'));
    await next.click();
    await posted;
    assert.equal(writes.filter(row => row.path.endsWith('/steps/5/result')).length, 1);
    assert.equal(writes[0].body.expected_manifest_sha256, 'mask-read');
    assert.equal(writes.filter(row => row.path.endsWith('/steps/7/confirm')).length, 1);
    assert.deepEqual(unexpected, []);
    console.log('Chromium Mask cancel/approve and fresh-audio reconfirmation passed.');
  } finally {
    if (browser) await browser.close();
    server.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
