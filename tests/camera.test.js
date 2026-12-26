/**
 * Minimal tests for camera.js using Node.js built-in test runner
 */

import { after, test } from 'node:test';
import assert from 'node:assert';
import { JSDOM } from 'jsdom';
import { readFileSync } from 'fs';
import { fileURLToPath, pathToFileURL } from 'url';
import { Script } from 'node:vm';
import { dirname, join } from 'path';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

// Set up jsdom environment with runScripts enabled
const dom = new JSDOM('<!DOCTYPE html><html><body></body></html>', {
  url: 'http://localhost/',
  pretendToBeVisual: true,
  runScripts: 'outside-only',
  resources: 'usable',
});

// Create DOM elements that camera.js expects
const video = dom.window.document.createElement('video');
video.id = 'video';
const canvas = dom.window.document.createElement('canvas');
canvas.id = 'canvas';
const stateSelect = dom.window.document.createElement('select');
stateSelect.id = 'state-select';
stateSelect.value = 'MA';
dom.window.document.body.appendChild(video);
dom.window.document.body.appendChild(canvas);
dom.window.document.body.appendChild(stateSelect);

// Create result display element
const resultDisplay = dom.window.document.createElement('div');
resultDisplay.id = 'result-display';
const resultName = dom.window.document.createElement('h2');
resultName.id = 'result-name';
const resultDetails = dom.window.document.createElement('p');
resultDetails.id = 'result-details';
resultDisplay.appendChild(resultName);
resultDisplay.appendChild(resultDetails);
dom.window.document.body.appendChild(resultDisplay);

// Mock browser APIs
dom.window.fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
dom.window.alert = () => {};
dom.window.console = {
  ...console,
  warn: () => {},
  error: () => {},
};
dom.window.navigator.mediaDevices = {
  getUserMedia: () => Promise.reject(new Error('Mocked camera access')),
};

// Give V8 the source URL so c8 attributes the jsdom script to camera.js.
const cameraJsPath = join(__dirname, '../src/app/static/camera.js');
const script = new Script(readFileSync(cameraJsPath, 'utf8'), { filename: pathToFileURL(cameraJsPath).href });
script.runInContext(dom.getInternalVMContext());

// Wait a tick for script execution
await new Promise(resolve => dom.window.setTimeout(resolve, 10));

// Access functions from window
const showResult = dom.window.showResult;

test('showResult displays success result correctly', () => {
  resultDisplay.className = 'result-box hidden';
  resultName.innerText = '';
  resultDetails.innerText = '';

  showResult('Authorized User', 'ABC1234 (MA)', true);

  assert.strictEqual(resultDisplay.classList.contains('hidden'), false);
  assert.strictEqual(resultDisplay.classList.contains('success'), true);
  assert.strictEqual(resultDisplay.classList.contains('failure'), false);
  assert.strictEqual(resultName.innerText, 'Authorized User');
  assert.strictEqual(resultDetails.innerText, 'ABC1234 (MA)');
});

test('showResult displays failure result correctly', () => {
  resultDisplay.className = 'result-box hidden';
  resultName.innerText = '';
  resultDetails.innerText = '';

  showResult('Unknown', 'XYZ9999 (VA)', false);

  assert.strictEqual(resultDisplay.classList.contains('hidden'), false);
  assert.strictEqual(resultDisplay.classList.contains('success'), false);
  assert.strictEqual(resultDisplay.classList.contains('failure'), true);
  assert.strictEqual(resultName.innerText, 'Unknown');
  assert.strictEqual(resultDetails.innerText, 'XYZ9999 (VA)');
});

test('showResult displays processing state correctly', () => {
  resultDisplay.className = 'result-box hidden';
  resultName.innerText = '';
  resultDetails.innerText = '';

  showResult('Processing...', 'Analyzing Image...', null);

  assert.strictEqual(resultDisplay.classList.contains('hidden'), false);
  assert.strictEqual(resultDisplay.classList.contains('processing'), true);
  assert.strictEqual(resultName.innerText, 'Processing...');
  assert.strictEqual(resultDetails.innerText, 'Analyzing Image...');
});

test('a readable plate stays visible without an owner', () => {
  dom.window.showPlate({plate: '001ABC', result: 'Not in roster'});
  assert.strictEqual(resultName.innerText, '001ABC');
  assert.strictEqual(resultDetails.innerText, 'Not in roster');
  assert.ok(!resultDisplay.classList.contains('success'));
});

test('usage distinguishes unknown costs and lists newest periods first', () => {
  const doc = dom.window.document;
  const template = readFileSync(join(__dirname, '../src/app/templates/camera.html'), 'utf8');
  const section = new JSDOM(template).window.document.getElementById('usage-tab');
  doc.body.appendChild(doc.importNode(section, true));
  const row = {calls: 1, unpriced: 1, failed: 1, elapsed_ms: 100, estimated_usd: '0'};
  dom.window.renderUsage({start:'2026-01-01', end:'2026-02-01', totals:row,
    periods:{'2026-01':row,'2026-02':row},rates:{source:'published',as_of:'2026-01-01'}}, true);
  assert.equal(doc.querySelector('#usage-cost').textContent, 'Unknown');
  assert.match(doc.querySelector('#usage-status').textContent, /Eastern Time/);
  assert.equal(doc.querySelector('#usage-rows td').textContent, '2026-02');
  assert.match(doc.querySelector('#usage-note').textContent, /1 unpriced/);
});

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const reply = (data, status = 200) => Promise.resolve({ ok: status < 400, status, json: async () => data });

/** Route the page's requests, letting each test choose how S3 and the status API respond. */
function serve({ s3 = () => reply({}), status = () => reply({ status: 'pending' }) }) {
  const sent = [];
  dom.window.fetch = (url, options = {}) => {
    sent.push(String(url));
    if (String(url).includes('upload-url')) {
      return reply({ job_id: 'job', presigned: { url: 'https://s3.example/', fields: {} } });
    }
    if (String(url).startsWith('https://s3.example/')) return s3(options);
    if (String(url).includes('api/status')) return status();
    return reply({ data: { plate: 'XYZ789', result: 'Typed Owner' } });
  };
  return sent;
}

test('a rejected photo upload fails at once', async () => {
  const sent = serve({ s3: () => reply({}, 403) });
  dom.window.post_image(new dom.window.Blob(['x']));
  await pause(50);
  assert.strictEqual(resultName.innerText, 'Failed');
  assert.ok(!sent.some(url => url.includes('api/status')));
});

for (const stage of ['signing', 'upload']) {
  test(`a stalled ${stage} request reports the timeout`, async () => {
    const original = dom.window.setTimeout;
    dom.window.setTimeout = (callback, ms) => original.call(dom.window, callback, ms / 500);
    try {
      const stall = ({ signal }) => new Promise((_, reject) => {
        signal.addEventListener('abort', () => reject(signal.reason));
      });
      serve({ s3: stall });
      if (stage === 'signing') dom.window.fetch = (_, options) => stall(options);
      await dom.window.post_image(new dom.window.Blob(['x']));
      assert.strictEqual(resultName.innerText, 'Failed');
      assert.match(resultDetails.innerText, /timed out/);
    } finally {
      dom.window.setTimeout = original;
    }
  });
}

const input = dom.window.document.createElement('input');
input.id = 'manual-plate';
input.value = 'XYZ789';
dom.window.document.body.appendChild(input);

test('a delayed manual response cannot overwrite a newer lookup', async () => {
  let finish;
  dom.window.fetch = () => new Promise(resolve => { finish = resolve; });
  const first = dom.window.manualSearch();
  serve({});
  await dom.window.manualSearch();
  finish(await reply({ data: { plate: 'STALE', result: 'Old Owner' } }));
  await first;
  assert.strictEqual(resultName.innerText, 'XYZ789');
});

test('the scan frame preserves a portrait, widescreen image and small image', () => {
  for (const [w, h, expected] of [
    [3000, 4000, [140, 0, 360, 480]],
    [1920, 1080, [0, 60, 640, 360]],
    [300, 150, [170, 165, 300, 150]],
  ]) {
    const draws = [];
    const target = { getContext: () => ({
      fillRect: (...args) => draws.push(args),
      drawImage: (...args) => draws.push(args),
    }) };
    dom.window.drawScanFrame(target, video, w, h);
    assert.deepStrictEqual([target.width, target.height], [640, 480]);
    assert.deepStrictEqual(draws, [[0, 0, 640, 480], [video, ...expected]]);
  }
});

test('the burned-in zone distinguishes the repeated hour at daylight saving time end', () => {
  const stamps = [];
  const ctx = { strokeText() {}, fillText: text => stamps.push(text) };
  for (const hour of ['05', '06']) {
    dom.window.stampCameraFrame(ctx, new Date(`2026-11-01T${hour}:30:12Z`));
  }
  assert.match(stamps[0], /Nov 1, 2026.*1:30:12 AM EDT/);
  assert.match(stamps[1], /Nov 1, 2026.*1:30:12 AM EST/);
});

test('returning to live video discards a frame still being encoded', async () => {
  for (const id of ['timestamp-overlay', 'scan-btn']) {
    const element = dom.window.document.createElement('div');
    element.id = id;
    dom.window.document.body.appendChild(element);
  }
  const sent = serve({});
  let encode;
  const steps = [];
  canvas.toBlob = callback => { steps.push('encode'); encode = callback; };
  await dom.window.captureAndScan();
  assert.strictEqual(encode, undefined);
  Object.defineProperties(video, { videoWidth: { value: 1280 }, videoHeight: { value: 720 } });
  canvas.getContext = () => ({
    fillRect() {}, drawImage() { steps.push('frame'); }, strokeText() {},
    fillText(text) { steps.push(text); }
  });
  await dom.window.captureAndScan();
  assert.match(steps.join('|'), /^frame\|.* E[SD]T\|encode$/);
  assert.deepStrictEqual([canvas.width, canvas.height], [640, 480]);
  dom.window.goLive();
  encode(new dom.window.Blob(['x']));
  assert.deepStrictEqual(sent, []);
});

test('an older scan cannot replace a manual entry', async () => {
  serve({ status: () => reply({ status: 'complete', data: { plate: 'ABC123', result: 'Scanned Owner' } }) });
  dom.window.pollForResult('job');
  await dom.window.manualSearch();
  await pause(1200);
  assert.strictEqual(resultName.innerText, 'XYZ789');
});

test('an unreadable library photo is reported and never uploaded', async () => {
  const sent = serve({});
  dom.window.createImageBitmap = () => Promise.reject(new Error('unsupported'));
  await dom.window.uploadFromLibrary(new dom.window.Blob(['x']));
  assert.strictEqual(resultName.innerText, 'Failed');
  assert.deepStrictEqual(sent, []);
});

test('a rejected deletion reports failure and keeps the photo open', async () => {
  const modal = dom.window.document.createElement('div');
  modal.id = 'image-modal';
  dom.window.document.body.appendChild(modal);
  let message;
  dom.window.alert = text => { message = text; };
  dom.window.fetch = () => reply({}, 500);
  await dom.window.deleteScan('job#uploads/photo.jpg', true);
  assert.match(message, /Could not delete/);
  assert.ok(!modal.classList.contains('hidden'));
});

test('All shows the saved refresh time below the filtered roster', async () => {
  const { document } = dom.window;
  const html = readFileSync(join(__dirname, '../src/app/templates/camera.html'), 'utf8');
  const tab = new dom.window.DOMParser().parseFromString(html, 'text/html').getElementById('all-tab');
  document.body.appendChild(tab);
  const footer = tab.querySelector('.all-plates-table-wrapper + #roster-updated');
  const search = tab.querySelector('input');
  const stamp = 'Tue, 14 Nov 2023 22:13:20 GMT';
  const rows = [{ plate: 'ABC123', name: 'Sam' }, { plate: 'XYZ789', name: 'Lee' }];
  dom.window.fetch = (_, options) => {
    const { query } = JSON.parse(options.body);
    assert.equal(query, search.value);
    return new Response(JSON.stringify(query ? rows.slice(0, 1) : rows), { headers: { 'Last-Modified': stamp } });
  };
  search.value = 'Sam';
  await dom.window.loadAllPlates();
  const expected = footer.textContent;
  assert.match(expected, /Last updated Nov 14, 2023.*5:13:20 PM EST/);
  assert.strictEqual(tab.querySelectorAll('tbody tr').length, 1);
  search.value = '';
  await dom.window.loadAllPlates();
  assert.strictEqual(tab.querySelectorAll('tbody tr').length, 2);
  assert.strictEqual(footer.textContent, expected);
  dom.window.fetch = () => new Response(JSON.stringify(rows), {
    headers: { 'Last-Modified': 'Wed, 15 Jul 2026 02:13:20 GMT' }
  });
  await dom.window.loadAllPlates();
  assert.match(footer.textContent, /Jul 14, 2026.*10:13:20 PM EDT/);
  dom.window.fetch = () => new Response(JSON.stringify(rows));
  await dom.window.loadAllPlates();
  assert.strictEqual(footer.textContent, 'Last update time unavailable');
  tab.remove();
});

after(() => dom.window.close());

test('All sends settled searches and ignores stale directory responses', async () => {
  const { document, Event } = dom.window;
  const tab = document.createElement('div');
  tab.id = 'all-tab';
  tab.innerHTML = '<input id="all-plates-search"><table><tbody id="all-plates-body"></tbody></table>';
  document.body.append(tab);
  const input = tab.querySelector('input');
  const sent = [];
  let finish;
  dom.window.fetch = (_, options) => {
    const { query } = JSON.parse(options.body);
    sent.push(query);
    if (!query) return new Promise(resolve => { finish = resolve; });
    return reply([{plate:'ABC', name:'<Alice>'}]);
  };
  document.dispatchEvent(new Event('DOMContentLoaded'));
  assert.deepEqual(sent, []);
  dom.window.showTab('all');
  for (const term of ['A', 'AB']) {
    input.value = term;
    input.dispatchEvent(new Event('input'));
  }
  await pause(350);
  assert.deepEqual(sent, ['', 'AB']);
  finish(await reply([]));
  await pause(0);
  assert.equal(tab.querySelector('tbody').textContent, 'ABC<Alice>');
  tab.remove();
});
