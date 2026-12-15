// Live DOM contract: use the same controls a person sees, not injected modal markup.
// No API, account or model can be touched: all network requests are intercepted.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const root = path.resolve(process.env.PPT_STUDIO_TEST_STATIC || path.join(__dirname, '..', 'static'));
const keyNames = ['article_generation', 'storyboard', 'visualization', 'image_generation',
  'ai_mask', 'narration_annotation', 'annotation_planning'];
const promptData = Object.fromEntries(keyNames.map(key => [key, {system_content: '示例：' + key}]));
// A package can bind different models to script and visualization. The compact
// model picker cannot represent that distinction; a prompt edit must preserve it.
const otherSettings = {
  model_bindings: {
    storyboard: {connection_id:'script-model', revision:2},
    visualization: {connection_id:'visual-model', revision:3},
    narration_annotation: {connection_id:'annotation-model', revision:4},
  },
  tts: {connection:{connection_id:'voice-model', revision:1}, voice_id:'sample'},
  subtitle: {enabled:false, style:{font_size:42}},
  automation: {manual_pause_steps:['mask','tts','annotation']},
};
const oldEntries = ['step1-btn-system-content','step2-btn-script-prompt','step2-btn-visual-prompt',
  'step3-btn-prompt-settings','step6-btn-ai-prompt'];
const account = {id:'default', name:'本地测试'};
const packName = '课堂配置';
const picture = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=', 'base64');
async function fixture(page, project, writes) {
  const pack = {id:'fixture-pack', name:packName, latest_version:1, versions:[{version:1, payload:{...otherSettings, prompts:promptData}}]};
  const other = {id:'other-pack',name:'非当前配置',latest_version:1};
  const slides = [{slide_id:'slide_001', revision:1}];
  const beats = [{beat_id:'b1',spoken_text:'示例旁白'}];
  const wave = Buffer.alloc(6 * 16000 + 44);
  wave.write('RIFF'); wave.writeUInt32LE(wave.length - 8, 4); wave.write('WAVEfmt ', 8);
  wave.writeUInt32LE(16, 16); wave.writeUInt16LE(1, 20); wave.writeUInt16LE(1, 22);
  wave.writeUInt32LE(8000, 24); wave.writeUInt32LE(16000, 28);
  wave.writeUInt16LE(2, 32); wave.writeUInt16LE(16, 34);
  wave.write('data', 36); wave.writeUInt32LE(wave.length - 44, 40);
  await page.route('**/*', route => {
    const req = route.request();
    const { hostname, pathname } = new URL(req.url());
    if (hostname !== 'studio.test') return route.abort();
    if (!pathname.startsWith('/api/')) {
      const file = path.resolve(root, pathname.slice(1));
      return file.startsWith(root + path.sep) && fs.existsSync(file) ? route.fulfill({path:file}) : route.abort();
    }
    const respond = payload => route.fulfill({json:{success:true,...payload}});
    if (req.method() !== 'GET') writes.push([req.method(), pathname]);
    if (pathname === '/api/accounts/current') return respond({account});
    if (pathname === '/api/accounts') return respond({accounts:[account]});
    if (pathname === '/api/courses/tree') return respond({courses:[],standalone_projects:[project]});
    if (pathname === '/api/projects/fixture') return respond(project);
    if (pathname === '/api/creation-configs') return respond({packages:[pack,other]});
    if (pathname === '/api/creation-configs/fixture-pack') {
      if (req.method() === 'PUT') pack.versions[0].payload = req.postDataJSON().payload;
      return respond({package:pack});
    }
    if (pathname.endsWith('/settings/ai-mask')) return respond({
      settings:{},prompts:{methodology:'识别版面',output_structure:'{}'},
    });
    if (pathname.endsWith('/runtime/diagnostics')) return respond({annotation_runtime:{version:'annotation_batch_bcd_v1',ready:true}});
    if (pathname.endsWith('/audio')) {
      const range = req.headers().range, start = Number(range?.match(/bytes=(\d+)-/)?.[1] || 0);
      const headers = {'accept-ranges': 'bytes'};
      if (range) headers['content-range'] = `bytes ${start}-${wave.length - 1}/${wave.length}`;
      return route.fulfill({status: range ? 206 : 200, body: wave.subarray(start), contentType: 'audio/wav', headers});
    }
    if (pathname.endsWith('/annotations')) return respond({
      slides,settings:{revision:1,enabled:true},readiness:{can_render:true,skipped_ai_drafts:0},
    });
    if (pathname.endsWith('/text-layout')) return respond({layout_revision:1,candidates:[]});
    if (pathname.endsWith('/annotations/slides/slide_001')) return respond({
      revision:1,image:{hash:'fixture-hash'},narration:{beats},mask_groups:[],items:[{
        annotation_id:'a1',status:{content:'confirmed',spatial:'valid',temporal:'manual'},
        target:{kind:'text',quote:'示例旁白',polygons:[[[1,1],[81,1],[81,20],[1,20]]]},
        timing:{trigger_mode:'manual',manual_start_sec:0.25,manual_end_sec:1,hold_mode:'slide_end',time_reference:'audio'},
        anchor:{quote:'示例旁白',beat_id:'b1',range:[0,4]},style:{type:'ellipse',width:5,color:'#d9480f',padding:0},
      }],
      audio_start_sec:0,audio_content_duration_sec:6,slide_duration_sec:6,
      narration_cues:[{start_sec:0,end_sec:1.8,text:'示例旁白',beat_id:'b1',words:[]}],
    });
    if (pathname.endsWith('/annotations/jobs')) return respond({job_id:'preview'});
    if (pathname.endsWith('/annotations/jobs/preview')) return respond({status:'succeeded',result:{
      revision:1,skipped_ai_drafts:0,scene:{canvas:{width:1920,height:1080,background:'#fff'},layers:[]},
      timeline:{canvas:[1920,1080],fps:30,slide_duration_sec:6,events:[]},
      audio_timeline:{audio_start_sec:0,audio_content_duration_sec:6,segments:[]},animation_timeline:{},audio_url:'/api/projects/fixture/slides/slide_001/audio',
    }});
    if (pathname.endsWith('/steps/7/audio-status')) return respond({complete:true,audio_confirmed:true});
    if (pathname.endsWith('/default-payload')) return respond({payload:{prompts:promptData}});
    if (pathname === '/api/model-connections') return respond({
      connections:[{id:'local-test',name:'测试模型',kind:'text',revision:{endpoint:'https://studio.test',model:'fixture'}}],
    });
    if (pathname === '/api/model-connections/local-test/test') return respond({kind:'text',message:'测试成功',text:'你好',elapsed_sec:0.01});
    if (pathname.endsWith('/one-click-generate/status')) return respond({status:'idle',stages:[]});
    if (pathname.endsWith('/steps/1/result')) return respond({article_generation:{editable:true,system_content:'示例文章'}});
    if (pathname.endsWith('/steps/2/prompts')) return respond({prompts:{script_system:'演讲稿示例',visual_system:'可视化示例'}});
    if (pathname.endsWith('/steps/2/result')) return respond({contract:{slides:[{
      slide_id:'slide_001', main_title:'课程背景', narration_beats:[{id:'b1',spoken_text:'示例旁白'}],
    }]}});
    if (pathname.endsWith('/steps/3/images')) return respond({images:[{
      slide_id:'slide_001',exists:true,url:'/api/projects/fixture/slides/slide_001/image',
      provenance:{valid:false,reason:'contract_hash_changed'},
    }]});
    if (pathname.endsWith('/steps/3/prompts')) return respond({prompts:[{slide_id:'slide_001',title:'课程背景',prompt:'原图内容'}]});
    if (pathname.endsWith('/change-preview')) return respond({version:'v1',review_title:'课程背景',review_text:['示例文字']});
    if (pathname.endsWith('/recovery')) return respond({items:[],current_image_sha256:'old',original:{width:12,height:12,extension:'png'}});
    if (pathname.endsWith('/image')) return route.fulfill({body:picture,contentType:'image/png'});
    if (pathname.endsWith('/ip-characters')) return respond({data:{enabled:false,characters:[]}});
    if (pathname.endsWith('/reference-images')) return respond({references:{images:[]}});
    if (pathname.endsWith('/image-style')) return respond({style:{system_content:'示例风格'},references:{images:[]}});
    if (pathname.endsWith('/storyboard-background')) return respond({background:{mode:'solid',solid_color:'#ABCDEF'}});
    if (pathname.endsWith('/steps/5/result')) return respond({manifest:{slides:[{slide_id:'slide_001',groups:[
      {id:'g1',narration_beat_id:'b1',spoken_text:'示例旁白',visible_text:'示例文字',box:{x:5,y:5,w:20,h:20}},
    ]}]},manifest_sha256:'fixture-rev'});
    if (pathname.endsWith('/subtitle-settings')) return respond({fonts:[]});
    return respond({settings:{},projects:[],items:[],credentials:[],templates:[],prompts:{system_content:'示例',output_example:'{}'}});
  });
}

// Measure the rendered UI: checking for a class in the HTML misses overrides,
// clipped controls, dynamically-created dialogs and native <dialog> top layers.
function inspectFrame(panel) {
  const failures = [];
  const check = (ok, reason) => { if (!ok) failures.push(reason); };
  const visible = el => el && el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  const style = el => getComputedStyle(el);
  const box = panel.getBoundingClientRect();
  const reachable = el => {
    const r = el.getBoundingClientRect();
    const point = document.elementFromPoint(r.x+r.width/2, r.y+r.height/2);
    return el.contains(point) && r.x >= box.x-1 && r.y >= box.y-1 && r.right <= box.right+1 && r.bottom <= box.bottom+1;
  };
  const header = panel.querySelector('[data-dialog-header]');
  const body = panel.querySelector('[data-dialog-body]');
  const footer = panel.querySelector('[data-dialog-footer]');
  const expected = innerWidth <= 600 ? '12px 16px' : '16px 24px';
  check(box.left >= -1 && box.top >= -1 && box.right <= innerWidth+1 && box.bottom <= innerHeight+1, 'outside viewport');
  check(panel.scrollWidth <= panel.clientWidth+1, 'panel overflows horizontally');
  check(panel.contains(document.activeElement), 'focus outside dialog');
  check(style(panel).borderRadius === '20px', 'wrong panel radius');
  check(visible(header) && visible(body), 'missing header or body');
  if (!header || !body) return failures;
  for (const el of [header, body, footer].filter(Boolean)) {
    check(style(el).padding === expected, el.className+' padding '+style(el).padding);
    check(el.scrollWidth <= el.clientWidth+1, el.className+' overflows horizontally');
  }
  const title = header.querySelector('h2,h3');
  check(visible(title) &&
    style(title).fontSize === '20px' && style(title).fontWeight === '600' && style(title).lineHeight === '28px', 'title typography');
  const close = header.querySelector('button[aria-label^="关闭"]');
  check(visible(close) && reachable(close) && close.offsetWidth === 36 && close.offsetHeight === 36 &&
    style(close).borderRadius === '12px', 'close control');
  if (footer) {
    const buttons = [...footer.querySelectorAll('button')].filter(visible);
    check(buttons.length, 'empty footer');
    for (const button of buttons) {
      const primary = button.matches('.primary,.success,.style-ref-primary,#btn-confirm-yes') && !button.matches('.danger');
      const label = button.id || button.innerText.trim();
      check(button.offsetHeight === 32 && style(button).borderRadius === (primary ? '999px' : '12px'), label+' size');
      check(reachable(button), label+' clipped or occluded');
    }
  }
  // Do not count user-triggered examples, validation, scope or security warnings as filler.
  const prose = ['.step3-help-copy','.style-ref-product-note','.style-reverse-help',
    '.creation-config-style-body .config-editor-note','.ai-mask-modal-scroll > .config-editor-note',
    '.step2-import-body > .config-editor-note','.storyboard-bg-help','.subtitle-settings-header p'];
  for (const el of panel.querySelectorAll(prose.join(','))) {
    check(!visible(el) || !el.innerText.trim(), 'unrequested help: '+el.innerText.trim().slice(0,40));
  }
  return failures;
}

// A closed editor may still have a request in flight. Its response cannot
// enable Save or replace the fields while the next editor is still loading.
async function verifyBoundReopen(page) {
  const url = 'http://studio.test/api/creation-configs/fixture-pack';
  const body = page.locator('#creation-config-management-body');
  const save = page.locator('#btn-create-creation-config');
  const name = page.locator('#creation-config-package-name');
  const releases = [], requests = [];
  await page.route(url, async route => {
    const index = requests.push(route.request()) - 1;
    await new Promise(resolve => { releases[index] = resolve; });
    if (index) return route.fallback();
    await route.fulfill({json:{success:true,package:{
      id:'fixture-pack', name:'过期配置', latest_version:1, versions:[{version:1,payload:{prompts:promptData}}],
    }}});
  });
  try {
    for (const index of [0,1]) {
      await Promise.all([page.waitForRequest(url), page.locator('#btn-open-creation-config-management').click()]);
      assert(await body.evaluate(el => el.inert));
      assert(await save.isDisabled());
      if (index === 0) {
        await page.keyboard.press('Escape');
        await page.locator('#modal-creation-config-management').waitFor({state:'hidden'});
        assert(!await body.evaluate(el => el.inert));
      }
    }
    releases[0]();
    await (await requests[0].response()).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert(await body.evaluate(el => el.inert));
    assert(await save.isDisabled());
    assert.notEqual(await name.inputValue(), '过期配置');
    releases[1]();
    await page.locator('#btn-create-creation-config:enabled').waitFor();
    assert.equal(await name.inputValue(), packName);
    assert(!await body.evaluate(el => el.inert));
  } finally {
    releases.forEach(release => release());
    await page.unroute(url);
  }
}

async function verify(browser, width, height) {
  const page = await browser.newPage({viewport:{width,height},reducedMotion:'reduce'});
  const errors = [], writes = [], audited = new Set();
  const project = {id:'fixture',name:'课堂测试项目',ai_mode:'auto', current_step:2, presentation_mode:'reveal',
    step_status: Object.fromEntries(Array.from({length:10}, (_,i) => [String(i+1),'completed']))};
  page.setDefaultTimeout(8000);
  page.on('pageerror', e => errors.push(e.message));
  await fixture(page,project,writes);
  const home = () => page.goto('http://studio.test/index.html');
  const click = selector => page.locator(selector).first().click();
  async function openStep(number, mode='auto') {
    project.current_step = number;
    project.ai_mode = mode;
    await home();
    await click('.stitch-video-card h3');
    await page.locator('#page-workspace:not([inert]) #step-panel-' + number).waitFor();
    assert.equal(await page.locator(oldEntries.map(id => '#'+id).join(',')).count(), 0);
    assert.equal(await page.locator('#page-workspace button').filter({hasText:/^(内容创作|演讲稿|可视化|生图|AI 标注)\s*Prompt$/i}).count(), 0);
  }
  async function sample(id, trigger, options={}) {
    if (trigger) await click(trigger);
    const shell = page.locator(options.path || '#' + id).first();
    await shell.waitFor();
    if (options.ready) await page.locator(options.ready).first().waitFor();
    const panel = shell.locator('xpath=self::dialog | ./div[contains(@class,"modal-content")]');
    await panel.waitFor();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const findings = await panel.evaluate(inspectFrame);
    audited.add(id);
    errors.push(...findings.map(issue => id+': '+issue));
    if (process.env.PPT_UI_AUDIT_SHOTS) {
      await page.screenshot({path:path.join(process.env.PPT_UI_AUDIT_SHOTS,id+'-'+width+'.png')});
    }
    if (options.inspect) await options.inspect(panel);
    if (options.stay) return;
    await page.keyboard.press('Escape');
    await shell.waitFor({state:'hidden'});
  }
  try {
    await home();
    assert(!await page.locator('#btn-open-settings').isVisible());
    await sample('modal-create','.stitch-new-video-card');
    await page.locator('.stitch-video-card').hover();
    await click('.stitch-video-more');
    await sample('modal-edit-project','[data-action="edit-project"]');
    await sample('account-create-dialog','#btn-create-account',{
      inspect: async panel => {
        await panel.locator('[data-account-submit]').click();
        await panel.locator('.field-error').waitFor();
      },
    });
    await sample('agent-token-dialog','#btn-open-agent',{
      inspect:async panel => assert.match(await panel.innerText(),/可信|保密|妥善|公开/),
    });
    await sample('modal-confirm','#btn-config-export',{
      inspect: async panel => assert.match(await panel.innerText(),/密钥/),
    });
    await sample('modal-model-management','#btn-open-model-management',{stay:true});
    await click('.model-library-card [aria-label="编辑"]');
    await sample('modal-model-output-test','.model-test-action',{ready:'.model-test-output pre'});
    await page.keyboard.press('Escape');
    await sample('modal-creation-config-management','#btn-open-creation-config-management',{stay:true});
    await sample('text-dialog','.creation-config-package-card [aria-label="复制"]',{
      path:'.modal-overlay:has(h3:text-is("复制创作配置包"))',
    });
    await click('#creation-config-tab-visual');
    await sample('modal-creation-config-style','#btn-creation-config-create-style');
    await click('.creation-config-package-card [aria-label="编辑"]');
    await page.locator('.home-package-edit-by-name[aria-pressed="true"]').waitFor();
    const expectedPayload = structuredClone({...otherSettings, prompts:promptData});
    await page.locator('#creation-config-package-name').fill('仅改名称');
    const [renamed] = await Promise.all([
      page.waitForRequest(req => req.method() === 'PUT' && req.url().endsWith('/creation-configs/fixture-pack')),
      click('#btn-create-creation-config'),
    ]);
    assert.deepEqual(renamed.postDataJSON().payload, expectedPayload, 'Renaming must not merge distinct text models or reset overrides.');
    await page.locator('#btn-create-creation-config:enabled').waitFor();
    await click('#creation-config-tab-prompts');
    assert(!await page.locator('#creation-config-legacy-prompts').isVisible());
    for (const key of ['image_generation', ...keyNames.filter(k => k !== 'image_generation')]) {
      const field = page.locator('#creation-config-prompt-'+key+'-system-content');
      const toggle = field.locator('xpath=ancestor::section[1]').locator('.home-prompt-expand');
      await toggle.click();
      await field.waitFor();
      assert.equal(await field.inputValue(), '示例：'+key);
      await field.fill('教学案例：'+key);
      await toggle.click();
      expectedPayload.prompts[key].system_content = '教学案例：'+key;
      const draft = await page.locator('#creation-config-package-payload').inputValue();
      assert.deepEqual(JSON.parse(draft), expectedPayload, 'Only the edited prompt may change: '+key);
    }
    const [saved] = await Promise.all([
      page.waitForRequest(req => req.method() === 'PUT' && req.url().endsWith('/creation-configs/fixture-pack')),
      click('#btn-create-creation-config'),
    ]);
    assert.deepEqual(saved.postDataJSON().payload, expectedPayload, 'Saving prompts must not rebind models or rewrite other settings.');
    await page.locator('#btn-create-creation-config:enabled').waitFor();
    await page.keyboard.press('Escape');
    await page.locator('#modal-creation-config-management').waitFor({state:'hidden'});

    // Old projects keep their applicable editors, nested under configuration only.
    await openStep(1);
    await click('#btn-open-creation-config-management');
    await click('#creation-config-tab-prompts');
    await click('#creation-config-legacy-prompts > summary');
    for (const [key,id,field] of [
      ['article_generation','modal-article-system-content','#article-generation-system-content:not([readonly])'],
      ['storyboard','modal-storyboard-rules','#step2-script-system-prompt'],
      ['visualization','modal-storyboard-rules','#step2-visual-system-prompt'],
      ['image_generation','modal-step3-prompt-settings','#step3-image-system-prompt'],
      ['narration_annotation','modal-step6-ai-prompt','#step6-ai-system-prompt'],
      ['ai_mask','modal-ai-mask-settings','#ai-mask-methodology'],
    ]) {
      const opener = '#creation-config-legacy-'+key;
      await sample('legacy-'+key,opener,{path:'#'+id, ready:field, inspect:async panel => {
        assert((await panel.locator(field).inputValue()).length, key+' has no editable content');
        if (key === 'image_generation') {
          await sample('modal-prompt-io-help','#modal-step3-prompt-settings [data-prompt-help]');
        }
        if (key === 'ai_mask') assert.equal(await panel.locator('.ai-mask-setting-input:visible').count(),0);
      }});
      assert(await page.locator(opener).evaluate(node => document.activeElement === node), key+' focus not restored');
    }
    await page.keyboard.press('Escape');
    await page.locator('#modal-creation-config-management').waitFor({state:'hidden'});

    // Partial packages only expose the modules that still use fallback settings.
    project.creation_config = {package_id:'fixture-pack',version:1};
    project.legacy_prompt_modules = ['image_generation'];
    await openStep(3);
    await click('#btn-open-creation-config-management');
    await click('#creation-config-legacy-prompts > summary');
    assert.deepEqual(await page.locator('#creation-config-legacy-prompts button:visible')
      .evaluateAll(nodes => nodes.map(node => node.id)), ['creation-config-legacy-image_generation']);
    await page.keyboard.press('Escape');
    await page.locator('#modal-creation-config-management').waitFor({state:'hidden'});

    // Fully bound projects have no project/global prompt editors.
    project.legacy_prompt_modules = [];
    await openStep(2);
    if (width === 1366) await verifyBoundReopen(page);
    else await click('#btn-open-creation-config-management');
    await page.locator('#creation-config-management-body:not([inert]) .home-package-edit-by-name[aria-pressed="true"]').waitFor();
    assert.equal(await page.locator('#creation-config-tab-prompts').getAttribute('aria-selected'), 'true');
    assert.equal(await page.locator('#creation-config-package-name').inputValue(), packName);
    assert(!await page.locator('#creation-config-legacy-prompts').isVisible());
    for (const key of keyNames) {
      assert.equal(await page.locator('#creation-config-prompt-'+key+'-system-content').inputValue(), '教学案例：'+key);
    }
    await page.keyboard.press('Escape');
    await page.locator('#modal-creation-config-management').waitFor({state:'hidden'});
    await sample('storyboard-settings-modal','#step2-btn-settings');
    await sample('modal-step2-generate','#step2-btn-generate-script',{
      inspect: async panel => panel.locator('#step2-generation-requirement').fill('内容分成三个部分'),
    });
    await sample('modal-one-click-generate','#btn-one-click-generate');
    await openStep(2,'manual');
    await sample('modal-step2-batch-import','#step2-btn-batch-import');
    await openStep(3);
    await sample('modal-step3-ai','.step3-ai-action',{
      inspect: async panel => panel.locator('#step3-prompt-additions').fill('本页加大字号'),
    });
    await sample('step3-image-history','.step3-history-action');
    await sample('step3-reconfirm','.step3-review-action',{
      ready:'#step3-reconfirm [data-confirm]:enabled',
    });
    // Escape hides a native dialog before its close event releases the image
    // write lock. Direct setInputFiles() bypasses the disabled file control.
    const uploadLabel = page.locator('#step3-batch-upload-label[aria-disabled="false"]:has(#step3-batch-upload:enabled)');
    const [chooser] = await Promise.all([page.waitForEvent('filechooser'), uploadLabel.click()]);
    await chooser.setFiles({name:'1.png',mimeType:'image/png',buffer:picture});
    await sample('step3-upload-review',null,{inspect:async panel => {
      const row = panel.locator('.step3-review-row');
      assert.equal(await row.locator('select').inputValue(), '1');
      await row.locator('img').first().evaluate(image => image.decode());
      const submit = panel.locator('[data-confirm]');
      assert(await submit.isDisabled(), 'Replacing an existing image requires explicit consent.');
      await panel.locator('#step3-allow-overwrite').check();
      assert(await submit.isEnabled(), 'Confirm upload must enable after consent.');
    }});
    await uploadLabel.waitFor();
    await sample('modal-ip-character','#step3-btn-ip-character',{ready:'#ip-character-btn-add:enabled'});
    await sample('modal-storyboard-background','#step3-btn-background-settings',{ready:'#btn-storyboard-bg-save:enabled'});
    await sample('modal-style-reference-manager','#step3-btn-image-style-panel',{stay:true,ready:'#btn-style-panel-reference-prompt:enabled'});
    await sample('modal-style-reference-generation-prompt','#btn-style-panel-reference-prompt');
    await click('[data-style-tab="reverse"]');
    await sample('modal-style-reverse-prompt','#btn-style-panel-reverse-prompt');
    await page.keyboard.press('Escape');
    await openStep(5);
    await sample('modal-animation-settings','#step5-btn-animation-settings');
    await sample('modal-subtitle-settings','#step5-btn-subtitle-settings');
    await sample('modal-ai-mask-settings','#step5-btn-ai-mask-settings',{
      ready:'#ai-mask-param-white_threshold',
      inspect:async panel => assert.equal(await panel.locator('.ai-mask-prompt-block:visible').count(),0),
    });
    project.audio_confirmed = true;
    await openStep(10,'manual');
    await page.locator('#annotation-btn-preview:enabled').waitFor();
    await sample('annotation-sync-preview','#annotation-btn-preview',{ready:'#annotation-video-empty'});
    assert.deepEqual(writes, [
      ['POST','/api/model-connections/local-test/test'],
      ['PUT','/api/creation-configs/fixture-pack'],
      ['PUT','/api/creation-configs/fixture-pack'],
      ['POST','/api/projects/fixture/annotations/jobs'],
    ], 'Only explicit model-test, package-save and preview actions may write.');
    assert.deepEqual(errors, [], width+'×'+height+': '+errors.join(' | '));
    console.log('Chromium: '+audited.size+' dialog states at '+width+'×'+height+'; 7 prompt modules and compatibility path.');
  } finally {
    await page.close();
  }
}
(async function run(){
  const browser = await chromium.launch({executablePath:process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath()});
  try {
    for (const [w,h] of [[1366,768],[1024,650],[390,844]]) await verify(browser,w,h);
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
