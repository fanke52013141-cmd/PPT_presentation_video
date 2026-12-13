const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const flow = require('../static/flow.js');
const source = fs.readFileSync(require('node:path').join(__dirname, '../static/one_click_extension.js'), 'utf8');
const block = source.slice(source.indexOf('    const edition = document.documentElement'), source.indexOf('    // 阶段变化时同步切换'));
function render(list, state, edition) {
  const stages = {innerHTML: '', querySelectorAll: () => []};
  vm.runInNewContext(block, {list, state, stages, esc: x => String(x), statusLabel: x => x,
    document: {documentElement: {dataset: {pptEdition: edition}}},
    window: {PPTFlow: flow},
  });
  return stages.innerHTML;
}
const paused = render([{id:'narration',status:'done'},{id:'tts',status:'running',message:'synthesizing'}], 'paused');
assert.equal((paused.match(/<article/g) || []).length, 8);
assert.match(paused, /5 旁白与音频.*?paused/s);
assert.doesNotMatch(paused, /button-spinner/);
assert.match(paused, /6 勾画标注.*?pending/s);
const failed = render([{id:'tts',status:'failed',blocking_errors:['full error']}], 'failed');
assert.match(failed, /data-copy-error="4"/);
assert.match(failed, /错误：full error/);
const completed = render([{id:'render',status:'done'}], 'completed');
assert.match(completed, /6 勾画标注.*?done/s);
assert.match(completed, /7 数字人讲解.*?done/s);
const portable = render([{id:'render',status:'running'}], 'running', 'portable');
assert.equal((portable.match(/<article/g) || []).length, 7);
assert.doesNotMatch(portable, /数字人讲解/);
assert.match(portable, /8 作品输出.*?running/s);
const stages = vm.runInNewContext(
  source.slice(source.indexOf('  const STAGE_TO_STEP'), source.indexOf('  function statusLabel'))
    + '\n({ map: STAGE_TO_STEP, name: stageLabel })',
  {window: {PPTFlow: flow}}
);
assert.equal(stages.map.annotation, 10);
assert.equal(stages.map.digital_human, 9);
assert.equal(stages.name('preflight'), '1 导入文章 · 预检查');
assert.equal(stages.name('digital_human'), '7 数字人讲解');
const readme = fs.readFileSync(require('node:path').join(__dirname, '../README.md'), 'utf8');
const userRows = [...readme.matchAll(/^\| Step (\d+) ([^|]+) \| Step (\d+)/gm)]
  .map(match => [Number(match[1]), match[2].trim(), Number(match[3])]);
assert.deepEqual(userRows, flow.displayFlow().map(row => [row.displayNumber, row.label, row.step]));
console.log('one-click full/portable visible progress and README step map checks passed');
