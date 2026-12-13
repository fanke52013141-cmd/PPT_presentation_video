// Offline Chromium integration: the real workspace, editor, review, timeline
// and <audio> clock; no backend, model, network, account or project needed.
// Run: PPT_STUDIO_TEST_BROWSER=/path/to/chromium node checks/test_annotation_timeline_editor.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const local = path.resolve(__dirname, '../static');
const root = process.env.PPT_STUDIO_TEST_STATIC || local;

function wav(seconds) {
  const n = 8000 * seconds;
  const bytes = Buffer.alloc(44 + n, 128);
  bytes.write('RIFF'); bytes.writeUInt32LE(n + 36, 4);
  bytes.write('WAVEfmt ', 8); bytes.writeUInt32LE(16, 16);
  bytes.writeUInt16LE(1, 20); bytes.writeUInt16LE(1, 22);
  bytes.writeUInt32LE(8000, 24); bytes.writeUInt32LE(8000, 28);
  bytes.writeUInt16LE(1, 32); bytes.writeUInt16LE(8, 34);
  bytes.write('data', 36); bytes.writeUInt32LE(n, 40);
  return bytes;
}

async function main() {
  const browser = await chromium.launch({ headless:true,
    executablePath: process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath(),
    args:['--disable-background-networking'] });
  try {
    const page = await browser.newPage({viewport:{width:1440, height:960}, reducedMotion:'reduce'});
    page.setDefaultTimeout(4500);
    const errors = [];
    page.on('pageerror', e => {console.error(e); errors.push(e.message);});
    const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8')
      .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, '')
      .replace(/<link\b[^>]*https?:[^>]+>/gi, '');
    const audio = wav(12);
    await page.route('**/*', route => {
      const {origin,pathname} = new URL(route.request().url());
      if (origin !== 'http://studio.test') return route.abort();
      if (pathname === '/') return route.fulfill({contentType:'text/html', body:html});
      if (pathname.endsWith('/audio')) {
        const range = route.request().headers().range;
        const start = Number(range?.match(/^bytes=(\d+)/)?.[1] || 0);
        const headers = {'Accept-Ranges':'bytes'};
        if (range) headers['Content-Range'] = 'bytes ' + start + '-' + (audio.length - 1) + '/' + audio.length;
        return route.fulfill({status:range ? 206 : 200, headers, contentType:'audio/wav',body:audio.subarray(start)});
      }
      if (pathname.endsWith('/image')) return route.fulfill({contentType:'image/svg+xml',
        body:'<svg xmlns="http://www.w3.org/2000/svg" width="1920" height="1080"></svg>'});
      if (/^\/[\w-]+\.css$/.test(pathname)) return route.fulfill({path:path.join(
        pathname === '/annotation_timeline.css' ? local : root, pathname.slice(1))});
      return route.abort();
    });
    await page.goto('http://studio.test/');
    await page.evaluate(() => {
      const panel = document.getElementById('step-panel-10');
      const main = document.createElement('main');
      main.id = 'workspace-main';
      main.append(panel);
      document.body.replaceChildren(main);
      document.body.className = 'workspace-open';
      panel.style.display = 'block';
      window.getProjectCanvasGeometry = () => ({width:1920, height:1080});
      window.escHtml = text => {const node = document.createElement('div'); node.textContent = text; return node.innerHTML;};
      window.showToast = () => {};
    });
    for (const file of ['flow','annotation_playback','annotations_core','annotations_workspace',
      'annotation_audio_calibration','annotations_editor','annotation_timeline_editor','annotation_review','event_bindings']) {
      await page.addScriptTag({path:path.join(file === 'annotation_timeline_editor' ? local : root, file + '.js')});
    }
    await page.evaluate(() => {
      initAnnotationWorkspaceEvents();
      window.saved = [];
      window.queueAnnotationSave = patch => saved.push(patch);
      const cues = [
        {beat_id:'intro',text:'开场。',start_sec:.25,end_sec:2,words:[]},
        {beat_id:'exam',text:'🌟报名，截止。',start_sec:3,end_sec:6.5,words:[
          {text:'报名',start_sec:3.125,end_sec:4,range:[1,3]},
          {text:'错',start_sec:4.5,end_sec:5,range:[0,1]},
          {text:'截止',start_sec:5.325,end_sec:6,range:[4,6]}]},
        {beat_id:'end',text:'结束。',start_sec:7,end_sec:10,words:[]}
      ];
      const anchor = {beat_id:'exam', quote:'截止', range:[4,6]};
      const ink = (annotation_id, timing, anchor = null) => ({annotation_id, timing, anchor,
        style:{type:'underline',color:'#E34538',width:6,opacity:.8},
        target:{kind:'region',polygons:[[[20,20],[150,20],[150,100],[20,100]]]},
        status:{content:'draft'}});
      Object.assign(ANNOTATIONS_WS, {projectId:'offline', slideIds:['s'], summary:{settings:{enabled:true}},
        histories:{s:AnnotationsCore.createPageHistory()},
        page:{slide_id:'s', imageHash:'synthetic', revision:1, audio_start_sec:.35, slide_duration_sec:12.35,
          audio_content_duration_sec:12, narration_cues:cues,
          narration:{beats:cues.map(cue => ({beat_id:cue.beat_id,spoken_text:cue.text}))},
          audio_locator:{a:{...anchor,start:5.325,end:6}},
          items:[
            ink('a',{trigger_mode:'anchor_start',draw_duration_sec:.65,offset_sec:0,
              hold_mode:'beat_end',exit_duration_sec:.15},anchor),
            ink('m',{trigger_mode:'manual',time_reference:'audio',manual_start_sec:1.2,manual_end_sec:1.85,
              draw_duration_sec:.65,offset_sec:0,hold_mode:'slide_end',exit_duration_sec:0}),
            ink('old',{trigger_mode:'manual',time_reference:'slide',manual_start_sec:8.35,
              draw_duration_sec:.35,offset_sec:0,hold_mode:'duration',hold_duration_sec:1.35,exit_duration_sec:.2}),
            ink('missing',{trigger_mode:'anchor_start',offset_sec:0,draw_duration_sec:.6,hold_mode:'slide_end'},anchor)
          ]}});
      renderAnnotationWorkspace();
    });
    const el = id => page.locator('#annotation-' + id);
    const click = id => el(id).click();
    const clip = id => page.locator('.annotation-time-clip[data-annotation-id="' + id + '"]');
    const time = () => page.evaluate(() => AnnotationTimeline.currentTime());
    const item = () => page.evaluate(() => annotationSelectedItem());
    const writes = () => page.evaluate(() => saved.length);
    const range = () => page.evaluate(() => AnnotationTimeline.range());
    const near = (value,want,tolerance=.002) => assert.ok(Math.abs(value-want) < tolerance, value + ' ≠ ' + want);
    async function drag(node, start, end, cancel = false) {
      await node.scrollIntoViewIfNeeded();
      const box = await node.boundingBox();
      const at = x => page.mouse.move(box.x + box.width*x, box.y + box.height/2, {steps:8});
      await at(start); await page.mouse.down(); await at(end);
      if (cancel) await page.keyboard.press('Escape');
      await page.mouse.up();
    }
    await page.waitForFunction(() => AnnotationTimeline.ready());
    assert.equal(await page.locator('.annotation-time-clip').count(), 3); // unresolved != 0s
    assert.equal(await page.locator('.annotation-cue-clip').count(), 3);
    await clip('a').click();
    near(await time(),5.325);
    assert.equal(await el('range-mode').inputValue(), 'beat_end');
    assert.equal(await el('range-end-label').innerText(), '画完');
    const before = await item();
    await click('nudge-earlier');
    const after = await item();
    assert.deepEqual(after.timing,{...before.timing,offset_sec:-.1});
    assert.deepEqual(after.target,before.target);
    assert.deepEqual(after.anchor,before.anchor);
    near(await time(),5.225);
    await click('nudge-later');
    assert.equal(await writes(),2);

    const x = async () => (await el('playhead').boundingBox()).x;
    const oldX = await x();
    await click('zoom-in');
    near(await x(),oldX,2);
    await click('zoom-in');
    near(await x(),oldX,2);
    for (const id of ['time-ruler','cue-track','time-clips']) {
      near((await el(id).boundingBox()).width,(await el('wave-track').boundingBox()).width,1);
    }
    await click('zoom-fit');
    await drag(el('time-ruler'),.75,.42);
    near(await time(),5.04,.05);
    await el('time-ruler').press('ArrowRight');
    near(await time(),5.14,.05);
    await click('cue-next'); near(await time(),7);
    assert.equal(await page.locator('.annotation-cue-word').count(),0);
    await click('cue-prev'); near(await time(),3);
    assert.equal(await page.locator('.annotation-cue-word').count(),2);
    await page.locator('.annotation-cue-word').first().click();
    near(await time(),3.125);
    assert.equal(await writes(),2); // seek, click, zoom do not edit
    await click('cue-rebind');
    assert.equal((await item()).anchor.quote,'报名');
    assert.deepEqual((await item()).anchor.range,[1,3]);
    assert.equal(await writes(),3);
    await page.evaluate(() => undoAnnotationEdit());
    near((await range()).start,5.325);

    await click('range-audition');
    await page.waitForFunction(() => document.getElementById('annotation-range').dataset.playing === 'true');
    await page.waitForFunction(() => document.getElementById('annotation-range').dataset.playing === 'false');
    near(await time(),6.725,.05);
    await click('range-loop');
    await page.waitForFunction(() => AnnotationTimeline.currentTime() > 6);
    await page.waitForFunction(() => AnnotationTimeline.currentTime() < 5.3);
    assert.equal(await el('range-loop').getAttribute('aria-pressed'),'true');
    await click('range-loop');
    assert.equal(await el('range-loop').getAttribute('aria-pressed'),'false');

    const n = await writes();
    await drag(el('time-clips'),.46,.53,true);
    assert.equal(await writes(),n);
    await drag(el('time-clips'),.46,.53);
    near((await item()).timing.offset_sec,.84,.05);
    assert.equal((await item()).timing.trigger_mode,'anchor_start');
    assert.equal((await item()).timing.draw_duration_sec,.65);
    assert.equal(await writes(),n+1);
    assert.equal(await page.evaluate(() => AnnotationTimeline.nudge(4.9)),false);
    assert.equal(await writes(),n+1);
    await click('range-delete');
    assert.equal((await item()).status.content,'disabled');
    assert.equal(await el('nudge-earlier').isDisabled(),true);
    await click('range-delete');
    assert.equal((await item()).status.content,'draft');

    await clip('old').click();
    near(await time(),8);
    assert.equal(await el('range-mode').inputValue(), 'duration');
    assert.equal(await el('range-end-label').innerText(), '消失');
    const legacy = (await item()).timing;
    await click('nudge-later');
    assert.deepEqual((await item()).timing,{...legacy,manual_start_sec:8.45});
    await clip('m').click();
    const manual = (await item()).timing;
    await click('nudge-later');
    assert.deepEqual((await item()).timing,{...manual,manual_start_sec:1.3,manual_end_sec:1.95});
    await drag(el('wave-track'),.21,.29);
    const draft = await range();
    near(draft.start,2.52,.05);
    near(draft.end,3.48,.05);
    const draftWrites = await writes();
    await click('range-audition');
    await page.waitForFunction(() => AnnotationTimeline.currentTime() > 2.65);
    await click('range-audition');
    assert.deepEqual(await range(),draft);
    await page.evaluate(() => { ANNOTATIONS_WS.page.narration_cues = []; AnnotationTimeline.render(); });
    assert.ok(await el('cue-track').isHidden());
    assert.equal(await el('cue-next').isDisabled(),true);
    await drag(el('time-ruler'),.05,.1);
    near(await time(),1.2,.05);
    assert.deepEqual(await range(),draft);
    assert.equal(await writes(),draftWrites);

    // Drawing across clips: production event handlers, an actual audio clock,
    // and the same local-id remap used by a successful autosave.
    await page.evaluate(() => selectAnnotationItem(null));
    await drag(el('time-ruler'),.16,.44);
    const firstAt = await time();
    near(firstAt,5.28,.04);
    await click('btn-freehand');
    await drag(el('canvas-image'),.20,.43);
    assert.equal((await item()).timing.manual_start_sec,firstAt);
    await page.evaluate(() => {
      remapAnnotationLocalOps([saved.at(-1)], [{...annotationSelectedItem(), annotation_id:'pen_a'}]);
      renderAnnotationItems();
    });
    const activeGroup = () => page.evaluate(() => ANNOTATIONS_ED.groupId);
    const pens = () => page.evaluate(() => ANNOTATIONS_WS.page.items.filter(i => i.target.path_strokes?.length));
    assert.equal(await activeGroup(),'pen_a');
    const beforeSeek = await writes();
    await drag(el('time-ruler'),.44,.81,true);
    near(await time(),firstAt);
    await click('range-audition');
    await page.waitForFunction(() => AnnotationTimeline.currentTime() < 5.20);
    await click('range-audition');
    await page.locator('.annotation-review-row[data-annotation-id="pen_a"]').click();
    assert.equal(await writes(),beforeSeek);
    assert.equal(await activeGroup(),'pen_a');
    await click('nudge-later');
    near((await range()).start,firstAt + .1);
    await click('nudge-earlier');
    await drag(el('time-ruler'),.44,.46);
    await drag(el('canvas-image'),.24,.41);
    const firstPen = await item();
    assert.equal(firstPen.annotation_id,'pen_a');
    assert.equal(firstPen.target.path_strokes.length,2);
    assert.equal(firstPen.timing.manual_start_sec,firstAt);

    const beforeSplit = await writes();
    await drag(el('time-ruler'),.46,.81);
    const secondAt = await time();
    near(secondAt,9.72,.04);
    assert.equal(await activeGroup(),null);
    assert.equal(await range(),null);
    assert.match(await el('range-hint').innerText(),/下一笔从播放头/);
    assert.equal(await el('range-start').getAttribute('placeholder'),secondAt.toFixed(2));
    assert.equal(await el('range-end').getAttribute('placeholder'),(secondAt+.6).toFixed(2));
    assert.equal(await writes(),beforeSplit);
    await drag(el('canvas-image'),.555,.785);
    const afterSplit = await pens();
    assert.equal(afterSplit.length,2);
    assert.deepEqual(afterSplit[0],firstPen);
    assert.equal(afterSplit[1].timing.manual_start_sec,secondAt);
    assert.equal(afterSplit[1].target.path_strokes.length,1);
    await click('btn-undo');
    assert.deepEqual(await pens(),[firstPen]);
    await click('btn-redo');
    assert.deepEqual((await pens()).map(i => i.timing.manual_start_sec),[firstAt,secondAt]);

    // Scrubbing in the middle of a redraw must not apply or discard its ink.
    await clip('pen_a').click();
    await click('range-redraw');
    await drag(el('canvas-image'),.35,.65);
    await drag(el('time-ruler'),.44,.81);
    assert.equal(await page.evaluate(() => ANNOTATIONS_ED.repair?.annotationId),'pen_a');
    assert.equal(await page.evaluate(() => ANNOTATIONS_ED.freehandStrokes.length),1);
    await page.keyboard.press('Escape');
    assert.deepEqual((await pens())[0],firstPen);

    // An untouched default, unlike a manually selected range, follows a new seek.
    await click('range-new');
    await drag(el('time-ruler'),.45,.955);
    const lateAt = await time();
    await drag(el('canvas-image'),.12,.24);
    near((await range()).start,lateAt);
    assert.ok((await range()).end < lateAt + .6);
    await el('time-ruler').press('End');
    const lateCount = (await pens()).length;
    await drag(el('canvas-image'),.24,.36);
    assert.equal((await pens()).length,lateCount);
    near(await time(),12);
    assert.match(await el('range-hint').innerText(),/离页尾太近/);

    for (const width of [1024,390]) {
      await page.setViewportSize({width,height:820});
      await click('zoom-in');
      assert.ok(await el('track-scroll').evaluate(n => n.scrollWidth > n.clientWidth));
      assert.ok(await el('range').evaluate(n => n.scrollWidth <= n.clientWidth + 1));
      await click('zoom-fit');
    }
    await page.evaluate(() => { ANNOTATIONS_WS.page.clockStale = true; AnnotationTimeline.render(); });
    assert.equal(await el('range-play').isDisabled(),true);
    assert.equal(await page.evaluate(() => AnnotationTimeline.ready()),false);
    assert.match(await el('range-hint').innerText(), /重新打开本页/);
    await page.evaluate(() => AnnotationTimeline.dispose());
    assert.deepEqual(errors,[]);
    console.log('annotation timeline Chromium checks passed');
  } finally { await browser.close(); }
}
main().catch(err => {console.error(err); process.exitCode = 1;});
