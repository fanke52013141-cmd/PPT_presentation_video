const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const source = fs.readFileSync(process.argv[2] || path.join(__dirname, '../static/courses.js'), 'utf8');
const begin = source.indexOf('  function projectProgress(project) {');
const end = source.indexOf('  function renderNewVideoCard()', begin);
const scope = {
  calculateVisibleProgress: (status) => status['8'] === 'completed' ? 100 : 0,
  projectFlowContext: () => ({}),
};
vm.runInNewContext(source.slice(begin, end), scope);
assert.equal(scope.projectProgress({ latest_output_type: 'video', latest_output_at: '2026-10-09T20:54:14', current_step: 8 }), 100,
  'actual course-tree brief without step_status must show full progress after video export');
assert.ok(scope.projectProgress({ latest_output_type: 'pptx', latest_output_at: '2026-10-09T20:54:14' }) < 100);
assert.equal(scope.projectProgress({ current_step: 8, step_status: {} }), 0,
  'merely navigating to output cannot count as a successful export');
assert.equal(scope.projectProgress({ step_status: { 8: 'completed' } }), 100);
console.log('library output progress checks passed');

const deck = {latest_output_type:'pptx', latest_output_at:'2026-10-09T20:54:14', step_status:{8:'completed'}};
assert.equal(scope.libraryDelivery(deck).label, '已导出 PPTX');
assert.ok(scope.libraryDelivery(deck).progress < 100);
const full = {kind:'full', url:'/movie.mp4', artifact_state:'current'};
for (const kind of ['preview','speed']) {
  assert.ok(scope.libraryDelivery(deck,{videos:[{...full,kind}]}).progress < 100);
}
assert.equal(scope.libraryDelivery(deck,{videos:[full]}).progress, 100, 'subsequent PPTX must not hide a current full video');
assert.ok(scope.libraryDelivery(deck,{videos:[{...full,artifact_state:'stale'}]}).progress < 100);
const rendering = scope.libraryDelivery(deck,{status:'rendering',progress:67,videos:[full]});
assert.equal(rendering.label,'MP4 67%');
assert.ok(rendering.progress < 100);
