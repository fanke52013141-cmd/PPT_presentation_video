// Run the shipped app against intercepted, synthetic API responses only.
// PPT_STUDIO_TEST_BROWSER=/path/to/chromium node checks/test_flow_feedback_chromium.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const root = path.resolve(__dirname, '../static');

async function main() {
  const browser = await chromium.launch({
    executablePath: process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath(), headless: true,
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1024, height: 650 }, reducedMotion: 'reduce' });
    const errors = [], writes = [];
    page.setDefaultTimeout(7000);
    page.on('pageerror', error => errors.push(error.message));
    const project = { id: 'fixture', name: '合成样例课', ai_mode: 'auto',
      current_step: 1, step_status: {1: 'completed', 2: 'completed', 3: 'completed', 5: 'completed'} };
    const slides = ['甲', '乙'].map((id, i) => ({
      slide_id: 'slide_00' + (i + 1), main_title: id, visual_groups: [],
      narration_beats: [1, 2].map(n => ({ id: 'beat_' + n, spoken_text: id + '第' + n + '句话。' })),
    }));
    let articleAttempts = 0, activeTts = 'old-operation', delayedStop;
    await page.route('**/*', route => {
      const req = route.request();
      const { hostname, pathname } = new URL(req.url());
      if (hostname !== '127.0.0.1') return route.abort();
      if (!pathname.startsWith('/api/')) {
        const file = path.resolve(root, decodeURIComponent(pathname.slice(1)));
        return file.startsWith(root + path.sep) && fs.statSync(file, {throwIfNoEntry: false})?.isFile()
          ? route.fulfill({path: file}) : route.fulfill({status: 404});
      }
      if (req.method() !== 'GET') writes.push(pathname);
      const json = data => route.fulfill({json: data});
      if (pathname === '/api/projects/fixture') return json(project);
      if (pathname === '/api/courses/tree') return json({courses: [], standalone_projects: [project]});
      if (pathname === '/api/accounts') return json({accounts: [{id: 'default'}]});
      if (pathname === '/api/accounts/current') return json({account: {id: 'default'}});
      if (pathname.endsWith('/one-click-generate/status')) return json({success: true, status: {project_id: project.id, status: 'idle'}});
      if (pathname.endsWith('/steps/1/result')) return json({success: true, brief: {content: '保留原稿'}});
      if (pathname.endsWith('/steps/1/generate-article')) {
        if (++articleAttempts === 1) return route.fulfill({status: 400, json: {detail: '文本模型未配置 API 密钥。请在「模型设置」中补齐。'}});
        return json({success: true, content: '重新生成的正文'});
      }
      if (pathname.endsWith('/steps/2/result')) return json({success: true, contract: {slides}});
      if (pathname.endsWith('/steps/2/script/result')) return json({success: false});
      if (pathname.endsWith('/steps/6/result')) return json({success: false, narration_sha256: null});
      if (pathname.endsWith('/steps/6/init')) {
        assert.deepEqual(req.postDataJSON(), {only_if_empty: true});
        return json({success: true, narration_sha256: 'seed', beats: {
          slides: slides.map(s => ({slide_id: s.slide_id, beats: s.narration_beats})),
        }});
      }
      if (pathname.endsWith('/generation-control/tts')) {
        return json({active: true, operation_id: activeTts, stop_requested: false});
      }
      if (pathname.endsWith('/generation-control/tts/stop')) {
        assert.equal(req.postDataJSON().operation_id, 'old-operation');
        delayedStop = route;
        activeTts = 'new-operation';
        return;
      }
      if (pathname.endsWith('/steps/7/audio-status')) return json({success: true, complete: false, slides: []});
      return json({success: true, packages: [], connections: [], settings: {}, images: [], items: []});
    });
    const enter = async (step, mode) => {
      project.ai_mode = mode;
      project.current_step = step;
      await page.goto('http://127.0.0.1:8796/index.html');
      await page.getByText(project.name, {exact: true}).first().click();
      await page.locator('#step-panel-' + step).waitFor();
    };
    await enter(1, 'auto');
    const editor = page.locator('#step1-markdown-editor');
    await editor.getByText('保留原稿').first().waitFor();
    await page.locator('#step1-mode-topic').click();
    await page.locator('#step1-topic-input').fill('课堂复盘');
    const generate = page.locator('#step1-btn-generate-article');
    await generate.click();
    const failure = page.locator('#step1-editor-shell [data-task-state="error"]');
    await failure.waitFor();
    assert.match(await failure.innerText(), /文章生成失败：文本模型未配置/);
    assert.equal(await page.locator('#toast-container .toast').count(), 0);
    assert.match(await editor.innerText(), /保留原稿/);
    await failure.getByRole('button', {name: '去模型设置'}).click();
    await page.locator('#modal-model-management').waitFor();
    await page.locator('#btn-model-management-close-icon').click();
    await failure.getByRole('button', {name: '去创作配置'}).click();
    await page.locator('#modal-creation-config-management').waitFor();
    await page.locator('#btn-creation-config-management-close').click();
    await generate.click();
    await editor.getByText('重新生成的正文').first().waitFor();
    assert.equal(await page.locator('#step1-editor-shell .text-model-recovery').count(), 0);

    await enter(2, 'manual');
    await page.locator('#step2-btn-batch-import').click();
    for (const [id, filename] of [['guide', '手动分镜填写说明.txt'], ['download', '手动分镜模板.json']]) {
      const file = page.waitForEvent('download');
      await page.locator('#step2-batch-import-' + id).click();
      const result = await file;
      assert.equal(result.suggestedFilename(), filename);
      const chooser = page.waitForEvent('filechooser');
      await page.locator('#step2-batch-import-choose').click();
      await (await chooser).setFiles({name: filename, buffer: fs.readFileSync(await result.path()),
        mimeType: id === 'guide' ? 'text/plain' : 'application/json'});
      const preview = page.locator('#step2-batch-import-preview');
      await preview.filter({hasText: id === 'guide' ? 'AI 填写说明，不是 JSON 数组' : '已解析 2 页分镜'}).waitFor();
      assert.equal(await page.locator('#btn-step2-batch-import-append').isDisabled(), id === 'guide');
    }
    await page.keyboard.press('Escape');
    await enter(6, 'auto');
    await page.locator('#step6-beats-list .step6-slide-row').nth(1).waitFor();
    assert.deepEqual(await page.locator('#step6-beats-list textarea').evaluateAll(nodes => nodes.map(n => n.value)),
      slides.flatMap(s => s.narration_beats.map(beat => beat.spoken_text)));
    assert.equal(await page.locator('#step6-beats-list .step6-empty-state').count(), 0);
    assert.equal(writes.filter(url => url.endsWith('/steps/6/init')).length, 1);
    assert.equal(writes.filter(url => url.includes('/steps/7/')).length, 0);
    // A late stop response from a previous operation must not cover a new task.
    const stop = page.locator('#step-panel-6 .generation-control button');
    await stop.click();
    await page.locator('#step-panel-6 .generation-control button:enabled').waitFor();
    await delayedStop.fulfill({status: 409, json: {detail: '旧任务已经结束'}});
    await page.waitForFunction(() => !document.querySelector('#step-panel-6 .generation-control button').disabled);
    assert.match(await page.locator('#step-panel-6 .generation-control').innerText(), /音频生成正在执行/);
    assert.equal(await page.getByText(/旧任务已经结束/).count(), 0);
    assert.deepEqual(errors, []);
    console.log('Article model recovery, downloaded storyboard round-trip, initial 2-page / 4-beat narration passed.');
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
