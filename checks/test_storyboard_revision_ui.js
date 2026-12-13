const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/storyboard.js'), 'utf8');
function testContext() {
  const state = {currentProject:{id:'p',name:'T'}, currentStep:2, activeSlideIndex:0, step2ContractSha256:'first',
    slides:[{slide_id:'slide_001',main_title:'old'},{slide_id:'slide_002'}],step2DeleteSelection:new Set()};
  const c = {state, window:{addEventListener(){}}, workspaceNavigationVersion:1, document:{getElementById:()=>null,addEventListener(){}},
    API:{}, setTimeout:() => 1, clearTimeout() {}, confirmAction:async()=>true, showToast(){},
    offerArtifactRepair(){}, refreshCurrentProjectStatus:async()=>{}, isCurrentWorkspaceProject:(id,rev)=>state.currentProject.id===id && c.workspaceNavigationVersion===rev};
  vm.createContext(c);
  vm.runInContext(source,c);
  c.isManualMode=()=>true;
  c.renderStep2Workspace=()=>{};
  c.showCustomConfirm=(...args)=>c.confirmAction(...args);
  c.saveCurrentSlideInputToState=()=>{};
  return c;
}
async function main() {
  {
    const c = testContext();
    const puts=[];
    c.API.put=async (_url,payload)=>{
      puts.push(payload.expected_contract_sha256);
      throw {status:409,body:{detail:{code:'storyboard_conflict',current_contract_sha256:'new'}}};
    };
    assert.equal((await c.saveStep2Contract({autosave:true})).conflict,true);
    c.state.slides[1].main_title='local edit after 409';
    assert.equal((await c.saveStep2Contract({autosave:true})).conflict,true);
    assert.equal(c.state.step2ContractSha256,'first');
    assert.deepEqual(puts,['first']);
  }
  {
    const c = testContext();
    const puts=[];
    c.API.put=async (_url,payload)=>{
      puts.push(payload.slides.map(s=>s.slide_id).join(','));
      return {success:true,contract:{slides:payload.slides},contract_sha256:'saved'};
    };
    c.scheduleStep2AutoSave();
    await c.handleStep2BatchDeleteButton();
    c.removeStep2DraftSlide('slide_001');
    assert.equal(c.state.slides.length,2);
    assert.equal(c.step2VisibleTabSlides().length,1);
    assert.equal(await c.flushStep2PendingSaves(),true);
    assert.deepEqual(puts,['slide_001,slide_002']);
    assert.equal(await c.submitManualSkeletonIfNeeded(),false);
    c.confirmAction=async()=>false;
    await c.handleStep2BatchDeleteButton();
    assert.equal(c.state.slides.length,2);
    await c.handleStep2BatchDeleteButton();
    c.removeStep2DraftSlide('slide_001');
    c.confirmAction=async()=>true;
    await c.handleStep2BatchDeleteButton();
    assert.equal(c.state.slides.length,1);
    assert.deepEqual(puts,['slide_001,slide_002','slide_002']);
  }
  {
    const c = testContext();
    c.state.step2ScriptPlan={slides:[{slide_id:'slide_001',slide_title:'title',narration:'edited'}]};
    const writes=[];
    let fail=true;
    c.API.put=async (url,payload)=>{
      writes.push([url, payload.slides[0].narration]);
      if (fail) throw new Error('temporary');
      return {success:true, script_plan:payload};
    };
    c.scheduleStep2ScriptSave();
    assert.equal(c.state.step2AutoSaveTimer, undefined);
    assert.equal(await c.flushStep2PendingSaves(),false);
    fail=false;
    assert.equal(await c.flushStep2PendingSaves(),true);
    assert.equal(await c.flushStep2PendingSaves(),true);
    assert.deepEqual(writes,[['/api/projects/p/steps/2/script/result','edited'],['/api/projects/p/steps/2/script/result','edited']]);
  }
}
main().then(()=>console.log('storyboard draft/confirmation regressions passed (3 scenarios)')).catch(err=>{console.error(err);process.exitCode=1;});
