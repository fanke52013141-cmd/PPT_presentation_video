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
  const state = {currentProject:{id:'A'},slides:[]};
  const ctx={state,window:{},document:{querySelector:()=>null,getElementById:id=>nodes[id]||null},
    workspaceNavigationVersion:1, isCurrentWorkspaceProject:(p,v)=>p===state.currentProject.id && v===ctx.workspaceNavigationVersion,
    API:{},crypto:require('node:crypto').webcrypto,escHtml:s=>s, FormData:class{constructor(){this.data={};}append(k,v){this.data[k]=v;}},showToast(){},refreshCurrentProjectStatus:async()=>{},setDisabledReason:(btn,d)=>btn.disabled=d};
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/images.js'),'utf-8'),ctx);
  ctx.renderStep3Grid=()=>{};ctx.refreshStep3Images=async()=>{};ctx.closeStep3AIModal=()=>{};ctx.renderStep3EditorPreview=()=>{};
  return {ctx,nodes,js:code=>vm.runInContext(code,ctx)};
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

}
run().then(()=>console.log('Step 3 image revision/queue checks passed (5 scenarios)')).catch(err=>{console.error(err);process.exitCode=1;});
