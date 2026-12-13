const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const esbuild = require('esbuild');

const output = path.resolve(__dirname, '../../static/annotation_player.bundle.js');
const normalize = data => data.replace(/\r\n/g, '\n');

async function main() {
  const check = process.argv[2] === '--check';
  const result = await esbuild.build({
    absWorkingDir: __dirname,
    entryPoints: ['src/AnnotationPlayer.tsx'],
    outfile: output,
    bundle: true,
    minify: true,
    define: {'process.env.NODE_ENV': '"production"'},
    write: false,
  });
  const [artifact] = result.outputFiles;
  if (!check) {
    await fs.writeFile(output, artifact.contents);
    console.log('Built annotation_player.bundle.js');
    return;
  }
  const pinned = await fs.readFile(output, 'utf8');
  assert.equal(normalize(pinned) === normalize(artifact.text), true,
    'Annotation preview bundle does not match its TypeScript and sampling sources. Run npm --prefix scripts/remotion run build:annotation-preview.');
  console.log('Annotation preview artifact matches the complete dependency graph');
}
main().catch(error => { console.error(error.message); process.exitCode = 1; });
