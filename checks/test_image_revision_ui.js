const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
function scope() {
  const nodes = Object.fromEntries(['step3-btn-batch-generate','step3-btn-delete-all-images','step3-btn-download-all-images',
    'step3-btn-apply-candidate','step3-slide-id-label','step3-repair-only-region',
    'step3-btn-generate','step3-generate-label','step3-preview-label','step3-candidate-status',
    'step3-preview-box','step3-prompt-input','step3-prompt-additions','modal-step3-ai'].map(id=>[id,{id, disabled:false,style:{},value:'',classList:{toggle(){}}}]));
  nodes['step3-slide-id-label'].innerText='slide_001';
  nodes['step3-prompt-input'].value='main prompt';
  nodes['modal-step3-ai'].style.display='flex';
  const state = {currentProject:{id:'A'},currentStep:3,slides:[]};
  const ctx={state,clearTimeout,window:{},document:{querySelector:()=>null,getElementById:id=>nodes[id]||null},
    workspaceNavigationVersion:1, isCurrentWorkspaceProject:(p,v)=>p===state.currentProject.id && v===ctx.workspaceNavigationVersion,
    API:{},crypto:require('node:crypto').webcrypto,escHtml:s=>s, FormData:class{constructor(){this.data={};}append(k,v){this.data[k]=v;}},showToast(){},refreshCurrentProjectStatus:async()=>{},setDisabledReason:(btn,d)=>btn.disabled=d};
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/images.js'),'utf-8'),ctx);
  ctx.renderStep3Grid=()=>{};ctx.refreshStep3Images=async()=>{};ctx.closeStep3AIModal=()=>{};ctx.renderStep3EditorPreview=()=>{};
  return {ctx,nodes,js:code=>vm.runInContext(code,ctx)};
}
function twoSlots() {
  const env=scope();
  env.js("step3ImageOrder=[{slide_id:'slide_001',exists:true},{slide_id:'slide_002',exists:false}]");
  env.notices=[];
  env.ctx.showInlineNotice=message=>env.notices.push(message);
  return env;
}
function selection(...names) {
  return {value:names[0],files:names.map((name,i)=>({name,size:10,lastModified:names.length-i}))};
}
async function run() {
  {
    const {ctx}=scope();
    let posts=0;
    ctx.API.get=async url=>{
      assert.match(url,/\/A\//);
      ctx.workspaceNavigationVersion += 2; // A -> B -> A, same project ID but old session.
      return {version:'a-slot'};
    };
    ctx.API.post=async()=>{posts++;return {success:true}};
    await ctx.uploadStep3ImageById('slide_001',{files:[{size:8}]});
    assert.equal(posts,0);
  }
  {
    const {ctx,js}=scope();
    let requests=0;
    ctx.API.get=async()=>{throw Error('Apply must not fetch a newer version')};
    ctx.API.post=async (_url,payload)=>{
      requests++;
      assert.equal(payload.expected_candidate_sha256,'seen-candidate');
      assert.equal(payload.expected_version,'seen-version');
      assert.equal(payload.expected_image_sha256,null);
      return {success:true};
    };
    ctx.bindStep3CandidateRepair({candidate_sha256:'seen-candidate',change_version:'seen-version'});
    js("step3CandidateReady=true; step3CandidateSlideId='slide_001';");
    await ctx.applyStep3Candidate();
    assert.equal(requests,1);
  }
  {
    const {ctx,nodes,js}=scope();
    js("step3BatchGenerating=true; step3ImageOrder=[{slide_id:'slide_001',exists:true}]; step3LoadState='loaded';");
    ctx.updateStep3BatchButton();
    assert.equal(nodes['step3-btn-delete-all-images'].disabled,true);
    ctx.API.get=ctx.API.delete=ctx.API.post=async()=>{throw Error('busy queue should not allow the action')};
    await ctx.deleteAllStep3Images();
    await ctx.confirmStep3Images();
  }
  {
    const {ctx,nodes}=scope();
    const seen=[];
    ctx.API.post=async (_url,form)=>{
      seen.push(form.data);
      if (seen.length===1) throw new Error('simulated disconnect after submit');
      return {success:true,candidate_sha256:'hash',candidate_url:'local candidate'};
    };
    await ctx.generateStep3Image();
    assert.equal(nodes['step3-generate-label'].textContent,'查看上次结果');
    nodes['step3-prompt-input'].value='new text unused on resume';
    await ctx.generateStep3Image();
    assert.equal(seen[0].idempotency_key,seen[1].idempotency_key);
    assert.equal(seen[0].prompt,seen[1].prompt);
  }
  {
    const {ctx,nodes}=scope();
    const seen=[];
    ctx.API.post=async (_url,form)=>{
      seen.push(form.data);
      if (seen.length===1) throw {status:503,body:{detail:{code:'image_submission_outcome_unknown'}}};
      return {success:true,candidate_sha256:'hash',candidate_url:'local candidate'};
    };
    await ctx.generateStep3Image();
    assert.equal(nodes['step3-generate-label'].textContent,'核对并重新生成');
    ctx.confirmAction=async()=>false;
    await ctx.generateStep3Image();
    assert.equal(seen.length,1);
    ctx.confirmAction=async()=>true;
    await ctx.generateStep3Image();
    assert.equal(seen.length,2);
    assert.notEqual(seen[0].idempotency_key,seen[1].idempotency_key);
  }
  {
    // The change-preview GET itself is part of the critical section.
    const {ctx,notices}=twoSlots();
    const getters=[],posts=[];
    ctx.API.get=url=>new Promise(resolve=>getters.push({url,resolve}));
    ctx.API.post=async (url,form)=>{posts.push({url,body:form?.data});return {success:true};};
    const first=selection('first.png'),late=selection('late.png'),batch=selection('batch.png');
    const pending=ctx.uploadStep3ImageById('slide_001',first);
    assert.equal(ctx.step3ImageManagementBusy(),true);
    assert.equal(first.value,'');
    await Promise.all([
      ctx.uploadStep3ImageById('slide_002',late),ctx.handleStep3BatchUpload({target:batch}),
      ctx.deleteStep3Image('slide_001'),ctx.deleteAllStep3Images(),ctx.confirmStep3Images(),
      ctx.reorderStep3Images(0,1),ctx.generateStep3Image(),ctx.generateAllStep3Images(),
    ]);
    assert.equal(late.value,'');
    assert.equal(batch.value,'');
    assert.equal(notices.length,2);
    notices.forEach(message=>assert.match(message,/第 1 页上传中.*未上传/));
    assert.equal(getters.length,1);
    assert.match(getters[0].url,/slide_001\/change-preview$/);
    assert.equal(posts.length,0);
    getters[0].resolve({version:'slide-1-version'});
    await pending;
    assert.equal(posts.length,1);
    assert.equal(posts[0].body.slide_id,'slide_001');
    assert.equal(posts[0].body.expected_version,'slide-1-version');
    assert.equal(posts[0].body.file.name,'first.png');
    assert.equal(ctx.step3ImageManagementBusy(),false);
  }
  {
    // A returned file picker or late finally from A cannot target/unlock B's same-named slide.
    const {ctx,js,notices}=twoSlots();
    const reads=[],writes=[];
    ctx.API.get=url=>new Promise(resolve=>reads.push({url,resolve}));
    ctx.API.post=async (url,form)=>{writes.push([url,form.data.file.name]);return {success:true};};
    const oldScope=ctx.step3WorkspaceOperation();
    ctx.rememberStep3BatchSelection();
    const previous=ctx.uploadStep3ImageById('slide_001',selection('old.png'));
    ctx.resetStep3ProjectState();
    ctx.state.currentProject={id:'B'};
    ctx.workspaceNavigationVersion++;
    js("step3ImageOrder=[{slide_id:'slide_001',exists:true}]");
    await ctx.uploadStep3ImageById('slide_001',selection('stale.png'),oldScope);
    await ctx.handleStep3BatchUpload({target:selection('stale-batch.png')});
    assert.equal(notices.length,2);
    notices.forEach(message=>assert.match(message,/页面已切换/));
    const current=ctx.uploadStep3ImageById('slide_001',selection('active.png'));
    assert.equal(reads.length,2);
    reads[0].resolve({version:'A'});
    await previous;
    assert.equal(ctx.step3ImageManagementBusy(),true);
    assert.equal(js("step3CurrentUploading"),'slide_001');
    reads[1].resolve({version:'B'});
    await current;
    assert.deepEqual(writes,[['/api/projects/B/steps/3/upload','active.png']]);
    assert.equal(ctx.step3ImageManagementBusy(),false);
  }
  {
    // Partial batch failure must not move the next file to a different slot or replay a write.
    const {ctx,js}=twoSlots();
    const writes=[],batch=selection('later.png','earlier.png');
    ctx.API.get=async url=>({version:url.includes('slide_001')?'v1':'v2'});
    ctx.API.post=async (_url,form)=>{
      const data=form.data;
      writes.push([data.slide_id,data.expected_version,data.file.name]);
      if(writes.length===1) throw Object.assign(Error('conflict'),{status:409});
      return {success:true,image_url:'second'};
    };
    await ctx.handleStep3BatchUpload({target:batch});
    assert.deepEqual(writes,[['slide_001','v1','earlier.png'],['slide_002','v2','later.png']]);
    assert.equal(batch.value,'');
    assert.equal(js("step3ImageOrder[1].url"),'second');
    assert.equal(ctx.step3ImageManagementBusy(),false);
  }
  {
    // Failed apply is recoverable and uses the exact previewed version and region on explicit retry.
    const {ctx,js,nodes}=twoSlots();
    const attempts=[];
    let closed=0;
    ctx.closeStep3AIModal=()=>{closed++;};
    ctx.API.post=(_url,body)=>new Promise((resolve,reject)=>attempts.push({body,resolve,reject}));
    ctx.bindStep3CandidateRepair({candidate_sha256:'seen-candidate',change_version:'seen-version'});
    nodes['step3-repair-only-region'].checked=true;
    js("step3CandidateReady=true;step3CandidateSlideId='slide_001';step3RepairRegion=[1,2,3,4]");
    for (const error of [{status:409},{name:'TimeoutError'}]) {
      const request=ctx.applyStep3Candidate();
      await ctx.applyStep3Candidate();
      assert.equal(nodes['step3-btn-apply-candidate'].disabled,true);
      assert.equal(nodes['step3-btn-generate'].disabled,true);
      assert.equal(nodes['step3-repair-only-region'].disabled,true);
      attempts.at(-1).reject(error);
      await request;
      assert.equal(closed,0);
      assert.equal(nodes['step3-btn-apply-candidate'].disabled,false);
      assert.equal(nodes['step3-btn-generate'].disabled,false);
      assert.equal(nodes['step3-repair-only-region'].disabled,false);
      assert.equal(ctx.step3ImageManagementBusy(),false);
    }
    const retry=ctx.applyStep3Candidate();
    attempts.at(-1).resolve({success:true});
    await retry;
    assert.equal(attempts.length,3);
    assert.equal(closed,1);
    for (const {body} of attempts) {
      assert.equal(body.expected_version,'seen-version');
      assert.equal(body.expected_candidate_sha256,'seen-candidate');
      assert.equal(body.slide_id,'slide_001');
      assert.deepEqual(JSON.parse(JSON.stringify(body.regions)),[[1,2,3,4]]);
    }
  }
  {
    // Leaving and returning to step 3 cannot strand the global lock or install a stale candidate.
    const {ctx,js,nodes}=twoSlots();
    let finish;
    ctx.API.post=()=>new Promise(resolve=>{finish=resolve;});
    const generation=ctx.generateStep3Image();
    assert.equal(ctx.step3ImageManagementBusy(),true);
    ctx.workspaceNavigationVersion+=2;
    finish({success:true,candidate_sha256:'old',candidate_url:'old-candidate'});
    await generation;
    assert.equal(ctx.step3ImageManagementBusy(),false);
    assert.equal(nodes['step3-btn-generate'].disabled,false);
    assert.equal(js('step3CandidateReady'),false);
  }

}
run().then(()=>console.log('Step 3 image revision/queue checks passed (10 scenarios)')).catch(err=>{console.error(err);process.exitCode=1;});
