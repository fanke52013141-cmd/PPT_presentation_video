// Isolated Step 6 regression, with the shipped UI, synthetic audio and no live APIs.
// NODE_PATH=... PPT_STUDIO_TEST_BROWSER=... node checks/test_annotation_review.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const root = path.resolve(__dirname, '..', 'static');

function silence() {
  const size = 12 * 8000 * 2, wave = Buffer.alloc(size + 44);
  wave.write('RIFF'); wave.writeUInt32LE(size + 36, 4); wave.write('WAVEfmt ', 8);
  wave.writeUInt32LE(16, 16); wave.writeUInt16LE(1, 20); wave.writeUInt16LE(1, 22);
  wave.writeUInt32LE(8000, 24); wave.writeUInt32LE(16000, 28);
  wave.writeUInt16LE(2, 32); wave.writeUInt16LE(16, 34);
  wave.write('data', 36); wave.writeUInt32LE(size, 40);
  return wave;
}

async function run() {
  const browser = await chromium.launch({headless:true, executablePath:process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath()});
  try {
    const p = await browser.newPage({viewport:{width:1366, height:768}, reducedMotion:'reduce'});
    p.setDefaultTimeout(15000);
    const errors = [], writes = [];
    p.on('pageerror', error => errors.push(error.message));
    await p.route('**/*', async route => {
      const {hostname, pathname} = new URL(route.request().url());
      if (hostname !== 'studio.test') return route.abort();
      if (pathname.endsWith('/audio')) {
        // Chromium needs byte range support to make the file seekable.
        const wave = silence(), range = route.request().headers().range;
        const start = Number(range?.match(/bytes=(\d+)-/)?.[1] || 0);
        const headers = {'accept-ranges':'bytes'};
        if (range) headers['content-range'] = 'bytes ' + start + '-' + (wave.length - 1) + '/' + wave.length;
        return route.fulfill({status:range ? 206 : 200, body:wave.subarray(start), contentType:'audio/wav', headers});
      }
      if (pathname.endsWith('/image')) return route.fulfill({contentType:'image/svg+xml', body:
        '<svg xmlns="http://www.w3.org/2000/svg" width="1920" height="1080"><rect width="100%" height="100%" fill="#fffef8"/></svg>'});
      if (pathname.startsWith('/api/')) {
        if (pathname.includes('/annotations') && route.request().method() !== 'GET') writes.push(pathname);
        return route.fulfill({json:{success:true, courses:[], standalone_projects:[], accounts:[], projects:[], packages:[], configs:[], settings:{}}});
      }
      const target = path.resolve(root, pathname.slice(1));
      if (!target.startsWith(root + path.sep) || !fs.existsSync(target)) return route.abort();
      return route.fulfill({path:target});
    });
    await p.goto('http://studio.test/index.html');
    await p.evaluate(() => {
      document.body.classList.add('workspace-open');
      document.getElementById('page-home').style.display = 'none';
      document.getElementById('page-workspace').style.display = 'flex';
      document.querySelectorAll('.step-panel').forEach(panel => panel.style.display = 'none');
      document.getElementById('step-panel-10').style.display = 'block';
      state.currentProject = {id:'test', step_status:{}};
      state.currentStep = 10;
      const make = (id, quote, start, x, y) => ({
        annotation_id:id, status:{content:'draft', spatial:'valid', temporal:'awaiting_audio'},
        target:{kind:'text', quote, polygons:[[[x,y],[x+300,y],[x+300,y+85],[x,y+85]]]},
        timing:{trigger_mode:'manual', manual_start_sec:start, manual_end_sec:start+.5, hold_mode:'slide_end', time_reference:'audio'},
        style:{type:'ellipse', color:'#d9480f', width:5},
      });
      const first = make('first', '报名时间', 1.25, 0, 0);
      const ignored = make('ignored', '已忽略', 3, 660, 400);
      ignored.status.content = 'disabled';
      ignored.status.spatial = 'stale';
      const ai = make('ai', '缴费截止', 4, 960, 520);
      ai.anchor = {beat_id:'b', range:[0,4], quote:'报名截止'};
      ai.timing = {trigger_mode:'anchor_start', draw_duration_sec:.6, hold_mode:'slide_end', offset_sec:.1};
      ai.status.spatial = 'needs_review';
      ai.review_issues = [{code:'screen_narration_mismatch'}];
      const stale = make('old', '确认时间', 6.75, 960, 520);
      stale.inputs = {image_hash:'old'};
      const applied = make('applied', '考试范围', 9.1, 1620, 995);
      applied.status = {content:'confirmed', spatial:'needs_review', temporal:'manual'};
      applied.review_issues = [{code:'small_text_target'}];
      Object.assign(ANNOTATIONS_WS, {projectId:'test', slideIds:['s1'], selectedAnnotationId:null,
        summary:{settings:{enabled:true}}, page:{slide_id:'s1', revision:1, imageHash:'current',
          audio_start_sec:0, audio_content_duration_sec:12, slide_duration_sec:12,
          narration:{beats:[{beat_id:'b', spoken_text:'报名截止'}]}, narration_cues:[],
          audio_locator:{ai:{...ai.anchor, start:4.4, end:5.1}},
          items:[first, ignored, ai, stale, applied]}});
      renderAnnotationWorkspace();
    });
    const get = name => p.locator('#annotation-' + name);
    const rows = p.locator('.annotation-review-row');
    const pins = p.locator('.annotation-review-pin');
    const clock = () => p.evaluate(() => document.querySelector('#annotation-range audio').currentTime);
    const current = () => p.evaluate(() => ANNOTATIONS_WS.selectedAnnotationId);
    const original = await p.evaluate(() => JSON.stringify(ANNOTATIONS_WS.page.items));
    await p.waitForFunction(() => AnnotationTimeline.ready());
    assert.equal(await get('review-all').textContent(), '全部 4');
    assert.equal(await get('review-pending').textContent(), '待核对 2');
    assert.deepEqual(await pins.allTextContents(), ['01', '03', '04', '05']);
    assert.deepEqual(await rows.locator('.annotation-review-number').allTextContents(), ['01', '03', '04', '05']);
    assert.match(await rows.nth(1).innerText(), /用词不同/);
    assert.match(await rows.nth(2).innerText(), /画面已变/);
    assert.equal(await get('canvas-overlay').locator('.annotation-review-pin').count(), 0, 'editing aids are not video ink');
    await get('review-toggle').click();
    assert.equal(await pins.first().isVisible(), false);
    await get('review-toggle').click();
    assert.equal(await pins.first().isVisible(), true);
    await get('review-pending').click();
    assert.equal(await current(), 'ai');
    assert.equal(await clock(), 4.5, 'real measured cue plus offset');
    assert.deepEqual(await pins.allTextContents(), ['03', '04']);
    await p.evaluate(() => renderAnnotationItems());
    assert.equal(await get('review-pending').getAttribute('aria-pressed'), 'true', 'filter survives a redraw');
    await get('review-next').click();
    assert.equal(await current(), 'old');
    assert.equal(await clock(), 6.75);
    await get('review-prev').press('Enter');
    assert.equal(await current(), 'ai');
    assert.equal(await get('review-prev').evaluate(n => n === document.activeElement), true);
    await get('review-all').click();
    await pins.first().click();
    assert.equal(await current(), 'first');
    assert.equal(await clock(), 1.25);
    assert.equal(await rows.first().getAttribute('aria-pressed'), 'true');
    assert.equal(await p.locator('.annotation-card.selected').getAttribute('data-annotation-id'), 'first');
    assert.equal(await p.locator('.annotation-time-clip.selected').getAttribute('data-annotation-id'), 'first');
    await rows.nth(1).press('Enter');
    assert.equal(await current(), 'ai');
    assert.equal(await p.locator('.annotation-review-pin[aria-pressed="true"]').innerText(), '03');
    assert.ok(await rows.nth(1).evaluate(node => node === document.activeElement));
    await p.evaluate(() => { AnnotationTimeline.seek(7); renderAnnotationItems(); });
    assert.equal(await clock(), 7, 'render must not move the clock');
    for (const [width, height] of [[1366,768],[1024,650],[390,844]]) {
      await p.setViewportSize({width,height});
      await p.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      const checks = await p.evaluate(() => {
        const container = document.getElementById('annotation-review-pins').getBoundingClientRect();
        const rects = Array.from(document.querySelectorAll('.annotation-review-pin'), el => el.getBoundingClientRect());
        return {
          wrapped:innerWidth >= 1024 && Math.abs(document.getElementById('annotation-btn-select').getBoundingClientRect().y
            - document.getElementById('annotation-btn-preview').getBoundingClientRect().y) > 2,
          clipped:rects.some(box => box.left < container.left - .5 || box.top < container.top - .5 ||
            box.right > container.right + .5 || box.bottom > container.bottom + .5),
          overlapped:rects.some((a,i) => rects.slice(i+1).some(b => Math.hypot(a.x-b.x, a.y-b.y) < 23.5)),
          overflow:Array.from(document.querySelectorAll('#annotation-review, #annotation-review-list, .annotation-review-nav, .annotation-inspector-tools, .annotation-inspector-tools > button'))
            .filter(node => node.scrollWidth > node.clientWidth + 1).map(node => node.id || node.className),
        };
      });
      assert.deepEqual(checks, {wrapped:false, clipped:false, overlapped:false, overflow:[]}, 'editor geometry at ' + width + ': ' + JSON.stringify(checks));
    }
    await p.setViewportSize({width:1366,height:768});
    await get('review-region').click();
    assert.equal(await p.evaluate(() => ANNOTATIONS_ED.drawMode), 'region');
    assert.equal(await pins.first().isVisible(), false);
    await get('review-next').click();
    assert.equal(await current(), 'ai', 'unsaved repair must retain its owner');
    await get('cancel-repair').click();
    await get('range-redraw').click();
    assert.equal(await p.evaluate(() => ANNOTATIONS_ED.drawMode), 'freehand');
    assert.equal(await pins.first().isVisible(), false);
    await get('cancel-repair').click();
    await get('range-play').click();
    await pins.first().waitFor({state:'hidden'});
    await get('range-play').click();
    await pins.first().waitFor({state:'visible'});
    assert.equal(await p.evaluate(() => JSON.stringify(ANNOTATIONS_WS.page.items)), original);
    assert.deepEqual(writes, [], 'reviewing is not applying');
    await p.evaluate(() => {
      ANNOTATIONS_WS.page.audio_locator = {};
      const item = ANNOTATIONS_WS.page.items[2];
      item.review_issues = [{code:'custom',message:'<img src=x onerror=alert(1)>'}];
      renderAnnotationItems();
    });
    assert.match(await rows.nth(1).innerText(), /未定位到词/);
    assert.equal(await rows.locator('img').count(), 0);
    await p.evaluate(() => {
      const item = ANNOTATIONS_WS.page.items[2];
      item.status = {content:'confirmed', spatial:'valid', temporal:'stale'};
      renderAnnotationItems();
    });
    assert.match(await rows.nth(1).innerText(), /讲稿已变，请重新关联触发词/);
    assert.equal(await get('review-pending').textContent(), '待核对 2');
    await get('review-pending').click();
    assert.deepEqual(await pins.allTextContents(), ['03', '04']);
    // T05: hard-blocked items (stale temporal/spatial) cannot be accepted with "确认这一处".
    assert.equal(await get('review-accept').isVisible(), false, 'hard-blocked stale item must hide accept button');
    // Switch to two reviewable AI drafts (needs_review with valid timing) to verify T05 + T06.
    await p.evaluate(() => {
      ANNOTATIONS_WS.page.narration = {beats:[{beat_id:'b', spoken_text:'报名截止缴费截止'}]};
      ANNOTATIONS_WS.page.audio_locator = {
        ai: {beat_id:'b', quote:'报名截止', range:[0,4], start:4.4, end:5.1},
        ai2: {beat_id:'b', quote:'缴费截止', range:[4,8], start:5.5, end:6.2},
      };
      ANNOTATIONS_WS.page.items[2] = {
        ...ANNOTATIONS_WS.page.items[2],
        anchor:{beat_id:'b', quote:'报名截止', range:[0,4]},
        status:{content:'draft', spatial:'needs_review', temporal:'word_aligned'},
        review_issues:[{code:'ambiguous', message:'请核对位置'}],
      };
      ANNOTATIONS_WS.page.items[3] = {
        annotation_id:'ai2',
        status:{content:'draft', spatial:'needs_review', temporal:'word_aligned'},
        target:{kind:'text', quote:'缴费截止', polygons:[[[260,300],[460,300],[460,360],[260,360]]]},
        anchor:{beat_id:'b', quote:'缴费截止', range:[4,8]},
        style:{type:'ellipse', color:'#d9480f', opacity:0.9, width:5, padding:4},
        timing:{trigger_mode:'anchor_start', offset_sec:0, draw_duration_sec:0.6, hold_mode:'slide_end', exit_duration_sec:0},
        review_issues:[{code:'ambiguous', message:'请核对第二处'}],
      };
      ANNOTATIONS_WS.selectedAnnotationId = 'ai';
      renderAnnotationItems();
    });
    assert.equal(await get('review-pending').textContent(), '待核对 2');
    assert.equal(await get('review-accept').isVisible(), true);
    await get('review-accept').click();
    assert.equal(await get('review-pending').textContent(), '待核对 1');
    assert.equal(await current(), 'ai2');
    // T06: re-selecting an already-reviewed item and clicking "待核对" must activate pending filter on ai2.
    await get('review-all').click();
    await rows.nth(1).click();
    assert.equal(await current(), 'ai');
    await get('review-pending').click();
    assert.equal(await get('review-pending').getAttribute('aria-pressed'), 'true');
    assert.equal(await current(), 'ai2');
    // Editing the reviewed item invalidates its local review stamp.
    await p.evaluate(() => {
      ANNOTATIONS_WS.page.items[2].style.width = 11;
      renderAnnotationItems();
    });
    assert.equal(await get('review-pending').textContent(), '待核对 2');
    assert.deepEqual(writes, [], 'review decisions are local until page confirmation');
    await p.evaluate(() => {
      ANNOTATIONS_WS.page = {...ANNOTATIONS_WS.page, slide_id:'s2', items:[]};
      ANNOTATIONS_WS.selectedAnnotationId = null;
      renderAnnotationItems();
    });
    assert.equal(await pins.count(), 0);
    assert.equal(await get('review').isVisible(), false);
    // A draft can be proofed explicitly but never downloaded as the final preview.
    // Mock only the preview worker and player boundary, click the shipped controls.
    await p.evaluate(() => {
      const mark = (id, content, x) => ({
        annotation_id:id, status:{content, spatial:'valid', temporal:'manual'},
        target:{kind:'region', polygons:[[[x,100],[x+120,100],[x+120,170],[x,170]]]},
        timing:{trigger_mode:'manual', manual_start_sec:1, manual_end_sec:1.6,
          hold_mode:'slide_end', time_reference:'audio'},
        style:{type:'ellipse', color:'#d9480f', width:5},
      });
      ANNOTATIONS_WS.summary = {settings:{enabled:true},readiness:{can_render:true,
        skipped_ai_drafts:1, skipped_by_slide:{s1:1}}};
      ANNOTATIONS_WS.page = {...ANNOTATIONS_WS.page, slide_id:'s1', revision:2,
        items:[mark('pending','draft',100),mark('approved','confirmed',700)]};
      ANNOTATIONS_WS.selectedAnnotationId = 'pending';
      window.AnnotationPlayer = {
        mount(_root, props) { window.previewIds = props.slides[0].annotation_timeline.events.map(e => e.annotation_id); },
        frame() { return 0; }, pause() {}, stop() {},
      };
      const read = API.get.bind(API), send = API.post.bind(API);
      API.post = async (url, payload, options) => url.endsWith('/annotations/jobs')
        ? {job_id:payload.include_ai_drafts ? 'review' : 'output'} : send(url, payload, options);
      API.get = async (url, options) => {
        if (!url.includes('/annotations/jobs/')) return read(url, options);
        const review = url.endsWith('/review');
        return {status:'succeeded',result:{
          revision:2, skipped_ai_drafts:review ? 0 : 1,
          scene:{layers:[],canvas:{}},audio_url:'/audio',audio_timeline:{},animation_timeline:{},
          timeline:{canvas:[1920,1080],fps:30,slide_duration_sec:6,
            events:(review ? ['pending','approved'] : ['approved']).map(annotation_id => ({annotation_id,strokes:[]}))},
        }};
      };
      renderAnnotationWorkspace();
    });
    await p.waitForFunction(() => AnnotationTimeline.ready());
    await get('btn-preview').click();
    await get('sync-preview').waitFor({state:'visible'});
    assert.deepEqual(await p.evaluate(() => window.previewIds), ['approved']);
    assert.match(await get('sync-preview').innerText(), /跳过 1 条 AI 草稿/);
    assert.equal(await get('video-item').locator('option').count(), 1);
    assert.match(await get('video-item').locator('option').innerText(), /第 2 条/);
    assert.equal(await get('video-download').isEnabled(), true);
    await get('video-review').click();
    await p.waitForFunction(() => window.previewIds.length === 2);
    assert.equal(await get('video-download').isEnabled(), false);
    assert.match(await get('sync-preview').innerText(), /1 条未确认/);
    await get('video-review').click();
    await p.waitForFunction(() => window.previewIds.length === 1);
    assert.equal(await get('video-download').isEnabled(), true);
    await get('video-close').click();
    assert.deepEqual(writes, [], 'switching between review and output neither confirms nor saves drafts');
    assert.deepEqual(errors, []);
    console.log('Step 6 annotation review checks passed.');
  } finally { await browser.close(); }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
