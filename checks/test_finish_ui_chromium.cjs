// Visible steps 6–8. Load the actual shell, intercepting every network request.
// PPT_STUDIO_TEST_BROWSER=/path/to/chromium node checks/test_finish_ui_chromium.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const root = path.resolve(__dirname, '..', 'static');
const name = '回归检查｜课堂安排';
const project = {
  id: 'fixture', name, ai_mode: 'manual', current_step: 10, audio_confirmed: true,
  step_status: Object.fromEntries(Array.from({length: 10}, (_, i) => [String(i + 1), 'completed'])),
};
const pages = Array.from({length: 24}, (_, i) => ({slide_id: 's' + (i + 1), revision: 1}));
const marks = ['报名时间', '最后期限'].map((quote, i) => ({
  annotation_id: 'a' + i,
  status: {content: i ? 'draft' : 'confirmed', spatial: i ? 'needs_review' : 'valid', temporal: 'manual'},
  target: {kind: 'text', quote, polygons: [[[140, 200 + i * 180], [450, 200 + i * 180],
    [450, 280 + i * 180], [140, 280 + i * 180]]]},
  timing: {trigger_mode: 'manual', manual_start_sec: 1 + i, manual_end_sec: 1.8 + i,
    hold_mode: 'slide_end', time_reference: 'audio'},
  anchor: {quote, beat_id: 'b' + i, range: [0, 4]},
  style: {type: 'ellipse', color: '#d9480f', width: 5, padding: 0},
}));
const beats = marks.map(({anchor}) => ({beat_id: anchor.beat_id, spoken_text: anchor.quote}));
const picture = '<svg xmlns="http://www.w3.org/2000/svg" width="1920" height="1080">' +
  '<rect width="100%" height="100%" fill="#fff"/><text x="140" y="258" font-size="70">报名时间</text>' +
  '<text x="140" y="438" font-size="70">最后期限</text></svg>';
const wave = Buffer.alloc(6 * 16000 + 44);
wave.write('RIFF'); wave.writeUInt32LE(wave.length - 8, 4); wave.write('WAVEfmt ', 8);
wave.writeUInt32LE(16, 16); wave.writeUInt16LE(1, 20); wave.writeUInt16LE(1, 22);
wave.writeUInt32LE(8000, 24); wave.writeUInt32LE(16000, 28);
wave.writeUInt16LE(2, 32); wave.writeUInt16LE(16, 34);
wave.write('data', 36); wave.writeUInt32LE(wave.length - 44, 40);
const writes = [];
let current = {};

async function handle(route) {
  const req = route.request(), {hostname, pathname} = new URL(req.url());
  if (hostname !== 'studio.test') return route.abort();
  if (!pathname.startsWith('/api/')) {
    const file = path.resolve(root, pathname.slice(1));
    return file.startsWith(root + path.sep) && fs.existsSync(file) ? route.fulfill({path: file}) : route.abort();
  }
  const json = response => route.fulfill({json: response});
  const fail = (status, detail) => route.fulfill({status, json: {detail}});
  const endpoint = pathname.replace('/api/projects/fixture', '');
  const cfg = current;
  if (req.method() !== 'GET') writes.push([req.method(), endpoint]);
  if (pathname === '/api/projects/fixture') {
    if (cfg.projectError) return fail(503, '项目服务暂不可用');
    return json(project);
  }
  if (pathname === '/api/accounts/current') return json({account: {id: 'default', name: '本地'}});
  if (pathname === '/api/accounts') return json({accounts: [{id: 'default', name: '本地'}]});
  if (pathname === '/api/courses/tree') return json({courses: [], standalone_projects: [project]});
  if (pathname === '/api/runtime/diagnostics') return json({
    annotation_runtime: {version: 'annotation_batch_bcd_v1', ready: !cfg.runtimeOff},
  });
  const slides = cfg.empty ? [] : pages;
  if (endpoint === '/steps/2/result') return json({success: true, contract: {slides}});
  if (endpoint === '/steps/3/images') return json({success: true, images: []});
  if (endpoint === '/steps/6/result' && cfg.narration) return json({
    success: true, narration_sha256: 'fixture',
    beats: {slides: pages.map(row => ({ slide_id: row.slide_id, beats: [{ id: 'b0', spoken_text: '课堂讲稿' }] }))},
  });
  if (endpoint.endsWith('/image')) {
    const width = cfg.portrait ? 1080 : 1920, height = cfg.portrait ? 1920 : 1080;
    const canvas = '<svg xmlns="http://www.w3.org/2000/svg" width="' + width + '" height="' + height +
      '"><rect width="100%" height="100%" fill="#fff"/><text x="' + width*.79 + '" y="' +
      height*.89 + '" font-size="48">最后期限</text></svg>';
    return route.fulfill({contentType:'image/svg+xml', body:cfg.canvasAudit ? canvas : picture});
  }
  if (endpoint.endsWith('/audio')) {
    const range = req.headers().range, start = Number(range?.match(/bytes=(\d+)-/)?.[1] || 0);
    const headers = {'accept-ranges': 'bytes'};
    if (range) headers['content-range'] = `bytes ${start}-${wave.length - 1}/${wave.length}`;
    return route.fulfill({status: range ? 206 : 200, body: wave.subarray(start), contentType: 'audio/wav', headers});
  }
  if (cfg.bulk && endpoint === '/annotations') return json({
    settings: {revision:1, enabled:true}, readiness:{blocking:[]},
    slides: slides.map((row,i) => ({...row, counts:{draft:i < 3 && !cfg.applied ? 1 : 0, needs_review:i===2 ? 1 : 0}})),
  });
  if (cfg.bulk && endpoint.endsWith('/confirm')) {
    cfg.applied = true;
    cfg.confirmBody = req.postDataJSON();
    return json({revision:2,confirmed:1,timeline_built:true});
  }
  if (endpoint === '/annotations' && cfg.annotationError) return fail(503, '服务繁忙');
  if (endpoint === '/annotations' && cfg.annotationBlocked) return json({
    settings: {revision: 1, enabled: true}, slides, readiness: {can_render: false, blocking: [
      {slide_id: 's12', annotation_id: 'a1', reason: 'unconfirmed'}, {slide_id: 's12', reason: 'unconfirmed'},
    ]},
  });
  if (endpoint === '/annotations') return json({
    settings: {revision: 1, enabled: true}, slides,
    readiness: cfg.noOmission ? { can_render: true, blocking: [] }
      : {can_render: true, skipped_ai_drafts: 1, skipped_by_slide: {s1: 1}},
  });
  if (endpoint.endsWith('/text-layout')) return json({layout_revision: 1, candidates: []});
  if (/^\/annotations\/slides\/s\d+$/.test(endpoint)) {
    if (req.method() === 'PATCH' && cfg.saveError) {
      return fail(cfg.saveError, {issues: [{path: 'style', message: '请检查批注样式'}], current_revision: 2});
    }
    const width = cfg.portrait ? 1080 : 1920, height = cfg.portrait ? 1920 : 1080;
    const canvasMarks = marks.map((item, i) => {
      if (i !== 1 || !cfg.canvasAudit) return item;
      const x = width*.79, y = height*.85, right = width*.98, bottom = height*.91;
      return {...item, target:{...item.target, polygons:[[[x,y],[right,y],[right,bottom],[x,bottom]]]}};
    });
    return json({
      revision: 1, image: {hash: cfg.noImage ? null : 'hash'}, narration: {beats}, items: cfg.bulk ? [
        {...marks[1], protection:{source:endpoint.endsWith('s2')?'manual':'ai'},
          status:{content:cfg.applied?'confirmed':'draft', spatial:'valid',temporal:'manual'}}
      ] : canvasMarks,
      mask_groups: [{id: 'm1', label: '标题'}], audio_start_sec: 0, audio_content_duration_sec: 6,
      slide_duration_sec: 6, narration_cues: beats.map((b, i) => ({
        start_sec: i * 2, end_sec: i * 2 + 1.8, text: b.spoken_text, beat_id: b.beat_id, words: [],
      })),
    });
  }
  if (endpoint === '/annotations/jobs') {
    cfg.include = req.postDataJSON().include_ai_drafts;
    return json({job_id: 'preview'});
  }
  if (endpoint === '/annotations/jobs/preview') {
    const events = cfg.include ? [{annotation_id: 'a1', start_sec: 2, end_sec: 3, strokes: []}] : [];
    return json({status: 'succeeded', result: {
      revision: 1, skipped_ai_drafts: cfg.include ? 0 : 1,
      scene: {canvas: {width: 1920, height: 1080, background: '#fff'}, layers: []},
      timeline: {canvas: [1920, 1080], fps: 30, slide_duration_sec: 6, events},
      audio_timeline: {audio_start_sec: 0, audio_content_duration_sec: 6, segments: []},
      animation_timeline: {}, audio_url: '/api/projects/fixture/slides/s1/audio',
    }});
  }
  if (endpoint === '/digital-human/config') {
    if (cfg.dhError) return fail(503, '暂不可用');
    if (req.method() === 'PUT') Object.assign(cfg.presenter, req.postDataJSON());
    return json({success: true, config: cfg.presenter, slides: cfg.full ? {full: cfg.full} : {},
      audio_ready_count: slides.length, total_slides: slides.length});
  }
  if (endpoint === '/digital-human/health') return json({latentsync_ready: true});
  if (endpoint === '/steps/7/audio-status') return json(cfg.audioMissing
    ? {complete: false, audio_confirmed: false,
      slides: pages.map(row => ({ slide_id: row.slide_id, complete: row.slide_id !== 's12' }))}
    : {complete: true, audio_confirmed: true});
  if (endpoint === '/subtitles/readiness') return json({ready: true, message: '可下载'});
  if (endpoint === '/exports/pptx/readiness') return cfg.pptError ? fail(503, '暂不可用') :
    json({ready: !cfg.blocked, issues: cfg.blocked ? [{message: '第 2 页图片未确认'}] : []});
  if (endpoint === '/exports') return json({artifacts: ['stale', 'missing'].map((state, i) => ({
    id: 'file' + i, filename: '记录' + i + '.pptx', artifact_state: state, exists: i === 0,
    slide_count: 24, size_bytes: 4096, download_url: '/api/projects/fixture/download/' + i,
  }))});
  if (endpoint === '/jobs') return json({jobs: cfg.queued ? [{id: 'j1', status: 'queued'}] : []});
  if (endpoint === '/jobs/j1') return json({job: {status: 'queued', stage: 'export'}});
  if (endpoint === '/steps/8/render' && cfg.retry) {
    cfg.attempt = (cfg.attempt || 0) + 1;
    return json({success: true, task_id: 'job-' + cfg.attempt, status: 'rendering'});
  }
  if (endpoint === '/steps/8/render-status' && cfg.retry && cfg.attempt) {
    return json({success: true, status: cfg.attempt === 1 ? 'cancelled' : 'queued', videos: []});
  }
  if (endpoint === '/steps/8/render-status' && cfg.statusError) return fail(503, '暂不可用');
  if (endpoint === '/steps/8/render-status') return json({success: true, task_id: 'render',
    status: cfg.queued ? 'queued' : 'idle', videos: []});
  if (endpoint === '/videos') return json({success: true, videos: [{
    filename: '课堂.mp4', artifact_state: 'stale', kind: 'full', url: '/api/projects/fixture/clip.mp4',
  }]});
  if (endpoint === '/clip.mp4') return route.fulfill({contentType: 'audio/wav', body: wave});
  return json({success: true, projects: [project], settings: {}, accounts: [], packages: []});
}

async function run() {
  const browser = await chromium.launch({headless: true,
    executablePath: process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath(),
    args: ['--disable-background-networking']});
  try {
    const page = await browser.newPage({viewport: {width: 1366, height: 768}, locale: 'zh-CN', reducedMotion: 'reduce'});
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', handle);
    page.setDefaultTimeout(6000);
    const at = selector => page.locator(selector).first();
    const enter = async (step, scenario = {}) => {
      current = {presenter: {enabled: step === 9, mode: 'latentsync', avatar_id: 'demo'}, ...scenario};
      project.current_step = step;
      if (current.portrait) project.canvas = {width:1080,height:1920,orientation:'portrait'};
      else delete project.canvas;
      await page.goto('http://studio.test/index.html');
      await page.getByText(name, {exact: true}).first().click();
      await at('#page-workspace:not([inert]) #step-panel-' + step).waitFor();
    };
    const menu = async (selector, chooseEnd = false) => {
      const trigger = at('.ppt-select-menu:has(> ' + selector + ') .ppt-select-menu-trigger');
      await trigger.evaluate(el => el.scrollIntoView({block: 'center', inline: 'nearest'}));
      await trigger.press('ArrowDown');
      const options = at('[role=listbox]:visible');
      await options.waitFor();
      const box = await options.boundingBox();
      const vp = page.viewportSize();
      assert(box.x >= -1 && box.y >= -1 && box.x + box.width <= vp.width + 1 &&
        box.y + box.height <= vp.height + 1, selector + ' off screen');
      await page.keyboard.press('End');
      await page.keyboard.press(chooseEnd ? 'Enter' : 'Escape');
      await options.waitFor({state: 'hidden'});
      if (!chooseEnd) assert(await trigger.evaluate(el => el === document.activeElement), selector + ' lost focus');
    };

    async function auditAnnotationCanvas(width, height, portrait = false) {
      await page.setViewportSize({width,height});
      await enter(10, {canvasAudit:true, portrait});
      await at('#annotation-btn-ai-plan:enabled').waitFor();
      const canvas = at('#annotation-canvas-frame');
      const viewport = at('#annotation-canvas-viewport');
      const state = () => page.evaluate(() => {
        const v = document.getElementById('annotation-canvas-viewport');
        const frame = document.getElementById('annotation-canvas-frame');
        const f = frame.getBoundingClientRect(), style = getComputedStyle(frame);
        const box = v.getBoundingClientRect(), x = box.x + v.clientLeft, y = box.y + v.clientTop;
        return {left:x, right:x+v.clientWidth, top:y, bottom:y+v.clientHeight,
          frame:[f.x,f.y,f.width,f.height], transform:[frame.style.transform,style.transform,style.position,style.left,frame.offsetLeft,frame.offsetTop], inspectorTop:document.getElementById('annotation-inspector').getBoundingClientRect().y,
          narrow:document.getElementById('annotation-inspector').parentElement.classList.contains('annotation-main-column')};
      });
      await page.waitForFunction(isNarrow => document.getElementById('annotation-inspector').parentElement
        .classList.contains('annotation-main-column') === isNarrow, width === 390);
      assert(await at('#annotation-review-pending').isVisible());
      await at('#annotation-review-pending').click();
      await at('#annotation-review-accept:enabled').waitFor();
      assert((await canvas.boundingBox()).y > 0, 'reviewing must leave the slide in view');
      const fit = await state();
      assert(fit.inspectorTop < height, 'the inspector is present in the first screen');
      assert(fit.frame[2] <= fit.right-fit.left+2 && fit.frame[3] <= fit.bottom-fit.top+2);
      assert.strictEqual(await page.locator('#annotation-thumb-strip [tabindex="0"]').count(), 1);
      const evidence = process.env.PPT_STUDIO_UI_EVIDENCE_DIR;
      if (evidence) await page.screenshot({path:path.join(evidence, 'annotation-'+width+(portrait?'p':'')+'-fit.png')});
      for (const surface of [viewport, canvas]) {
        assert.equal(await surface.evaluate(el => getComputedStyle(el).transitionProperty), 'none',
          'the drawing surface must have final geometry on the first rendered frame');
      }
      await at('#annotation-expand').click();
      await page.waitForFunction(previous => {
        const frame = document.getElementById('annotation-canvas-frame').getBoundingClientRect();
        const viewport = document.getElementById('annotation-canvas-viewport').getBoundingClientRect();
        const hasZoom = Math.abs(frame.width - previous[2]*2) <= 2 && Math.abs(frame.height - previous[3]*2) <= 2;
        return hasZoom && frame.x+frame.width*.87 >= viewport.left && frame.x+frame.width*.87 <= viewport.right
          && frame.y+frame.height*.88 >= viewport.top && frame.y+frame.height*.88 <= viewport.bottom;
      }, fit.frame);
      const zoomed = await state();
      assert(Math.abs(zoomed.frame[2] - fit.frame[2]*2) <= 2 && Math.abs(zoomed.frame[3] - fit.frame[3]*2) <= 2,
        'both canvas dimensions must double relative to fit: ' + JSON.stringify({fit,zoomed}));
      const [x,y,w,h] = zoomed.frame;
      if (evidence) await page.screenshot({path:path.join(evidence, 'annotation-'+width+(portrait?'p':'')+'-zoom.png')});
      assert(x+w*.87 >= zoomed.left && x+w*.87 <= zoomed.right && y+h*.88 >= zoomed.top &&
        y+h*.88 <= zoomed.bottom, 'selected bottom-right mark should be in view when zoomed: ' + JSON.stringify(zoomed));
      await at('#annotation-canvas-more').click();
      assert.equal(await at('#annotation-canvas-zoom-level').innerText(),'300%');
      await at('#annotation-pan').click();
      assert.equal(await at('#annotation-btn-select').getAttribute('aria-pressed'),'false');
      async function panTo(xSign, ySign) {
        for (let count=0; count<15; count++) {
          await at('#annotation-pan').press('Shift+Arrow'+xSign);
          await at('#annotation-pan').press('Shift+Arrow'+ySign);
        }
        return state();
      }
      const upperLeft = await panTo('Left','Up');
      const leftEdge = (lo, hi, size) => lo + Math.max(0, hi-lo-size)/2;
      const rightEdge = (lo, hi, size) => hi - Math.max(0, hi-lo-size)/2;
      assert(Math.abs(upperLeft.frame[0] - leftEdge(upperLeft.left,upperLeft.right,upperLeft.frame[2])) <= 2 &&
        Math.abs(upperLeft.frame[1] - leftEdge(upperLeft.top,upperLeft.bottom,upperLeft.frame[3])) <= 2,
        'the upper-left content must be reachable without blank overpan');
      const lowerRight = await panTo('Right','Down');
      const [fx,fy,fw,fh] = lowerRight.frame;
      assert(Math.abs(fx+fw - rightEdge(lowerRight.left,lowerRight.right,fw)) <= 2 &&
        Math.abs(fy+fh - rightEdge(lowerRight.top,lowerRight.bottom,fh)) <= 2,
        'the lower-right content must be reachable without blank overpan');
      await at('#annotation-btn-select').click();
      assert.equal(await at('#annotation-pan').getAttribute('aria-pressed'),'false');
      assert.equal(await canvas.evaluate(node => getComputedStyle(node).pointerEvents),'auto');
      await at('#annotation-expand').click();
      if (width !== 390) {
        await at('#annotation-review-accept').press('Enter');
        await at('#annotation-btn-confirm-page:focus').waitFor();
        await at('#annotation-thumb-strip [aria-current="page"]').press('End');
        await at('#annotation-thumb-strip [data-slide-id="s24"]:focus').waitFor();
        assert.equal(await at('#annotation-thumb-strip [aria-current="page"]').getAttribute('data-slide-id'),'s1');
        await page.keyboard.press('Enter');
        await at('#annotation-thumb-strip [data-slide-id="s24"][aria-current="page"]:focus').waitFor();
      }
      assert.equal(await viewport.evaluate(node => node.scrollLeft),0);
    }

    await auditAnnotationCanvas(1024, 768);
    await auditAnnotationCanvas(1366, 768, true);
    await auditAnnotationCanvas(390, 844);
    await page.setViewportSize({width:1366, height:768});

    await enter(10, {runtimeOff: true});
    await at('#annotation-btn-check-page').waitFor();
    assert(await at('#annotation-btn-ai-plan').isDisabled());
    assert(!await at('#annotation-btn-goto-images').isVisible());
    assert(!/缺少图片/.test(await at('#annotation-missing-reason').innerText()));
    current.runtimeOff = false;
    await at('#annotation-btn-check-page').click();
    await at('#annotation-workspace-body').waitFor();
    await at('#annotation-btn-ai-plan:enabled').waitFor();
    await at('[data-slide-id="s12"].annotation-page-tab').press('Enter');
    await at('[data-slide-id="s12"].annotation-page-tab[aria-current=page]:focus').waitFor();
    await enter(10, {noImage: true});
    await at('#annotation-btn-goto-images').waitFor();
    assert(await at('#annotation-btn-ai-plan').isDisabled());
    assert(!await at('#annotation-btn-goto-narration').isVisible());

    await enter(10, {bulk:true});
    await at('#annotation-apply-ready:enabled').click();
    await page.getByRole('button', {name:'批量应用',exact:true}).click();
    await at('#annotation-apply-ready').waitFor({state:'hidden'});
    assert.deepEqual(current.confirmBody, {expected_revision:1,accepted_review:[]});
    assert.deepEqual(writes.filter(([,url]) => url.endsWith('/confirm')), [['POST','/annotations/slides/s1/confirm']]);
    await enter(10, {saveError: 422});
    await at('#annotation-btn-ai-plan:enabled').waitFor();
    const checkPageTabs = async () => {
      const tabs = page.locator('#annotation-thumb-strip .annotation-page-tab');
      assert.deepEqual(await tabs.allTextContents(), pages.map((_, i) => `第 ${i + 1} 页`));
      assert.deepEqual(await tabs.evaluateAll(nodes => nodes.map(node => node.getAttribute('aria-label'))),
        pages.map((_, i) => `切换到第 ${i + 1} 页`));
    };
    await checkPageTabs();
    await at('#annotation-review-pending').click();
    assert(await at('#annotation-edit-style-color').isVisible());
    const frame = at('#annotation-canvas-frame');
    const normal = await frame.boundingBox();
    await at('#annotation-expand').click();
    await page.waitForFunction(width => document.getElementById('annotation-canvas-frame').getBoundingClientRect().width > width, normal.width);
    await at('#annotation-pan').click();
    const viewport = await at('#annotation-canvas-viewport').boundingBox();
    const beforePan = await frame.boundingBox();
    await page.mouse.move(viewport.x + 175, viewport.y + 155);
    await page.mouse.down();
    await page.mouse.move(viewport.x + 90, viewport.y + 80, {steps:5});
    await page.mouse.up();
    const afterPan = await frame.boundingBox();
    assert(afterPan.x < beforePan.x && afterPan.y < beforePan.y);
    await at('#annotation-expand').click();
    await at('#annotation-item-editor summary').click();
    const pad = at('#annotation-edit-style-padding');
    assert.equal(await pad.inputValue(), '0');
    for (const id of ['new-style', 'range-mode', 'edit-trigger-mode', 'edit-mask-group', 'edit-style-type']) {
      await menu('#annotation-' + id);
    }
    assert(await at('#annotation-btn-ai-all').isVisible());
    await menu('#annotation-ai-emphasis');
    await pad.fill('12');
    await pad.blur();
    await at('#annotation-save-status[data-state="invalid"] .annotation-save-retry').waitFor();
    await at('.annotation-failed-discard').click();
    await at('#modal-confirm').waitFor();
    await page.keyboard.press('Escape');
    await at('#modal-confirm').waitFor({state: 'hidden'});
    for (const [code, expected] of [[409, 'conflict'], [503, 'error'], [0, 'saved']]) {
      current.saveError = code;
      await at('.annotation-save-retry').press('Enter');
      await at('#annotation-save-status[data-state="' + expected + '"]').waitFor();
    }
    assert.equal(writes.filter(w => w[0] === 'PATCH').length, 4);

    await enter(10);
    await at('#annotation-btn-ai-plan:enabled').waitFor();
    await at('#annotation-btn-preview').click();
    await at('#annotation-video-empty').waitFor();
    assert(!await at('#annotation-video-jump').isVisible());
    await at('#annotation-video-review').click();
    await at('#annotation-video-jump').waitFor();
    assert(await at('#annotation-video-download').isDisabled());
    await menu('#annotation-video-item');
    const preview = at('#annotation-sync-preview .annotation-video-screen');
    const toolbar = preview.locator('.shared-video-tools');
    const previewSpeed = toolbar.getByRole('button', {name: /^播放倍速：/});
    const previewVolume = toolbar.getByRole('button', {name: /^音量增强：/});
    const full = toolbar.getByRole('button', {name: '全屏', exact: true});
    await previewSpeed.click();
    await page.getByRole('listbox', {name: '播放倍速', exact: true})
      .getByRole('option', {name: '1.5×', exact: true}).click();
    assert.equal(await previewSpeed.getAttribute('aria-label'), '播放倍速：1.5×');
    await previewSpeed.press('ArrowDown');
    await page.getByRole('listbox', {name: '播放倍速', exact: true}).waitFor();
    await page.keyboard.press('Escape');
    assert(await previewSpeed.evaluate(node => node === document.activeElement));
    await full.click();
    const exit = toolbar.getByRole('button', {name: '退出全屏', exact: true});
    await exit.waitFor();
    assert(await preview.evaluate(node => node.ownerDocument.fullscreenElement === node));
    await previewVolume.press('ArrowDown');
    const gainList = page.getByRole('listbox', {name: '音量增强', exact: true});
    await gainList.waitFor();
    assert(await gainList.evaluate(node => document.fullscreenElement.contains(node)));
    await page.keyboard.press('End');
    await page.keyboard.press('Enter');
    assert.equal(await previewVolume.getAttribute('aria-label'), '音量增强：200%');
    await exit.click();
    await full.waitFor();
    assert.equal(await previewSpeed.getAttribute('aria-label'), '播放倍速：1.5×');
    assert.equal(await previewVolume.getAttribute('aria-label'), '音量增强：200%');
    assert(await at('#annotation-sync-preview').isVisible());
    await at('#annotation-video-close').click();

    await enter(9, {dhError: true});
    await at('#dh-config-retry').waitFor();
    assert(await at('#dh-enabled').isDisabled());
    current.dhError = false;
    current.full = {status: 'done', video_exists: true, video_stale: true};
    await at('#dh-config-retry').click();
    await at('.dh-slide-chip.dh-failed').waitFor();
    assert.match(await at('#dh-slide-status').innerText(), /已变化/);
    assert(await at('#dh-enabled').isEnabled());
    const ranges = page.locator('#dh-panel-body input[type=range]');
    assert.equal(await ranges.count(), 6);
    for (const range of await ranges.all()) {
      assert(await range.evaluate(el => el.labels.length && el.offsetHeight >= 24));
    }
    const file = at('#dh-comfyui-avatar-file');
    await file.focus();
    assert(await file.evaluate(el => document.activeElement === el));
    await menu('#dh-sync-mode');
    await at('[data-dh-shape="rect"]').click();
    assert.equal(await at('[data-dh-shape="rect"]').getAttribute('aria-pressed'), 'true');
    await at('#dh-tab-upload').click();
    await at('#dh-mode-panel-upload').waitFor();
    assert.equal(await at('#dh-tab-upload').getAttribute('aria-pressed'), 'true');
    await menu('#dh-upload-short-policy');
    await enter(9, {full: {status: 'done', video_exists: false}});
    await at('.dh-slide-chip.dh-failed').waitFor();
    assert.match(await at('#dh-slide-status').innerText(), /缺失/);
    await enter(9, {full: {status: 'queued'}});
    await at('#dh-slide-status [data-task-state=queued]').waitFor();
    assert(await at('#dh-btn-generate-all').isDisabled());

    await enter(8, {empty: true});
    await at('.step8-pptx-delete').waitFor();
    for (const id of ['render', 'pptx', 'download-srt']) assert(await at('#step8-btn-' + id).isDisabled(), id);
    assert.match(await at('#step8-pptx-feedback').innerText(), /分镜/);
    assert.equal(await page.locator('#step8-pptx-list a[download]').count(), 1);
    await at('#step8-video-list a[download]').waitFor();
    assert.equal(await page.locator('#step8-video-list a[download]').count(), 1);
    await enter(8, {annotationError: true});
    await at('#step8-annotation-repair').waitFor();
    assert(await at('#step8-btn-render').isDisabled());
    current.annotationError = false;
    await at('#step8-annotation-repair').click();
    await at('#step8-btn-render:enabled').waitFor();
    assert.match(await at('#step8-annotation-note').innerText(), /跳过 1 条 AI 草稿/);
    // Another editor changes a page while this output tab stays open.
    current.annotationBlocked = true;
    const beforeRender = writes.length;
    await at('#step8-btn-render').click();
    await at('#step8-annotation-repair').waitFor();
    assert(!writes.slice(beforeRender).some(([, endpoint]) => endpoint === '/steps/8/render'));
    await enter(8, {annotationBlocked: true});
    await at('#step8-annotation-repair').waitFor();
    assert.match(await at('#step8-render-gate').innerText(), /第 12 页批注尚未确认/);
    assert(await at('#step8-btn-render').isDisabled());
    assert(await at('#step8-btn-pptx').isEnabled());
    assert(await at('#step8-btn-download-srt').isEnabled());
    await at('#step8-annotation-repair').click();
    await at('[data-slide-id="s12"].annotation-page-tab[aria-current=page]').waitFor();
    await at('.annotation-review-row[data-annotation-id="a1"][aria-pressed=true]').waitFor();
    await checkPageTabs();
    assert.match(await at('#annotation-confirm-hint').innerText(), /再生成 MP4/);
    await enter(8, {statusError: true});
    await at('#step8-video-list a[download]').waitFor();
    assert(await at('#step8-btn-render').isDisabled());
    assert.match(await at('#step8-render-gate').innerText(), /状态/);
    assert(await at('#step8-btn-pptx').isEnabled());
    assert(await at('#step8-btn-download-srt').isEnabled());
    await enter(8, {retry: true});
    await at('#step8-btn-render:enabled').click();
    await at('#step8-render-feedback').waitFor();
    assert.match(await at('#step8-render-feedback').innerText(), /已按请求停止/);
    assert(await at('#step8-btn-render').isEnabled());
    await at('#step8-btn-render').click();
    await at('#step8-loading[data-task-state=queued]').waitFor();
    assert.equal(current.attempt, 2);
    assert.equal(await at('#step8-render-feedback').textContent(), '');
    assert(!await at('#step8-render-feedback').isVisible());
    assert.equal(await page.getByText(/已按请求停止/).count(), 0);
    assert(await at('#step8-btn-render').isDisabled());
    await enter(8, {queued: true});
    await at('#step8-loading[data-task-state=queued]').waitFor();
    await at('#step8-pptx-loading[data-task-state=queued]').waitFor();
    for (const name of ['loading-text', 'pptx-loading-text']) {
      assert.match(await at('#step8-' + name).innerText(), /排队中/);
    }
    // Reopen before the previous poll's next tick; the backend is now idle.
    // A timer from the previous visit cannot keep either output action locked.
    current.queued = false;
    await page.evaluate(() => window.navigateToStep(8));
    assert(await at('#step8-btn-render').isEnabled(), 'completed task left the render button locked on re-entry');
    assert(!await at('#step8-loading').isVisible(), 'stale video spinner on re-entry');
    assert(await at('#step8-btn-pptx').isEnabled());
    assert(!await at('#step8-pptx-loading').isVisible(), 'stale PPTX spinner on re-entry');
    await enter(8, {pptError: true});
    await at('#step8-pptx-feedback').waitFor();
    assert.match(await at('#step8-pptx-feedback').innerText(), /失败/);
    assert(await at('#step8-btn-pptx').isDisabled());
    assert.equal(await page.locator('#step8-pptx-list a[download]').count(), 1);
    await enter(8, {blocked: true});
    await at('#step8-pptx-feedback').waitFor();
    assert.match(await at('#step8-pptx-feedback').innerText(), /第 2 页/);
    assert(await at('#step8-btn-pptx').isDisabled());
    await page.locator('.step8-pptx-delete').last().click();
    await at('#modal-confirm').waitFor();
    assert.match(await at('#modal-confirm').innerText(), /记录1\.pptx/);
    assert.match(await at('#modal-confirm').innerText(), /文件已缺失/);
    await page.keyboard.press('Escape');
    assert(!writes.some(w => w[0] === 'DELETE'));
    const player = at('#step8-video-list .shared-video-player');
    await player.locator('.output-playback-settings summary').click();
    const settings = player.locator('.output-playback-settings');
    const playbackRate = settings.getByRole('button', {name: /^播放倍速：/});
    await playbackRate.click();
    await page.getByRole('listbox', {name: '播放倍速'}).getByRole('option', {name: '1.5×', exact: true}).click();
    assert.equal(await playbackRate.getAttribute('aria-label'), '播放倍速：1.5×');
    await page.waitForFunction(() => [...document.querySelectorAll('#step8-video-list video, #step8-video-list audio')]
      .some(media => media.playbackRate === 1.5));
    const volume = settings.getByRole('button', {name: /^音量增强：/});
    await volume.press('ArrowDown');
    await page.getByRole('listbox', {name: '音量增强'}).waitFor();
    await page.keyboard.press('ArrowDown');
    await page.keyboard.press('Enter');
    assert.equal(await volume.getAttribute('aria-label'), '音量增强：150%');
    assert(await volume.evaluate(el => el === document.activeElement));
    await page.keyboard.press('Escape');
    assert.equal(await player.locator('.output-playback-settings').getAttribute('open'), null);
    assert.equal(await player.locator('.shared-video-tools').count(), 0);
    await page.setViewportSize({width:390, height:844});
    await settings.locator('summary').click();
    await playbackRate.click();
    const narrowOptions = page.getByRole('listbox', {name: '播放倍速', exact: true});
    const narrow = await narrowOptions.boundingBox();
    assert(narrow && narrow.x >= 0 && narrow.x + narrow.width <= 391);
    await narrowOptions.getByRole('option', {name: '2×', exact: true}).click();
    assert.equal(await playbackRate.getAttribute('aria-label'), '播放倍速：2×');
    await page.keyboard.press('Escape');
    assert.equal(await settings.getAttribute('open'), null);
    await page.setViewportSize({width:1366, height:768});
    const speed = at('.step8-speed-generate');
    await speed.waitFor();
    assert(await speed.isDisabled());
    await menu('.step8-speed-select', true);
    assert(await speed.isEnabled());
    await at('.step8-speed-select').selectOption({value: '1'}, {force: true});
    assert(await speed.isDisabled());
    // Real clicks: an unavailable metadata read leaves the original panel,
    // selected step and focused task intact. Retry routes to the intended step.
    await enter(10);
    await at('#annotation-btn-ai-plan:enabled').waitFor();
    current.projectError = true;
    await at('#step10-btn-next').click();
    await at('#workspace-navigation-error').waitFor();
    assert(await at('#step-panel-10').isVisible());
    assert(await at('.step-item[data-step="10"][aria-current=step]').isVisible());
    assert(!await at('#step-panel-9').isVisible());
    current.projectError = false;
    await page.getByRole('button', {name:'重试打开', exact:true}).click();
    await at('#step-panel-9').waitFor();
    await at('.step-item[data-step="9"][aria-current=step]').waitFor();
    assert(!await at('#workspace-navigation-error').isVisible());

    // A stale presenter is not complete and does not block independent exports.
    await enter(9, {full: {status:'done', video_exists:true, video_stale:true}});
    await at('.step-item[data-step="9"][aria-label$="待更新"]').waitFor();
    await at('#step9-btn-skip').click();
    await at('#step8-presenter-repair').waitFor();
    assert(await at('#step8-btn-render').isDisabled());
    assert(await at('#step8-btn-pptx').isEnabled());
    assert(await at('#step8-btn-download-srt').isEnabled());
    await at('#step8-presenter-repair').click();
    await at('#workspace-repair-return').waitFor();
    await at('label.dh-enable-toggle').click();
    await at('.step-item[data-step="9"][aria-label$="不使用"]').waitFor();
    await page.getByRole('button', {name:'返回作品输出并检查', exact:true}).click();
    await at('#step8-btn-render:enabled').waitFor();

    // An exact repair action carries a stable id; SRT/PPTX remain independent.
    await enter(8, {audioMissing: true, narration: true});
    await at('#step8-audio-repair').waitFor();
    assert.match(await at('#step8-audio-repair').innerText(), /第 12 页/);
    assert(await at('#step8-btn-pptx').isEnabled());
    assert(await at('#step8-btn-download-srt').isEnabled());
    await at('#step8-audio-repair').click();
    await at('.step6-slide-row[data-slide-id="s12"]:focus').waitFor();
    await page.getByRole('button', {name:'返回作品输出并检查', exact:true}).click();
    await at('#step8-audio-repair').waitFor();

    // Safe-to-skip AI drafts require an explicit render choice, not a
    // settings mutation. A changed decision must be shown before submitting.
    await enter(8);
    await at('#step8-btn-render:enabled').waitFor();
    assert.equal((await at('#step8-btn-render').innerText()).trim(), '仅使用已确认批注生成 MP4');
    assert.match(await at('#step8-annotation-note').innerText(), /草稿仍会保留/);
    const previousWrites = writes.length;
    current.noOmission = true;
    await at('#step8-btn-render').click();
    await at('#step8-render-feedback:visible').waitFor();
    assert.match(await at('#step8-render-feedback').innerText(), /勾画状态已更新/);
    assert.equal((await at('#step8-btn-render').innerText()).trim(), '生成 MP4');
    assert.equal(writes.length, previousWrites, 'changed annotation use must not start rendering or mutate settings');

    assert.deepEqual(errors, []);
    console.log('Finish UI: annotation recovery, presenter states, export actions, repair handoffs and keyboard menus passed.');
  } finally {
    await browser.close();
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
