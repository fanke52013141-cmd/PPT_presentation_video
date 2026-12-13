const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const context = {window: {}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/annotation_preview.js'), 'utf8'), context);
const time = (frame, fps = 30) => vm.runInContext(`annotationVideoAudioTime(${frame}, ${fps}, {audio_start_sec: .5, audio_content_duration_sec: 4}, 6)`, context);
assert.equal(time(14), null, 'leading silent frames cannot become negative audio times');
assert.equal(time(15), 0);
assert.equal(time(90), 2.5, 'page delay is subtracted exactly once');
assert.equal(time(134), 134 / 30 - .5);
assert.equal(time(135), null, 'audio end and trailing video hold are not valid speech points');
assert.equal(time(180), null);
assert.equal(time(10, 0), null);
const label = context.annotationPreviewItemLabel;
assert.equal(label({
  annotation_id: 'ann_001', target: {kind: 'region', path_strokes: [[[1, 1], [2, 2]]]},
  timing: {trigger_mode: 'manual', time_reference: 'audio', manual_start_sec: 3, manual_end_sec: 5},
}, 0), '第 1 条手绘 · 旁白 3.00–5.00 秒');
assert.equal(label({
  annotation_id: 'ann_002', target: {kind: 'region'},
  timing: {trigger_mode: 'manual', time_reference: 'slide', manual_start_sec: 0},
}, 1), '第 2 条框选 · 页面 0.00 秒');
assert.equal(label({annotation_id: 'ann_003', anchor: {quote: '  先求差\n  再求比例  '}}, 2), '第 3 条 · 先求差 再求比例');
assert.equal(label({annotation_id: 'ann_004', anchor: {quote: '字'.repeat(29)}}, 3), `第 4 条 · ${'字'.repeat(28)}…`);
console.log('video calibration clock boundary checks passed');
