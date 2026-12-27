const video = document.getElementById('video');
const canvas = document.getElementById('canvas');
const UPLOAD_TIMEOUT_SECONDS = 10;
const FRAME_WIDTH = 640;
const FRAME_HEIGHT = 480;

// Abort/cancel support: when [live] is clicked, we stop upload and polling
let scanController = null;
let pollIntervalId = null;

// Timestamp overlay on live preview
let timestampIntervalId = null;

// Get current API base path (e.g. /Prod/ or /Staging/) from window location
const API_BASE = window.location.pathname.endsWith('/')
      ? window.location.pathname
      : window.location.pathname + '/';

// Normalize fetch calls to include the stage path
async function apiCall(endpoint, options={}) {
  // Remove leading slash from endpoint if present
  const cleanEndpoint = endpoint.startsWith('/') ? endpoint.substring(1) : endpoint;
  const url = `${window.location.origin}${API_BASE}${cleanEndpoint}`;
  return fetch(url, options);
}

function stopTimestampOverlay() {
  if (timestampIntervalId != null) {
    clearInterval(timestampIntervalId);
    timestampIntervalId = null;
  }
}

const easternTime = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', timeZoneName: 'short',
  month: 'short', day: 'numeric', year: 'numeric',
  hour: 'numeric', minute: '2-digit', second: '2-digit'
});

function updateTimestampOverlay() {
  const el = document.getElementById('timestamp-overlay');
  if (el) el.textContent = easternTime.format(new Date());
}

function startTimestampOverlay() {
  stopTimestampOverlay();
  updateTimestampOverlay();
  timestampIntervalId = setInterval(updateTimestampOverlay, 1000);
}

const CAMERA_BLOCKED = ['NotAllowedError', 'SecurityError'];

/** Prefer the rear camera, then any camera. Do not ask twice when permission is refused. */
async function openCamera() {
  try {
    return await navigator.mediaDevices.getUserMedia({ video: { facingMode: { exact: 'environment' } } });
  } catch (err) {
    if (CAMERA_BLOCKED.includes(err.name)) throw err;
    console.warn('Rear camera failed, trying default', err);
    return navigator.mediaDevices.getUserMedia({ video: true });
  }
}

/** Return null when there is no camera at all, otherwise say what the user can do. */
function cameraProblem(err) {
  if (['NotFoundError', 'DevicesNotFoundError', 'OverconstrainedError'].includes(err.name)) return null;
  if (CAMERA_BLOCKED.includes(err.name)) {
    return 'Camera permission is blocked. Allow camera access for this site in your browser settings, then reload.';
  }
  if (['NotReadableError', 'AbortError'].includes(err.name)) {
    return 'The camera is busy or not responding. Close other apps that use it, then reload.';
  }
  return `The camera could not start (${err.name}). Reload to try again.`;
}

function showCamera(visible, message = '') {
  const wrapper = document.querySelector('.camera-wrapper');
  if (wrapper) wrapper.hidden = !visible;
  const button = document.getElementById('scan-btn');
  if (button) button.hidden = !visible;
  const status = document.getElementById('camera-message');
  if (status) {
    status.textContent = message;
    status.hidden = !message;
  }
}

async function initCamera() {
  // Browsers omit mediaDevices on devices and pages that cannot offer a camera.
  if (!navigator.mediaDevices?.getUserMedia) return showCamera(false);
  try {
    const stream = await openCamera();
    video.srcObject?.getTracks().forEach(track => track.stop());
    video.srcObject = stream;
    showCamera(true);
    startTimestampOverlay();
  } catch (err) {
    console.warn('Camera unavailable', err);
    stopTimestampOverlay();
    showCamera(false, cameraProblem(err) ?? '');
  }
}

/** Phones may end or silence the camera while CarScan is in the background. */
function cameraStopped({ muted = false } = {}) {
  const tracks = video.srcObject?.getVideoTracks() ?? [];
  return tracks.some(track => track.readyState === 'ended' || (muted && track.muted));
}

const CAMERA_RESUME_MS = 1000;
let resumeTimer;
let choosingPhoto = false;
let lookedUpPlate = '';

/** A reload would lose a photo being chosen, a scan in progress or a plate not yet looked up. */
function workInProgress() {
  const typed = document.getElementById('manual-plate')?.value;
  const scanning = scanController && document.getElementById('result-display').classList.contains('processing');
  return Boolean(choosingPhoto || scanning || (typed && typed !== lookedUpPlate));
}

function recoverCamera() {
  // A native photo picker may background the page before it delivers the file.
  if (!workInProgress()) {
    window.location.reload();
    return;
  }
  video.srcObject?.getTracks().forEach(track => track.stop());
  video.srcObject = null;
  initCamera();
}

/** Reload on return to the foreground, allowing a silenced camera a moment to resume. */
function checkCameraOnReturn() {
  clearTimeout(resumeTimer);
  if (document.visibilityState !== 'visible') return;
  if (cameraStopped()) return recoverCamera();
  resumeTimer = setTimeout(() => {
    if (document.visibilityState === 'visible' && cameraStopped({ muted: true })) recoverCamera();
  }, CAMERA_RESUME_MS);
}
document.addEventListener('visibilitychange', checkCameraOnReturn);
window.addEventListener('pageshow', event => { if (event.persisted) checkCameraOnReturn(); });

let directoryTimer;
let directoryRequest = 0;

// Discount HTML tab selection
// Used in HTML: onclick="showTab('scan')"
// eslint-disable-next-line no-unused-vars
function showTab(tabName) {
  document.querySelectorAll('.tab-content').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.tabs button').forEach(btn => btn.classList.remove('active'));
  document.getElementById(`${tabName}-tab`).classList.add('active');
  const activeBtn = document.querySelector(`.tabs button[onclick="showTab('${tabName}')"]`);
  if (activeBtn) activeBtn.classList.add('active');
  if (tabName === 'usage') loadUsage();
  if (tabName === 'history') loadHistory();
  clearTimeout(directoryTimer);
  directoryRequest++;
  if (tabName === 'all') loadAllPlates(directoryRequest);
}

let usageRequest = 0;

function usageCost(row) {
  if (row.calls && row.unpriced === row.calls) return 'Unknown';
  const cost = Number(row.estimated_usd);
  return cost > 0 && cost < 0.0001 ? '<$0.0001' : '$' + cost.toFixed(4);
}

function renderUsage(data, monthly) {
  const totals = data.totals;
  const set = (id, value) => { document.getElementById('usage-' + id).textContent = value; };
  set('count', totals.calls.toLocaleString());
  set('cost', usageCost(totals));
  set('unit', monthly ? 'Month' : 'Day');
  set('status', data.start + ' – ' + data.end + ' · Eastern Time · All users');
  set('note', (totals.calls ? totals.failed + ' failed · ' + totals.unpriced + ' unpriced' :
    'No recorded calls') + ' · ' + (totals.elapsed_ms / 1000).toFixed(2) + ' seconds total. ' +
    (totals.unpriced ? 'Totals exclude unknown costs. ' : '') +
    (data.rates.source === 'catalog' ? 'Catalog updated ' : 'Fallback rates dated ') + data.rates.as_of + '.');
  const body = document.getElementById('usage-rows');
  body.replaceChildren();
  for (const [period, row] of Object.entries(data.periods).reverse()) {
    const tr = body.insertRow();
    for (const text of [period, row.calls, (row.elapsed_ms / 1000).toFixed(2), usageCost(row)]) {
      tr.insertCell().textContent = text;
    }
  }
}

async function loadUsage() {
  const id = ++usageRequest;
  const period = document.getElementById('usage-period').value;
  const status = document.getElementById('usage-status');
  const panel = document.getElementById('usage-data');
  panel.hidden = true;
  status.textContent = 'Loading usage…';
  try {
    const response = await apiCall('api/usage?period=' + period);
    if (!response.ok) throw new Error('Usage unavailable');
    const data = await response.json();
    if (id !== usageRequest) return;
    renderUsage(data, period === '6m');
    panel.hidden = false;
  } catch {
    if (id === usageRequest) status.textContent = 'Usage unavailable. Select Usage to retry.';
  }
}

document.getElementById('usage-period')?.addEventListener('change', loadUsage);

/** Stop the current upload and polling so an older scan cannot replace a newer result. */
function cancelScan() {
  scanController?.abort();
  scanController = null;
  if (pollIntervalId) clearInterval(pollIntervalId);
  pollIntervalId = null;
}

/** Fit the entire upright image in the same padded frame used for plate evaluation. */
function drawScanFrame(target, source, width, height) {
  target.width = FRAME_WIDTH;
  target.height = FRAME_HEIGHT;
  const scale = Math.min(1, FRAME_WIDTH / width, FRAME_HEIGHT / height);
  const w = Math.max(1, Math.round(width * scale));
  const h = Math.max(1, Math.round(height * scale));
  const ctx = target.getContext('2d');
  ctx.fillStyle = '#727272';
  ctx.fillRect(0, 0, FRAME_WIDTH, FRAME_HEIGHT);
  ctx.imageSmoothingQuality = 'high';
  ctx.drawImage(source, Math.floor((FRAME_WIDTH - w) / 2), Math.floor((FRAME_HEIGHT - h) / 2), w, h);
}

/** Re-encode a library photo as an upright JPEG without its metadata (such as location). */
async function toJpeg(file) {
  const photo = await createImageBitmap(file, { imageOrientation: 'from-image' });
  const target = document.createElement('canvas');
  try {
    drawScanFrame(target, photo, photo.width, photo.height);
  } finally {
    photo.close();
  }
  const jpeg = await new Promise(resolve => target.toBlob(resolve, 'image/jpeg', 0.95));
  if (!jpeg) throw new Error('Photo could not be converted');
  return jpeg;
}

async function uploadFromLibrary(file) {
  const controller = beginScan();
  try {
    const jpeg = await toJpeg(file);
    if (!controller.signal.aborted) await post_image(jpeg, controller);
  } catch {
    if (!controller.signal.aborted) showResult("Failed", "This photo could not be read. Try a JPEG or PNG.", false);
  }
}

function beginScan(details = "") {
  cancelScan();
  scanController = new AbortController();
  showResult("Processing...", details, null);
  return scanController;
}

async function post_image(image, controller = beginScan()) {
  const { signal } = controller;
  const timer = setTimeout(() => {
    if (signal.aborted) return;
    showResult("Failed", "The upload timed out. Try again.", false);
    controller.abort();
  }, UPLOAD_TIMEOUT_SECONDS * 1000);
  try {
    if (!image) throw new Error("Camera capture failed");
    const response = await apiCall('api/upload-url', { signal });
    if (signal.aborted) return;
    if (response.status === 401) window.location.reload();
    if (!response.ok) throw new Error("Failed to get signed upload URL");
    const { presigned, job_id } = await response.json();
    if (signal.aborted) return;
    const form = new FormData();
    for (const [field, value] of Object.entries(presigned.fields)) form.append(field, value);
    form.append('file', image);
    const uploaded = await fetch(presigned.url, { method: 'POST', body: form, signal });
    if (!uploaded.ok) throw new Error("Photo upload rejected");
    if (!signal.aborted) pollForResult(job_id);
  } catch (err) {
    if (!signal.aborted) {
      console.error("Upload error", err);
      showResult("Failed", "", false);
    }
  } finally {
    clearTimeout(timer);
  }
}


function stampCameraFrame(ctx, capturedAt) {
  const text = easternTime.format(capturedAt);
  ctx.font = 'bold 16px sans-serif';
  ctx.lineJoin = 'round';
  ctx.lineWidth = 3;
  ctx.strokeStyle = 'black';
  ctx.fillStyle = 'yellow';
  ctx.strokeText(text, 8, FRAME_HEIGHT - 8);
  ctx.fillText(text, 8, FRAME_HEIGHT - 8);
}

// Used in HTML: onclick="captureAndScan()"
async function captureAndScan() {
  const controller = beginScan();
  if (cameraStopped({ muted: true })) {
    showResult("Camera stopped", "Restarting it. Try again when the preview appears.", false);
    initCamera();
    return;
  }
  const w = video.videoWidth;
  const h = video.videoHeight;
  if (!w || !h) {
    showResult("Camera not ready", "Wait for the preview and try again.", false);
    return;
  }
  stopTimestampOverlay();
  const capturedAt = new Date();
  drawScanFrame(canvas, video, w, h);
  stampCameraFrame(canvas.getContext('2d'), capturedAt);

  // Stop video stream and switch to canvas view
  const stream = video.srcObject;
  if (stream) {
    stream.getTracks().forEach(t => t.stop());
    video.srcObject = null;
  }
  video.style.display = 'none';
  document.getElementById('timestamp-overlay').style.display = 'none';
  canvas.style.display = 'block';

  // Change button to [live]
  const btn = document.getElementById('scan-btn');
  btn.className = 'scan-btn live-btn';
  btn.innerHTML = '<span>[live]</span>';
  btn.onclick = goLive;

  canvas.toBlob(image => {
    if (!controller.signal.aborted) post_image(image, controller);
  }, "image/jpeg", 0.95);
}

// Used when [live] button is clicked: cancel upload, resume video
function goLive() {
  cancelScan();

  // Switch back to video view
  canvas.style.display = 'none';
  video.style.display = 'block';
  const overlay = document.getElementById('timestamp-overlay');
  if (overlay) overlay.style.display = '';

  // Change button back to scan (camera + OCR)
  const btn = document.getElementById('scan-btn');
  btn.className = 'scan-btn';
  btn.innerHTML = '<svg class="btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/></svg><span>OCR</span>';
  btn.onclick = captureAndScan;

  // Restart camera
  initCamera();
}

// Photo library: hidden file input is triggered by the [upload photo from library] button
(function setupLibraryUpload() {
  const input = document.getElementById('library-input');
  if (!input) return;
  input.addEventListener('click', () => { choosingPhoto = true; });
  input.addEventListener('cancel', () => { choosingPhoto = false; });
  input.addEventListener('change', function () {
    choosingPhoto = false;
    const file = input.files && input.files[0];
    if (file && file.type.startsWith('image/')) {
      uploadFromLibrary(file);
    }
    input.value = '';
  });
})();

// Submitted by the Go button or the keyboard's Return key
async function manualSearch() {
  const text = document.getElementById('manual-plate').value;
  if(!text) return;

  const { signal } = beginScan("Checking manual entry...");
  try {
    const res = await apiCall('api/manual', {
      method: 'POST', signal, body: JSON.stringify({ plate: text })
    });
    if (res.status === 400) {
      const { error } = await res.json();
      if (!signal.aborted) showResult("Invalid plate", error, false);
      return;
    }
    if (!res.ok) throw new Error("Manual entry rejected");
    const { data } = await res.json();
    if (signal.aborted) return;
    lookedUpPlate = text;
    showPlate(data);
  } catch {
    if (!signal.aborted) showResult("Error", "Could not save manual entry", false);
  }
}

/**
 * Polling loop to check DynamoDB status
 * Called from captureAndScan() after image upload
 */
async function pollForResult(jobId) {
  if (pollIntervalId) clearInterval(pollIntervalId);
  pollIntervalId = null;

  showResult("Processing...", "Analyzing Image...", null);
  const poll = setInterval(async () => {
    if (pollIntervalId !== poll) return;
    try {
      const statusRes = await apiCall(`api/status?job_id=${encodeURIComponent(jobId)}`);
      const statusData = await statusRes.json();

      if (pollIntervalId !== poll) return;
      if (statusData.status === 'complete') {
        clearInterval(poll);
        pollIntervalId = null;
        const data = statusData.data;
        showPlate(data);
      }
    } catch (e) {
      console.error("Polling error", e);
    }
  }, 1000);
  pollIntervalId = poll;

  // Allow 60 seconds for a scan plus event delivery time
  setTimeout(() => {
    if (pollIntervalId === poll) {
      clearInterval(poll);
      pollIntervalId = null;
      showResult("Failed", "Enter plate manually.", false);
    }
  }, 65000);
}

/**
 * UI Display Helper
 */
function showPlate(data) {
  const title = formatResultDisplay(data.result);
  const readable = Boolean(data.plate && data.plate !== 'NOT_FOUND');
  const matched = readable && !['Unknown', 'Not found', 'Not in roster',
    'Roster unavailable', 'Multiple roster matches'].includes(title);
  const plate = data.state ? `${data.state} ${data.plate}` : data.plate;
  showResult(readable ? plate : title, readable ? title : '', matched);
}

function showResult(title, subtitle, isSuccess) {
  const box = document.getElementById('result-display');
  box.className = 'result-box';
  if (isSuccess === true) box.classList.add('success');
  if (isSuccess === false) box.classList.add('failure');
  if (isSuccess === null) box.classList.add('processing');

  box.classList.remove('hidden');
  document.getElementById('result-name').innerText = title;
  document.getElementById('result-details').innerText = subtitle;
}

/**
 * Format result for display (Brivo user dict or null).
 */
function formatResultDisplay(result) {
  if (result == null) return 'Not found';
  if (typeof result === 'object') {
    const first = result.firstName || '';
    const last = result.lastName || '';
    return `${first} ${last}`.trim() || 'Unknown';
  }
  return String(result);
}

let photoRequest = 0;

/** Keep the preview and Delete action tied to the most recent selection. */
// eslint-disable-next-line no-unused-vars
async function showImageModal(imageKey) {
  if (imageKey === 'manual') return;
  const request = ++photoRequest;
  const sk = `job#${imageKey}`;
  const modal = document.getElementById('image-modal');
  const img = document.getElementById('image-modal-img');
  const missing = document.getElementById('image-modal-missing');
  const deleteBtn = document.getElementById('image-modal-delete-btn');
  if (!modal || !img || !missing) return;
  const showPhoto = available => { img.hidden = !available; missing.hidden = available; };
  try {
    const res = await apiCall(`api/image-url?key=${encodeURIComponent(imageKey)}`);
    if (!res.ok) throw new Error('Photo unavailable');
    const { url } = await res.json();
    if (request !== photoRequest) return;
    // S3 removes photos after a year, before their history expires.
    img.onerror = () => showPhoto(false);
    showPhoto(true);
    img.src = url;
  } catch {
    if (request !== photoRequest) return;
    showPhoto(false);
  }
  if (deleteBtn) {
    deleteBtn.onclick = (e) => { e.stopPropagation(); deleteScan(sk, true); };
  }
  modal.classList.remove('hidden');
}

/** Close image modal. Called from onclick. */
function closeImageModal() {
  photoRequest++;
  const modal = document.getElementById('image-modal');
  const img = document.getElementById('image-modal-img');
  if (modal) modal.classList.add('hidden');
  if (img) img.removeAttribute('src');
}

/** Delete from the history list or its photo preview. Keep failures visible for retry. */
async function deleteScan(sk, fromModal = false) {
  try {
    const res = await apiCall(`api/scan?sk=${encodeURIComponent(sk)}`, { method: 'DELETE' });
    if (!res.ok) throw new Error('Delete failed');
  } catch {
    alert('Could not delete the scan. Refresh history and try again.');
    return;
  }
  if (fromModal) closeImageModal();
  loadHistory(historyShowAll);
}

/**
 * History Loader
 */
let historyShowAll = false;

async function loadHistory(showAll = false) {
  historyShowAll = showAll;
  const url = showAll ? 'api/history?show_all=1' : 'api/history';
  const res = await apiCall(url);
  if (res.status === 401) return window.location.reload();

  const items = await res.json();
  const list = document.getElementById('history-list');
  const showAllBtn = document.getElementById('history-show-all-btn');

  list.innerHTML = items.map(item => {
    const resultDisplay = item.result_display ?? formatResultDisplay(item.result);
    let plateDisplay = item.plate_display ?? (item.plate || '—');
    if (item.match_pct != null) {
      plateDisplay += ` | Match: ${item.match_pct}%`;
    }
    const status = item.status ?? (item.image_key === 'manual' ? 'manual' : 'complete');
    const canShowImage = item.image_key && item.image_key !== 'manual';
    const hasOcr = item.ocr_text != null;
    const hasTopMatches = Array.isArray(item.top_matches) && item.top_matches.length > 0;
    const sk = item.sk || `job#${item.image_key || ''}`;

    return `
        <li class="history-item">
            <div class="history-item-swipe" data-sk="${escapeHtml(sk)}">
                <div class="history-item-content">
                    <div class="h-main">
                        <strong>${escapeHtml(resultDisplay)}</strong>
                        <span>${escapeHtml(plateDisplay)}</span>
                        ${status === 'manual' ? '<span class="h-status">Manual</span>' : ''}
                    </div>
                    ${hasOcr ? `<div class="h-ocr">OCR: ${escapeHtml(item.ocr_text)}</div>` : ''}
                    ${hasTopMatches ? `<div class="h-matches">Top: ${item.top_matches.slice(0, 3).map(m => escapeHtml(m.plate || m)).join(', ')}</div>` : ''}
                    <div class="h-sub">
                        ${easternTime.format((item.timestamp || 0) * 1000)}
                        ${canShowImage ? `<button type="button" class="btn-show-image" data-image-key="${escapeHtml(sk.slice(4))}" onclick="event.stopPropagation(); showImageModal(this.getAttribute('data-image-key'))">Show</button>` : ''}
                    </div>
                </div>
                <button type="button" class="history-item-delete" onclick="event.stopPropagation(); deleteScan(this.closest('.history-item-swipe').dataset.sk)">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/></svg>
                </button>
            </div>
        </li>
    `;
  }).join('');

  setupSwipeHandlers(list);

  if (showAllBtn) {
    showAllBtn.style.display = showAll ? 'none' : 'block';
  }
}

// Fetch only on directory access or after typing pauses. Ignore stale replies.
async function loadAllPlates(request = directoryRequest) {
  const footer = document.getElementById('roster-updated');
  if (footer) footer.textContent = '';
  const tbody = document.getElementById('all-plates-body');
  if (!tbody) return;
  const query = document.getElementById('all-plates-search')?.value || '';
  tbody.textContent = '';
  try {
    const res = await apiCall('api/all-plates', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query })
    });
    if (!res.ok) throw new Error('Directory unavailable');
    const rows = await res.json();
    if (request !== directoryRequest) return;
    if (footer) {
      const updated = Date.parse(res.headers.get('Last-Modified'));
      footer.textContent = Number.isFinite(updated)
        ? 'Last updated ' + easternTime.format(updated)
        : 'Last update time unavailable';
    }
    tbody.innerHTML = rows.map(row =>
      `<tr><td>${escapeHtml(row.plate || '')}</td><td>${escapeHtml(row.name || '')}</td></tr>`
    ).join('');
  } catch {
    if (request === directoryRequest) tbody.textContent = 'Directory unavailable';
  }
}

function escapeHtml(s) {
  const div = document.createElement('div');
  div.textContent = s;
  return div.innerHTML;
}

const DELETE_BUTTON_WIDTH = 64;

/** Swipe left to reveal Delete. A row never moves right of its resting place. */
function setupSwipeHandlers(listEl) {
  if (!listEl) return;
  listEl.querySelectorAll('.history-item-swipe').forEach((swipeEl) => {
    const content = swipeEl.querySelector('.history-item-content');
    if (!content) return;
    let startX = 0;
    let offset = null;

    const onStart = (e) => {
      startX = (e.touches ? e.touches[0] : e).clientX;
      offset = null;
    };
    const onMove = (e) => {
      const x = (e.touches ? e.touches[0] : e).clientX;
      const delta = x - startX;
      const base = content.classList.contains('swipe-reveal') ? -DELETE_BUTTON_WIDTH : 0;
      offset = Math.max(-DELETE_BUTTON_WIDTH, Math.min(0, base + delta));
      content.style.transform = `translateX(${offset}px)`;
    };
    const onEnd = () => {
      if (offset === null) return;
      content.classList.toggle('swipe-reveal', offset < -DELETE_BUTTON_WIDTH / 2);
      content.style.transform = '';
      offset = null;
    };

    content.addEventListener('touchstart', onStart, { passive: true });
    content.addEventListener('touchmove', onMove, { passive: true });
    content.addEventListener('touchend', onEnd);
    content.addEventListener('touchcancel', onEnd);
    content.addEventListener('mousedown', onStart);
    content.addEventListener('mousemove', (e) => { if (e.buttons) onMove(e); });
    content.addEventListener('mouseup', onEnd);
    content.addEventListener('mouseleave', onEnd);
  });
}

document.addEventListener('DOMContentLoaded', () => {
  const manualForm = document.getElementById('manual-form');
  if (manualForm) {
    manualForm.addEventListener('submit', event => {
      event.preventDefault();
      document.getElementById('manual-plate').blur(); // Hide the phone keyboard to show the result.
      manualSearch();
    });
  }
  const searchInput = document.getElementById('all-plates-search');
  if (searchInput) {
    searchInput.maxLength = 128;
    searchInput.addEventListener('input', () => {
      clearTimeout(directoryTimer);
      const request = ++directoryRequest;
      directoryTimer = setTimeout(() => loadAllPlates(request), 300);
    });
  }
});

initCamera();
