const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

async function main() {
  const requests = [];
  const timeouts = [];
  const cleared = [];
  const timers = new Map();
  const toasts = [];
  let mockFetch;
  const sandbox = {
    AbortController, Headers, FormData, Blob, ArrayBuffer,
    setTimeout: (fn, delay) => { timeouts.push(delay); timers.set(timeouts.length, fn); return timeouts.length; },
    clearTimeout: id => { cleared.push(id); timers.delete(id); },
    showToast: message => toasts.push(message),
    fetch: async (url, options) => {
      requests.push({ url, options });
      if (mockFetch) return mockFetch(url, options);
      return { ok: true, headers: new Headers({ 'content-type': 'application/json' }), text: async () => '{"success":true}' };
    },
  };
  sandbox.window = sandbox;
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/api_client.js'), 'utf8'), sandbox);
  const result = await sandbox.API.post('/export-audio', { gap_sec: 0.6 }, { timeoutMs: 900000 });
  assert.equal(result.success, true);
  assert.equal(timeouts[0], 900000);
  assert.equal(requests[0].options.headers.get('X-PPT-Studio-Request'), '1');
  const form = new FormData();
  form.append('file', new Blob(['pixels']), 'background.png');
  await sandbox.API.post('/background/image', form);
  assert.equal(requests[1].options.body, form);
  assert.equal(requests[1].options.headers.has('Content-Type'), false);
  assert.equal(requests[1].options.headers.get('X-PPT-Studio-Request'), '1');
  assert.equal(timeouts[1], 120000);
  assert.equal(cleared.length, 2);
  let signal;
  let resolveBody;
  mockFetch = async (_url, options) => {
    signal = options.signal;
    return { ok: true, blob: () => new Promise((resolve, reject) => {
      resolveBody = resolve;
      signal.addEventListener('abort', () => reject(signal.reason), { once: true });
    }) };
  };
  const reading = sandbox.API.getBinary('/file', { timeoutMs: 2500 });
  await new Promise(setImmediate);
  assert.equal(typeof resolveBody, 'function');
  assert.equal(timers.size, 1, 'reading the body must still be covered by timeout');
  timers.values().next().value();
  await assert.rejects(reading, { name: 'TimeoutError', message: '请求超时' });
  assert.equal(toasts.length, 1);
  resolveBody = null;
  const userSignal = new AbortController();
  const cancelled = sandbox.API.getBinary('/file', { signal: userSignal.signal });
  await new Promise(setImmediate);
  assert.equal(typeof resolveBody, 'function');
  userSignal.abort(new Error('user requested cancel'));
  await assert.rejects(cancelled, { name: 'AbortError', message: '请求已取消' });
  assert.equal(toasts.length, 1, 'intentional cancellation should not show a failure toast');

  resolveBody = null;
  const success = sandbox.API.getBinary('/file');
  await new Promise(setImmediate);
  assert.equal(typeof resolveBody, 'function');
  resolveBody(new Blob(['result']));
  assert.equal(await (await success).text(), 'result');
  assert.equal(timers.size, 0);

  mockFetch = async () => ({ ok: true, blob: async () => { throw new Error('simulated body failure'); } });
  await assert.rejects(sandbox.API.getBinary('/file'), /simulated body failure/);
  assert.equal(toasts.at(-1), '❌ 错误: simulated body failure');
  mockFetch = () => new Promise((_resolve, reject) => {
    const request = requests.at(-1);
    request.options.signal.addEventListener('abort', () => reject(request.options.signal.reason));
  });
  const unreadHeaders = sandbox.API.getBinary('/header-stall', { timeoutMs: 2500 });
  timers.values().next().value();
  await assert.rejects(unreadHeaders, { name: 'TimeoutError' });
  assert.equal(timers.size, 0);
  console.log('shared HTTP and binary body transport contract checks passed');
}
const watchdog = setTimeout(() => { throw new Error('transport checks did not finish'); }, 6000);
main().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => clearTimeout(watchdog));
