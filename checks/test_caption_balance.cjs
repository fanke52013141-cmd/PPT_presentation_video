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
