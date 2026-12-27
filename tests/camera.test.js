/**
 * Minimal tests for camera.js using Node.js built-in test runner
 */

import { after, test } from 'node:test';
import assert from 'node:assert';
import { JSDOM, VirtualConsole } from 'jsdom';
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

/** Load the real page. Count reloads, which jsdom reports as unimplemented navigation. */
async function openPage({ camera, fetch = () => reply([]) } = {}) {
  const html = readFileSync(join(__dirname, '../src/app/templates/camera.html'), 'utf8')
    .replace(/\{%.*?%\}/g, '').replace(/<script.*<\/script>/, '');
  const virtualConsole = new VirtualConsole();
  const page = { reloads: 0, asked: [], alerts: [] };
  virtualConsole.on('jsdomError', err => { if (/navigation/.test(err.message)) page.reloads++; });
  const { window } = page.dom = new JSDOM(html, {
    url: 'http://localhost/', pretendToBeVisual: true, runScripts: 'outside-only', virtualConsole
  });
  window.fetch = fetch;
  window.alert = text => page.alerts.push(text);
  if (camera) {
    window.navigator.mediaDevices = { getUserMedia: request => { page.asked.push(request); return camera(); } };
  }
  script.runInContext(page.dom.getInternalVMContext());
  await pause(20);
  page.get = id => window.document.getElementById(id);
  return page;
}

const refuse = name => () => Promise.reject(Object.assign(new Error(name), { name }));
const track = () => ({ readyState: 'live', muted: false, stop() { this.readyState = 'ended'; } });
const streamOf = item => ({ getTracks: () => [item], getVideoTracks: () => [item] });

for (const [name, message, requests] of [
  ['NotAllowedError', /permission is blocked/, 1],
  ['NotReadableError', /busy or not responding/, 2],
  ['TypeError', /could not start \(TypeError\)/, 2],
  ['NotFoundError', null, 2],
  [null, null, 0],
]) {
  test(`camera failure ${name ?? 'without camera support'} is explained in the page`, async () => {
    const page = await openPage({ camera: name && refuse(name) });
    assert.equal(page.get('scan-btn').hidden, true);
    assert.equal(page.dom.window.document.querySelector('.camera-wrapper').hidden, true);
    assert.equal(page.get('camera-message').hidden, message === null);
    if (message) assert.match(page.get('camera-message').textContent, message);
    assert.deepEqual([page.asked.length, page.alerts.length], [requests, 0]);
    page.dom.window.close();
  });
}

test('a camera that ended in the background reloads only on return', async () => {
  const item = track();
  const page = await openPage({ camera: async () => streamOf(item) });
  const { document, Event } = page.dom.window;
  let state = 'visible';
  Object.defineProperty(document, 'visibilityState', { get: () => state });
  const change = next => { state = next; document.dispatchEvent(new Event('visibilitychange')); };
  assert.equal(page.get('scan-btn').hidden, false);
  change('visible');
  await pause(1100);
  assert.equal(page.reloads, 0);
  change('hidden');
  item.readyState = 'ended';
  await pause(20);
  assert.equal(page.reloads, 0);
  change('visible');
  assert.equal(page.reloads, 1);
  Object.assign(item, { readyState: 'live', muted: true });
  change('visible');
  assert.equal(page.reloads, 1);
  await pause(1100);
  assert.equal(page.reloads, 2);
  page.dom.window.close();
});

test('camera recovery preserves a picker selection and an unfinished manual entry', async () => {
  const tracks = [];
  const page = await openPage({ camera: async () => {
    tracks.push(track());
    return streamOf(tracks.at(-1));
  } });
  const { document, Event } = page.dom.window;
  const picker = page.get('library-input');
  picker.click();
  tracks[0].readyState = 'ended';
  document.dispatchEvent(new Event('visibilitychange'));
  await pause(20);
  assert.deepEqual([tracks.length, page.reloads], [2, 0]);
  picker.dispatchEvent(new Event('cancel'));
  page.get('manual-plate').value = 'ABC';
  tracks[1].readyState = 'ended';
  document.dispatchEvent(new Event('visibilitychange'));
  await pause(20);
  assert.deepEqual([tracks.length, page.reloads, page.get('manual-plate').value], [3, 0, 'ABC']);
  page.dom.window.close();
});

test('the page reloads again once a lookup has finished', async () => {
  const tracks = [];
  let finish;
  const page = await openPage({
    camera: async () => { tracks.push(track()); return streamOf(tracks.at(-1)); },
    fetch: () => new Promise(resolve => { finish = resolve; })
  });
  const { document, Event } = page.dom.window;
  const returnToStoppedCamera = async () => {
    tracks.at(-1).readyState = 'ended';
    document.dispatchEvent(new Event('visibilitychange'));
    await pause(20);
    return page.reloads;
  };
  const field = page.get('manual-plate');
  field.value = 'BAD';
  for (const [body, status, reloads] of [[{ error: 'Enter letters' }, 400, 0], [{ data: { plate: 'BAD' } }, 200, 1]]) {
    const lookup = page.dom.window.manualSearch();
    assert.equal(await returnToStoppedCamera(), 0); // Still waiting for the answer.
    finish(await reply(body, status));
    await lookup;
    assert.equal(await returnToStoppedCamera(), reloads);
  }
  field.value = 'NEXT';
  assert.equal(await returnToStoppedCamera(), 1);
  page.dom.window.close();
});

test('an ended or muted camera is restarted instead of scanning its last frame', async () => {
  const items = [];
  const sent = [];
  const page = await openPage({
    camera: async () => { items.push(track()); return streamOf(items.at(-1)); },
    fetch: url => { sent.push(url); return reply({}); }
  });
  items[0].readyState = 'ended';
  await page.dom.window.captureAndScan();
  await pause(20); // Let the replacement camera open before the page closes.
  assert.equal(page.get('result-name').innerText, 'Camera stopped');
  assert.deepEqual([sent.length, items.length], [0, 2]);
  items[1].muted = true;
  await page.dom.window.captureAndScan();
  await pause(20);
  assert.deepEqual([sent.length, items.length], [0, 3]);
  page.dom.window.close();
});

test('Return submits a manual plate and a rejected plate shows the reason', async () => {
  const sent = [];
  let status = 200;
  const page = await openPage({ fetch: (_, options) => {
    sent.push(JSON.parse(options.body).plate);
    return reply(status === 200 ? { data: { plate: 'TST001', result: 'Pat Doe' } } : { error: 'Enter letters' }, status);
  } });
  const field = page.get('manual-plate');
  for (const [name, value] of [['autocorrect', 'off'], ['autocomplete', 'off'], ['spellcheck', 'false']]) {
    assert.equal(field.getAttribute(name), value);
  }
  field.value = 'tst 001';
  page.get('manual-form').requestSubmit(); // Browsers run this for Return in the form's only text field.
  await pause(20);
  assert.equal(page.get('result-name').innerText, 'TST001');
  status = 400;
  page.get('manual-form').requestSubmit();
  await pause(20);
  assert.deepEqual([page.get('result-name').innerText, page.get('result-details').innerText], ['Invalid plate', 'Enter letters']);
  assert.deepEqual([sent, page.reloads], [['tst 001', 'tst 001'], 0]);
  page.dom.window.close();
});

test('a late missing photo cannot replace the current preview or its delete target', async () => {
  let finish, deleted;
  const page = await openPage({ fetch: (url, options) => {
    if (url.includes('old.jpg')) return new Promise(resolve => { finish = resolve; });
    if (options.method === 'DELETE') deleted = new URL(url).searchParams.get('sk');
    return reply(url.includes('history') ? [] : { url: 'http://localhost/new.jpg' });
  } });
  const { window } = page.dom;
  const late = window.showImageModal('uploads/old.jpg');
  await window.showImageModal('uploads/new.jpg');
  finish(await reply({}, 404));
  await late;
  assert.equal(page.get('image-modal-missing').hidden, true);
  page.get('image-modal-delete-btn').click();
  await pause(20);
  assert.equal(deleted, 'job#uploads/new.jpg');
  const pending = window.showImageModal('uploads/old.jpg');
  window.closeImageModal();
  finish(await reply({}, 404));
  await pending;
  assert.ok(page.get('image-modal').classList.contains('hidden'));
  window.close();
});

test('a missing photo reads Not available', async () => {
  let status = 404;
  const page = await openPage({ fetch: () => reply({ url: 'http://localhost/gone.jpg' }, status) });
  const [img, missing] = [page.get('image-modal-img'), page.get('image-modal-missing')];
  await page.dom.window.showImageModal('uploads/1-x.jpg');
  assert.deepEqual([missing.hidden, img.hidden, missing.textContent], [false, true, 'Not available']);
  assert.ok(!page.get('image-modal').classList.contains('hidden'));
  status = 200;
  await page.dom.window.showImageModal('uploads/1-x.jpg');
  assert.deepEqual([missing.hidden, img.hidden], [true, false]);
  img.dispatchEvent(new page.dom.window.Event('error'));
  assert.deepEqual([missing.hidden, img.hidden], [false, true]);
  page.dom.window.close();
});

test('history rows open to the left only and settle when a swipe is interrupted', async () => {
  const row = { sk: 'job#manual/1', image_key: 'manual', timestamp: 1, result_display: 'Pat', plate_display: 'TST001' };
  const page = await openPage({ fetch: () => reply([row]) });
  await page.dom.window.loadHistory();
  const content = page.dom.window.document.querySelector('.history-item-content');
  const swipe = (distance, end = 'touchend') => {
    for (const [type, x] of [['touchstart', 200], ['touchmove', 200 + distance], [end, null]]) {
      const event = new page.dom.window.Event(type);
      if (x !== null) event.touches = [{ clientX: x }];
      content.dispatchEvent(event);
      if (type === 'touchmove') assert.ok(parseFloat(content.style.transform.slice(11)) <= 0);
    }
    assert.equal(content.style.transform, '');
    return content.classList.contains('swipe-reveal');
  };
  assert.deepEqual([swipe(100), swipe(-20, 'touchcancel'), swipe(-60), swipe(60)], [false, false, true, false]);
  assert.deepEqual(page.alerts, []);
  page.dom.window.close();
});
