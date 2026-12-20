// End-to-end Step 6 interaction with the shipped shell and deterministic local
// fixtures. This never contacts a real provider, account, or production server.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const staticRoot = path.resolve(__dirname, '..', 'static');
const title = '测试课程·报名与缴费';
const project = {
  id:'fixture', name:title, ai_mode:'manual', current_step:10, audio_confirmed:true,
  step_status:Object.fromEntries(Array.from({length:10}, (_,i) => [String(i+1), 'completed'])),
};
const ids = ['s1','s2','s3'];
const slideText = ['报名时间','缴费截止','材料要求'];
const wave = Buffer.alloc(6 * 16000 + 44);
wave.write('RIFF'); wave.writeUInt32LE(wave.length - 8, 4); wave.write('WAVEfmt ', 8);
wave.writeUInt32LE(16, 16); wave.writeUInt16LE(1, 20); wave.writeUInt16LE(1, 22);
wave.writeUInt32LE(8000, 24); wave.writeUInt32LE(16000, 28);
wave.writeUInt16LE(2, 32); wave.writeUInt16LE(16, 34);
wave.write('data', 36); wave.writeUInt32LE(wave.length - 44, 40);

function mark(id, quote, start, source='ai', review=false) {
  return {annotation_id:id, target:{kind:'text', quote, polygons:[[[160,200],[580,200],[580,330],[160,330]]]},
    anchor:{beat_id:'b1', quote, range:[0,4]},
    protection:{source}, style:{type:'ellipse',color:'#d9480f',width:5,padding:0},
    status:{content:'draft',spatial:review?'needs_review':'valid',temporal:'manual'},
    timing:{trigger_mode:'manual',manual_start_sec:start,manual_end_sec:start+.7,hold_mode:'slide_end',time_reference:'audio'}};
}

function fixture() {
  const settings = {revision:1,enabled:true,decision:'none'};
  const data = new Map(ids.map((slideId,index) => {
    const text = slideText[index];
    return [slideId,{slide_id:slideId, revision:1, image:{hash:'img-'+slideId}, audio_hash:'voice-'+slideId,
      narration:{beats:[{beat_id:'b1',spoken_text:text}]}, audio_locator:{},
      narration_cues:[{start_sec:0,end_sec:5.8,text,beat_id:'b1',words:[]}],
      audio_start_sec:0, audio_content_duration_sec:6, slide_duration_sec:6, items:[]}];
  }));
  const writes = [], jobs = new Map(), calls = [];
  const config = {noSlides:false, runtimeOff:false, brokenPage:null, holdOCR:false, loseConfirm:false, breakSummary:false, keepSummaryHealthyOnLose:false, missingAudioSlide:null};
  const count= (p,key) => p.items.filter(item => key==='needs_review' ? item.status.content !== 'confirmed'
    && item.status.spatial === 'needs_review' : item.status.content === key).length;
  const summary = () => {
    const pages = config.noSlides ? [] : Array.from(data.values());
    const blocking = (settings.decision === 'no_annotations' ? [] : pages).flatMap(p => p.items.filter(item => item.status.content === 'draft').map(item =>
      ({slide_id:p.slide_id,annotation_id:item.annotation_id,reason:'unconfirmed'})));
    return {settings, slides:pages.map(p => ({slide_id:p.slide_id,revision:p.revision,
      counts:{draft:count(p,'draft'),needs_review:count(p,'needs_review'),total:p.items.length}})),
      readiness:{can_render:!blocking.length,blocking}};
  };
  async function handle(route) {
    const request = route.request(), {hostname,pathname} = new URL(request.url());
    if (hostname!=='studio.test') return route.abort();
    if (!pathname.startsWith('/api/')) {
      const file = path.resolve(staticRoot, pathname.slice(1));
      return file.startsWith(staticRoot+path.sep) && fs.existsSync(file) ? route.fulfill({path:file}) : route.abort();
    }
    const json = body => route.fulfill({json:body});
    const err = (code,detail) => route.fulfill({status:code,json:{detail}});
    const endpoint = pathname.replace('/api/projects/fixture','');
    if (!endpoint) return json(project);
    if (pathname === '/api/accounts/current') return json({account:{id:'default',name:'本地'}});
    if (pathname === '/api/accounts') return json({accounts:[{id:'default',name:'本地'}]});
    if (pathname === '/api/courses/tree') return json({courses:[],standalone_projects:[project]});
    if (pathname === '/api/runtime/diagnostics') return json({annotation_runtime:{
      version:'annotation_batch_bcd_v1',ready:!config.runtimeOff}});
    if (endpoint === '/steps/2/result') return json({success:true,contract:{slides:ids.map(slide_id=>({slide_id}))}});
    if (endpoint === '/steps/3/images') return json({success:true,images:ids.map(slide_id=>({slide_id,exists:true}))});
    if (endpoint === '/steps/6/result') return json({success:true,narration_sha256:'nar-1',beats:{slides:ids.map((slide_id,idx)=>({slide_id,beats:[{beat_id:'b1',spoken_text:slideText[idx],tts_text:slideText[idx]}]}))}});
    if (endpoint === '/steps/7/audio-status') return json({success:true,complete:true,audio_confirmed:true,slides:ids.map(slide_id=>({slide_id,complete:true,stale:false}))});
    if (endpoint === '/steps/8/render-status') return json({success:true,status:'idle',videos:[]});
    if (endpoint === '/steps/8/pptx-status') return json({success:true,ready:true,files:[]});
    if (endpoint === '/steps/8/subtitles-status') return json({success:true,ready:true});
    if (endpoint === '/videos') return json({success:true,videos:[]});
    if (endpoint === '/annotations') return config.breakSummary ? err(503,'汇总暂不可用') : json(summary());
    if (endpoint === '/annotations/settings') {
      const {expected_revision,enabled,decision}=request.postDataJSON();
      if (expected_revision !== settings.revision) return err(409,'设置已更新');
      Object.assign(settings,{enabled,decision,revision:settings.revision+1});
      return json(settings);
    }
    if (endpoint.endsWith('/text-layout')) return json({candidates:[]});
    if (endpoint === '/digital-human/config') return json({success:true,config:{enabled:false},slides:{},total_slides:3});
    const contents = endpoint.match(/^\/annotations\/slides\/(s\d)(?:\/(confirm))?$/);
    if (contents) {
      const id = contents[1], page = data.get(id);
      if (contents[2]) {
        const payload = request.postDataJSON();
        writes.push({id,payload});
        if (payload.expected_revision !== page.revision) return err(409,'页面已更新');
        page.items.forEach(item=>{item.status.content='confirmed';});
        page.revision++;
        if (config.loseConfirm) {
          config.loseConfirm=false;
          if (!config.keepSummaryHealthyOnLose) config.breakSummary=true;
          return err(503,'确认结果未送达');
        }
        return json({slide_id:id,revision:page.revision,confirmed:page.items.length,timeline_built:true});
      }
      if (config.brokenPage===id) return err(503,'页面暂不可用');
      return json(page);
    }
    if (endpoint === '/annotations/jobs') {
      const {operation,slide_ids}=request.postDataJSON();
      const jobId='job'+(jobs.size+1);
      calls.push([operation,slide_ids]);
      jobs.set(jobId,{id:jobId,operation,slide_ids});
      return json({job_id:jobId});
    }
    if (endpoint.startsWith('/annotations/jobs/')) {
      const job=jobs.get(endpoint.split('/').pop());
      if (!job) return err(404,'任务不存在');
      if (job.operation==='detect_text' && config.holdOCR) return json({status:'running',progress:60});
      if (job.result) return json(job.result);
      const slides=job.slide_ids.map(slide_id=>{
        if (job.operation==='plan') {
          const p=data.get(slide_id);
          const index = ids.indexOf(slide_id);
          p.items=[mark('auto-'+slide_id,slideText[index],index+1)];p.revision++;
        }
        return {slide_id,status:({detect_text:'detected',plan:'planned',align:'aligned'})[job.operation],
          added:job.operation==='plan'?1:0};
      });
      job.result={status:'succeeded',progress:100,result:{slides}};
      return json(job.result);
    }
    if (endpoint.endsWith('/image')) return route.fulfill({contentType:'image/svg+xml',body:
      '<svg xmlns="http://www.w3.org/2000/svg" width="1920" height="1080"><rect width="100%" height="100%" fill="#fff"/></svg>'});
    if (endpoint.endsWith('/audio')) {
      if (config.missingAudioSlide && endpoint.includes('/' + config.missingAudioSlide + '/')) return err(404,'音频不存在');
      const range=request.headers().range, start=Number(range?.match(/bytes=(\d+)-/)?.[1] || 0);
      const headers={'accept-ranges':'bytes'};
      if (range) headers['content-range']=`bytes ${start}-${wave.length-1}/${wave.length}`;
      return route.fulfill({status:range?206:200,body:wave.subarray(start),contentType:'audio/wav',headers});
    }
    return json({success:true,projects:[project],settings:{},accounts:[],packages:[]});
  }
  return {data,writes,calls,jobs,settings,config,handle};
}

async function run() {
  const browser = await chromium.launch({headless:true,
    executablePath:process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath(),
    args:['--disable-background-networking']});
  try {
    for (const test of [
      generationSurvivesLeaving, batchAndAtomicPage, keepPartialReview,
      unknownConfirmRequiresRefresh, unknownConfirmHealthySummaryStillShowsRefresh,
      explicitDecisionWhileDisabled, manualTabClearsContinueAndNarrowWideLayoutOrder,
      timelineMissingAudioUsesRepairHandoff, step8UpdatesOutputContentOnAnnotationDrift, unavailable,
    ]) {
      const page=await browser.newPage({viewport:{width:1366,height:768},locale:'zh-CN',reducedMotion:'reduce'});
      const errors=[];
      page.on('pageerror',error=>errors.push(error.message));
      page.setDefaultTimeout(7000);
      const f=fixture();await page.route('**/*',f.handle);
      const at=selector=>page.locator(selector).first();
      const mount=async()=>{await page.goto('http://studio.test/index.html');await page.getByText(title,{exact:true}).first().click();};
      await test(page,f,at,mount);
      assert.deepEqual(errors,[]);
      console.log('Annotation workbench:',test.name,'passed');
      await page.close();
    }
  } finally { await browser.close(); }
}

async function generationSurvivesLeaving(page,f,at,mount) {
  f.config.holdOCR=true;
  await mount();
  await at('#annotation-btn-ai-all:enabled').click();
  await at('#annotation-job-status').getByText(/文字识别进行中/).waitFor();
  assert.deepEqual(f.calls,[['detect_text',ids]]);
  await at('#step10-btn-next').click();
  await at('#step-panel-9').waitFor();
  await at('.step-item[data-step="10"]').click();
  await at('#annotation-workspace-body').waitFor();
  assert.equal(await at('#annotation-btn-ai-all').isDisabled(),true);
  f.config.holdOCR=false;
  await at('#annotation-job-status').getByText(/AI 勾画完成 3\/3 页/).waitFor();
  await at('#annotation-apply-ready:enabled').waitFor();
  assert.deepEqual(f.calls,[['detect_text',ids],['plan',ids],['align',ids]]);
}

async function batchAndAtomicPage(page,f,at,mount) {
  f.data.get('s1').items=[mark('a1',slideText[0],1)];
  f.data.get('s2').items=[mark('a2',slideText[1],2,'manual')];
  f.data.get('s3').items=[mark('a3',slideText[2],3,'ai',true)];
  await mount();
  await at('#annotation-apply-ready:enabled').click();
  await page.getByRole('button',{name:'批量应用',exact:true}).click();
  await at('#annotation-apply-summary [role=status]').getByText(/已应用 1 页.*保留手改 1 页.*待核对 1 页/).waitFor();
  assert.deepEqual(f.writes.map(x=>x.id),['s1']);
  assert.match(await at('#annotation-project-review').innerText(),/02/);
  f.config.brokenPage='s2';
  await at('#annotation-page-next').click();
  await at('#annotation-page-load-message').getByText(/第 2 页加载失败，当前仍在第 1 页/).waitFor();
  assert.match(await at('.annotation-page-tab[aria-current=page]').innerText(),/第 1 页/);
  assert.match(await at('#annotation-review-list').innerText(),/报名时间/);
  assert.match(await at('#annotation-canvas-image').getAttribute('src'),/s1\/image/);
  assert.match(await at('.annotation-time-clip').innerText(),/报名时间/);
  f.config.brokenPage=null;
  await at('#annotation-page-load-retry').click();
  await at('#annotation-review-list').getByText(/缴费截止/).waitFor();
  assert.match(await at('.annotation-page-tab[aria-current=page]').innerText(),/第 2 页/);
  assert.match(await at('#annotation-canvas-image').getAttribute('src'),/s2\/image/);
  assert.match(await at('.annotation-time-clip').innerText(),/缴费截止/);
  await at('#step10-btn-next').click();
  await at('#step-panel-9').waitFor();
  await at('.step-item[data-step="10"]').click();
  await at('#annotation-apply-summary [role=status]').getByText(/已应用 1 页.*保留手改 1 页/).waitFor();
  await at('.annotation-page-tab[aria-current=page][data-slide-id=s2]').waitFor();
  await at('#annotation-btn-confirm-page:enabled').click();
  await at('#annotation-apply-summary [role=status]').getByText(/上次批量：已应用 1 页.*待核对 1 页.*后续单页已应用 1 页/).waitFor();
  await at('#annotation-project-review button[aria-label^="打开第 3 页"]').click();
  await at('#annotation-review-accept').click();
  await at('#annotation-btn-confirm-page:enabled').click();
  await at('#annotation-apply-summary [role=status]').getByText(/上次批量：已应用 1 页 · 后续单页已应用 2 页/).waitFor();
  await at('#annotation-project-review').waitFor({state:'hidden'});
  assert.deepEqual(f.writes.map(x=>x.id),['s1','s2','s3']);
}

async function keepPartialReview(page,f,at,mount) {
  f.data.get('s1').items=[mark('a1','报名时间',1,'ai',true),mark('a2','材料准备',2,'ai',true)];
  await mount();
  await at('#annotation-review-pending').click();
  await at('#annotation-review-accept').click();
  await at('#annotation-review-pending').getByText('待核对 1').waitFor();
  await at('#annotation-page-next').click();
  await at('.annotation-page-tab[aria-current=page][data-slide-id=s2]').waitFor();
  await at('#annotation-page-prev').click();
  await at('#annotation-review-pending').getByText('待核对 1').waitFor();
  assert.match(await at('#annotation-review-list').innerText(),/已核对，待应用/);
  await at('#annotation-review-pending').click();
  await at('#annotation-review-accept').click();
  await at('#annotation-review-pending').getByText('待核对 0').waitFor();
  await at('#annotation-page-next').click();
  f.data.get('s1').items[0].style.width++;
  f.data.get('s1').revision++;
  await at('#annotation-page-prev').click();
  await at('#annotation-review-pending').getByText('待核对 1').waitFor();
  await at('#annotation-review-pending').click();
  await at('#annotation-review-accept').click();
  await at('#annotation-btn-confirm-page:enabled').click();
  await page.waitForFunction(()=>document.getElementById('annotation-result-count').textContent.includes('2/2'));
  assert.deepEqual(f.writes[0].payload.accepted_review,['a1','a2']);
  assert.equal(await at('#modal-confirm').isVisible(),false);
}

async function unknownConfirmRequiresRefresh(page,f,at,mount) {
  f.data.get('s1').items=[mark('a1',slideText[0],1)];
  f.data.get('s2').items=[mark('a2',slideText[1],2)];
  f.config.loseConfirm=true;
  await mount();
  await at('#annotation-apply-ready:enabled').click();
  await page.getByRole('button',{name:'批量应用',exact:true}).click();
  await at('#annotation-apply-summary [role=status]').getByText(/1 页结果未确认.*1 页尚未检查/).waitFor();
  await at('#annotation-apply-refresh:enabled').waitFor();
  assert.equal(await at('#annotation-apply-ready').isDisabled(),true,'do not offer another write on stale summary');
  assert.deepEqual(f.writes.map(x=>x.id),['s1']);
  f.config.breakSummary=false;
  await at('#annotation-apply-refresh').click();
  await at('#annotation-apply-ready:enabled').click();
  await page.getByRole('button',{name:'批量应用',exact:true}).click();
  await at('#annotation-apply-summary [role=status]').getByText(/已应用 1 页/).waitFor();
  assert.deepEqual(f.writes.map(x=>x.id),['s1','s2'],'never resubmit the confirmed page');
}

async function explicitDecisionWhileDisabled(page,f,at,mount) {
  f.settings.enabled=false;
  f.data.get('s1').items=[mark('a1',slideText[0],1)];
  await mount();
  await at('#annotation-btn-decision:enabled').click();
  await page.getByRole('button',{name:'不使用勾画',exact:true}).click();
  await at('#annotation-confirm-hint').getByText(/本项目不使用勾画，已有草稿已保留/).waitFor();
  assert.equal(f.settings.decision,'no_annotations');
  assert.equal(f.settings.enabled,false);
  assert.equal(f.data.get('s1').items[0].status.content,'draft');
  assert.equal(await at('#annotation-btn-decision').count(),0);
}

async function unavailable(page,f,at,mount) {
  f.config.noSlides=true;
  await mount();
  await at('#annotation-missing-reason').getByText(/还没有分镜/).waitFor();
  assert.equal(await at('#annotation-btn-ai-all').isDisabled(),true);
  f.config.noSlides=false;
  f.config.runtimeOff=true;
  await mount();
  await at('#annotation-missing-reason').getByText(/版本未就绪/).waitFor();
  assert.equal(await at('#annotation-btn-ai-all').isDisabled(),true);
  f.config.runtimeOff=false;
  await at('#annotation-btn-check-page').click();
  await at('#annotation-btn-ai-all:enabled').waitFor();
}

async function unknownConfirmHealthySummaryStillShowsRefresh(page,f,at,mount) {
  f.data.get('s1').items=[mark('a1',slideText[0],1)];
  f.data.get('s2').items=[mark('a2',slideText[1],2)];
  f.config.loseConfirm=true;
  f.config.keepSummaryHealthyOnLose=true;
  await mount();
  await at('#annotation-apply-ready:enabled').click();
  await page.getByRole('button',{name:'批量应用',exact:true}).click();
  await at('#annotation-apply-summary [role=status]').getByText(/请刷新核实结果/).waitFor();
  assert.equal(await at('#annotation-apply-refresh').isVisible(),true,'refresh button must remain visible while needsRefresh=true');
  await at('#annotation-apply-refresh').click();
  await page.waitForFunction(()=>!document.getElementById('annotation-apply-summary')?.textContent.includes('请刷新核实结果'));
  assert.equal(await at('#annotation-apply-refresh').isVisible(),false);
}

async function manualTabClearsContinueAndNarrowWideLayoutOrder(page,f,at,mount) {
  f.data.get('s1').items=[mark('a1',slideText[0],1,'ai',true)];
  f.data.get('s2').items=[mark('a2',slideText[1],2,'ai',true)];
  // T08a: start narrow (<720px), mount with #annotation-project-review created while narrow, then widen.
  await page.setViewportSize({width:680,height:768});
  await mount();
  await at('#annotation-project-review').waitFor();
  const narrowPlacement = await page.evaluate(() => {
    const pr = document.getElementById('annotation-project-review');
    const ins = document.getElementById('annotation-inspector');
    const main = document.querySelector('#annotation-workspace-body .annotation-main-column');
    return {prInMain: pr.parentElement === main, insInMain: ins.parentElement === main, prBeforeIns: pr.nextElementSibling === ins};
  });
  assert.deepEqual(narrowPlacement, {prInMain:true, insInMain:true, prBeforeIns:true});

  // Widen -> both cards must move into .annotation-review-column in order [project-review, inspector].
  await page.setViewportSize({width:1366,height:768});
  await page.waitForFunction(() => {
    const rail = document.querySelector('#annotation-workspace-body .annotation-review-column');
    const pr = document.getElementById('annotation-project-review');
    const ins = document.getElementById('annotation-inspector');
    return pr?.parentElement === rail && ins?.parentElement === rail && pr.nextElementSibling === ins;
  });

  // T08b: wide -> narrow -> wide must not flip their order either.
  await page.setViewportSize({width:680,height:768});
  await page.waitForFunction(() => document.getElementById('annotation-inspector')?.parentElement?.classList.contains('annotation-main-column'));
  await page.setViewportSize({width:1366,height:768});
  await page.waitForFunction(() => {
    const rail = document.querySelector('#annotation-workspace-body .annotation-review-column');
    const pr = document.getElementById('annotation-project-review');
    const ins = document.getElementById('annotation-inspector');
    return pr?.parentElement === rail && ins?.parentElement === rail && pr.nextElementSibling === ins;
  });

  // T07: opening via project-review sets continueReview; manually switching tabs clears it.
  await at('#annotation-project-review button[aria-label^="打开第 1 页"]').click();
  await at('#annotation-btn-confirm-page').getByText('请先逐处核对').waitFor();
  await at('.annotation-page-tab[data-slide-id="s2"]').click();
  await at('.annotation-page-tab[aria-current=page][data-slide-id="s2"]').waitFor();
  await at('.annotation-page-tab[data-slide-id="s1"]').click();
  await at('.annotation-page-tab[aria-current=page][data-slide-id="s1"]').waitFor();
  await at('#annotation-btn-confirm-page:enabled').waitFor();
  assert.equal(await at('#annotation-btn-confirm-page').textContent(), '应用本页批注');

  // T09: at 1024x650, wrapped action buttons inside .annotation-page-status must not be vertically clipped.
  await page.setViewportSize({width:1024,height:650});
  const clipReport = await page.evaluate(() => {
    renderAnnotationSaveStatus('invalid', '内容被拒绝：选区和讲稿时间存在冲突，需要重试或丢弃');
    ANNOTATIONS_WS.pageLoadFailure = {slideId:'s2', number:2, message:'第 2 页加载失败，当前仍在第 1 页。'};
    renderAnnotationPageLoadFailure();
    const host = document.querySelector('#step-panel-10 .annotation-page-status');
    const hostBox = host.getBoundingClientRect();
    const buttons = [...host.querySelectorAll('button')].filter(b => !b.hidden && b.getClientRects().length);
    return {
      count: buttons.length,
      clipped: buttons.filter(b => b.getBoundingClientRect().bottom > hostBox.bottom + 1).map(b => b.textContent),
    };
  });
  assert.ok(clipReport.count >= 3, 'expected retry, discard, and page-reload buttons');
  assert.deepEqual(clipReport.clipped, [], 'action buttons in .annotation-page-status must not be clipped');
}

async function timelineMissingAudioUsesRepairHandoff(page,f,at,mount) {
  f.config.missingAudioSlide = 's2';
  await mount();
  await at('.annotation-page-tab[data-slide-id="s2"]').click();
  await at('#annotation-range-goto-narration:visible').click();
  await at('#step-panel-6').waitFor();
  await at('#workspace-repair-return').waitFor();
  assert.match(await at('#workspace-repair-return').innerText(), /返回勾画标注/);
  const focusedSlide = await page.evaluate(() => document.activeElement?.dataset?.slideId || '');
  assert.equal(focusedSlide, 's2', 'must hand off and focus slide s2 in narration step');
}

async function step8UpdatesOutputContentOnAnnotationDrift(page,f,at,mount) {
  f.settings.enabled = false;
  f.settings.decision = 'no_annotations';
  await mount();
  await at('.step-item[data-step="8"]').click();
  await at('#step-panel-8').waitFor();
  await at('#step8-output-content').getByText(/不含勾画/).waitFor();
  // Background/another tab enables annotations before user clicks render.
  f.settings.enabled = true;
  f.settings.decision = 'none';
  f.settings.revision++;
  await at('#step8-btn-render:enabled').click();
  await at('#step8-render-feedback').getByText(/勾画状态已更新/).waitFor();
  await at('#step8-output-content').getByText(/仅使用已确认的勾画/).waitFor();
}
run().catch(error=>{console.error(error);process.exitCode=1;});
