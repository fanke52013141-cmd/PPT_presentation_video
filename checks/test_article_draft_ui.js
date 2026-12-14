const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const vm = require('node:vm');
function setup() {
  const state={currentProject:{id:'A'},currentStep:1};
  const nodes={};
  const ctx={state,window:{},document:{getElementById:id=>nodes[id]??={style:{},dataset:{},setAttribute(){},value:'',innerHTML:''}},API:{},
    workspaceNavigationVersion:1,isCurrentWorkspaceProject:(p,v)=>p===state.currentProject.id&&v===ctx.workspaceNavigationVersion,
    confirmAction:async()=>false, autoResizeTextarea(){}, renderPageTaskState(){},showToast(){}};
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/article.js'),'utf8'),ctx);
  ctx.showStep1ArticleDraft=d=>{ctx.currentText=d.text;};
  ctx.setStep1Mode=()=>{};
  return {ctx,nodes};
}
async function run() {
  {
    const {ctx,nodes}=setup();
    ctx.API.get=async()=>{
      nodes['step1-article-input']={value:'local text typed during GET'};
      ctx.syncStep1MarkdownToSource=()=>nodes['step1-article-input'].value;
      ctx.recordStep1ArticleInput();
      return {success:true,brief:{content:'disk'}};
    };
    await ctx.loadStep1Data();
    assert.equal(ctx.step1DraftFor('A').text,'local text typed during GET');
    assert.equal(ctx.step1DraftFor('A').savedText,'disk');
    assert.equal(ctx.hasUnsavedStep1Draft(),true);
    assert.equal(await ctx.guardStep1DraftBeforeLeaving(),false);
    ctx.state.currentProject={id:'B'};
    ctx.workspaceNavigationVersion++;
    ctx.API.get=async()=>({success:false});
    await ctx.loadStep1Data();
    assert.equal(ctx.step1DraftFor('B').text,'');
    assert.equal(ctx.hasUnsavedStep1Draft(),false);
    ctx.state.currentProject={id:'A'};
    ctx.workspaceNavigationVersion++;
    await ctx.loadStep1Data();
    assert.equal(ctx.currentText,'local text typed during GET');
  }
  {
    const {ctx,nodes}=setup();
    ctx.API.get=async()=>({success:true,brief:{content:'disk'}});
    await ctx.loadStep1Data();
    nodes['step1-topic-input'].value='story';
    let calls=0;
    ctx.API.post=async()=>{
      calls++;
      assert.equal(nodes['step1-btn-generate-video'].disabled,true);
      ctx.syncStep1MarkdownToSource=()=> 'changed while generating';
      ctx.recordStep1ArticleInput();
      return {success:true,content:'generated'};
    };
    await ctx.generateStep1Article();
    assert.equal(ctx.step1DraftFor().text,'changed while generating');
    assert.equal(await ctx.guardStep1DraftBeforeLeaving(),false);
    ctx.confirmAction=async()=>true;
    await ctx.generateStep1Article();
    assert.equal(calls,1);
    assert.equal(ctx.step1DraftFor().text,'generated');
  }
}
run().then(()=>console.log('Step 1 draft ownership checks passed (2 scenarios)')).catch(error=>{console.error(error);process.exitCode=1;});
