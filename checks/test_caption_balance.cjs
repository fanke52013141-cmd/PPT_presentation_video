// Exercise the production paginator, including measured word timestamps.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const root = path.resolve(__dirname, '../scripts/remotion');
const ts = require('node:module').createRequire(path.join(root, 'package.json'))('typescript');
const source = fs.readFileSync(path.join(root, 'src/Video.tsx'), 'utf8');
const start = source.indexOf('const SUBTITLE_GAP_HOLD_SEC');
const end = source.indexOf('const subtitleFontFamily', start);
assert(start >= 0 && end > start);
const js = ts.transpileModule(source.slice(start, end), {
  compilerOptions: {target: ts.ScriptTarget.ES2022},
}).outputText;
const split = new Function(js + '\nreturn splitSegmentForCapacity;')();
let count = 0;
for (const limit of [8, 12, 16, 20, 28, 38, 47]) {
  for (let n = 1; n <= limit * 4 + 3; n++) {
    const text = Array.from({length: n}, (_, i) => String.fromCharCode(0x4e00 + i)).join('');
    const words = Array.from(text, (char, i) => ({text: char, start: i / 4, end: (i + 1) / 4}));
    for (const measured of [true, false]) {
      const seg = {id: 's', text, start: 0, end: n / 4, words: measured ? words : undefined};
      const pages = split(seg, limit);
      assert.equal(pages.map(p => p.text).join(''), text);
      assert(pages.every(p => p.text.length <= limit && p.start < p.end));
      if (n > limit) assert(pages.at(-1).text.length >= 3);
      assert.equal(pages[0].start, 0);
      assert.equal(pages.at(-1).end, n / 4);
      pages.slice(1).forEach((p, i) => assert.equal(p.start, pages[i].end));
      if (measured) assert.deepEqual(pages.flatMap(p => p.words), words);
      count++;
    }
  }
}
console.log(count, 'pagination checks passed');

for (const number of ['1:2', '9:30', '3.12.1', '1,234.5', '1.2万元', '-5℃', '2026-12-12', '30%', '3/4', '12.34%']) {
  for (let offset = 0; offset < 26; offset++) {
    const text = '甲'.repeat(offset) + number + '乙'.repeat(30);
    const words = Array.from(text, (text, i) => ({text, start: i, end: i + 1}));
    for (const measured of [true, false]) {
      const pages = split({id: 'number', text, start: 0, end: text.length, words: measured ? words : undefined}, 14);
      assert.equal(pages.map(p => p.text).join(''), text);
      assert(pages.some(p => p.text.includes(number)), number);
    }
  }
}
console.log('520 numeric pagination checks passed');
