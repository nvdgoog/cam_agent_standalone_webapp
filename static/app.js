/* Cymbal Bank CAM Engine — Frontend Logic */

'use strict';

// ── State ─────────────────────────────────────────────────────
let selectedFiles = [];   // File objects chosen by the user
let currentJobId  = null; // Active job
let eventSource   = null; // SSE connection

// ── DOM refs ──────────────────────────────────────────────────
const dropzone     = document.getElementById('dropzone');
const fileInput    = document.getElementById('fileInput');
const fileList     = document.getElementById('fileList');
const generateBtn  = document.getElementById('generateBtn');
const progressCard = document.getElementById('progressCard');
const progressLog  = document.getElementById('progressLog');
const spinner      = document.getElementById('spinner');
const statusBadge  = document.getElementById('statusBadge');
const pdfPlaceholder = document.getElementById('pdfPlaceholder');
const pdfWrapper   = document.getElementById('pdfWrapper');
const pdfViewer    = document.getElementById('pdfViewer');
const pdfLabel     = document.getElementById('pdfLabel');
const downloadBtn  = document.getElementById('downloadBtn');
const toast        = document.getElementById('toast');

// ── File handling ─────────────────────────────────────────────

function handleDragOver(e) {
  e.preventDefault();
  dropzone.classList.add('drag-over');
}

function handleDragLeave(e) {
  dropzone.classList.remove('drag-over');
}

function handleDrop(e) {
  e.preventDefault();
  dropzone.classList.remove('drag-over');
  addFiles(Array.from(e.dataTransfer.files));
}

function handleFileSelect(e) {
  addFiles(Array.from(e.target.files));
  fileInput.value = '';   // reset so the same file can be re-added after removal
}

function addFiles(newFiles) {
  for (const f of newFiles) {
    // Avoid exact duplicates (same name + size)
    const dup = selectedFiles.some(x => x.name === f.name && x.size === f.size);
    if (!dup) selectedFiles.push(f);
  }
  renderFileList();
}

function removeFile(index) {
  selectedFiles.splice(index, 1);
  renderFileList();
}

function renderFileList() {
  if (selectedFiles.length === 0) {
    fileList.style.display = 'none';
    generateBtn.disabled = true;
    return;
  }

  fileList.style.display = 'flex';
  fileList.innerHTML = selectedFiles.map((f, i) => `
    <div class="file-item">
      <span class="file-item-icon">${fileIcon(f.name)}</span>
      <span class="file-item-name" title="${esc(f.name)}">${esc(f.name)}</span>
      <span class="file-item-size">${fmtSize(f.size)}</span>
      <button class="file-item-remove" onclick="removeFile(${i})" title="Remove">✕</button>
    </div>
  `).join('');

  generateBtn.disabled = false;
}

function fileIcon(name) {
  const ext = name.split('.').pop().toLowerCase();
  return { pdf: '📄', xlsx: '📊', xls: '📊', docx: '📝', doc: '📝', txt: '📃', csv: '📊' }[ext] || '📎';
}

function fmtSize(bytes) {
  if (bytes < 1024)       return bytes + ' B';
  if (bytes < 1048576)    return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / 1048576).toFixed(1) + ' MB';
}

function esc(s) {
  return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

// ── Generate CAM ──────────────────────────────────────────────

async function generateCAM() {
  if (selectedFiles.length === 0) return;
  if (currentJobId) {
    if (!confirm('A job is already running. Start a new one?')) return;
    cleanupSSE();
  }

  // Disable controls during run
  generateBtn.disabled = true;
  dropzone.style.pointerEvents = 'none';

  // Show progress card
  progressCard.style.display = 'flex';
  progressLog.innerHTML = '';
  spinner.classList.add('active');
  setBadge('running', 'Processing…');

  // Build multipart form
  const formData = new FormData();
  for (const f of selectedFiles) formData.append('files', f);

  let data;
  try {
    const resp = await fetch('/upload', { method: 'POST', body: formData });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: resp.statusText }));
      throw new Error(err.detail || resp.statusText);
    }
    data = await resp.json();
  } catch (e) {
    appendLog('error', `Upload failed: ${e.message}`);
    spinner.classList.remove('active');
    setBadge('error', 'Error');
    generateBtn.disabled = false;
    dropzone.style.pointerEvents = '';
    return;
  }

  currentJobId = data.job_id;
  appendLog('status', `Job ${currentJobId} started — ${data.files.length} file(s) uploaded to GCS.`);
  appendLog('status', 'Agent session initialising…');

  // Open SSE stream
  connectSSE(currentJobId);
}

// ── SSE ───────────────────────────────────────────────────────

function connectSSE(jobId) {
  if (eventSource) eventSource.close();

  eventSource = new EventSource(`/events/${jobId}`);

  eventSource.onmessage = (e) => {
    let msg;
    try { msg = JSON.parse(e.data); } catch { return; }
    handleSSEEvent(msg);
  };

  eventSource.onerror = () => {
    // If the job completed normally the server closes the stream — that's fine.
    // Only flag as an error when we haven't received a "done" event yet.
    if (jobs_state.status !== 'done') {
      appendLog('error', 'Connection to agent stream lost. Check /status/' + jobId + ' for current state.');
    }
    cleanupSSE();
  };
}

// Lightweight local state mirror (avoids a round-trip for onerror check)
const jobs_state = { status: 'running' };

function handleSSEEvent(msg) {
  switch (msg.type) {
    case 'status':
      appendLog('status', msg.text);
      break;

    case 'progress':
      appendLog('text', msg.text);
      break;

    case 'done':
      jobs_state.status = 'done';
      appendLog('section', '✓ CAM generation complete!');
      spinner.classList.remove('active');
      setBadge('done', 'Done');
      showPDF(currentJobId);
      cleanupSSE();
      generateBtn.disabled = false;
      dropzone.style.pointerEvents = '';
      showToast('CAM PDF ready!');
      break;

    case 'error':
      jobs_state.status = 'error';
      appendLog('error', `Error: ${msg.message}`);
      spinner.classList.remove('active');
      setBadge('error', 'Error');
      cleanupSSE();
      generateBtn.disabled = false;
      dropzone.style.pointerEvents = '';
      showToast('Generation failed — see log for details.');
      break;

    case 'heartbeat':
    default:
      break;
  }
}

function cleanupSSE() {
  if (eventSource) { eventSource.close(); eventSource = null; }
}

// ── Log helpers ───────────────────────────────────────────────

function appendLog(type, text) {
  const span = document.createElement('span');
  span.className = { status: 'log-status', section: 'log-section', error: 'log-error', tool: 'log-tool' }[type] || '';
  span.textContent = text;
  progressLog.appendChild(span);
  // Auto-scroll to bottom
  progressLog.scrollTop = progressLog.scrollHeight;
}

// ── PDF viewer ────────────────────────────────────────────────

function showPDF(jobId) {
  const src = `/pdf/${jobId}`;
  pdfViewer.src = src;
  downloadBtn.href = src;
  downloadBtn.setAttribute('download', `CAM_${jobId}.pdf`);
  pdfLabel.textContent = `Credit Authorization Memo — Job ${jobId}`;
  pdfPlaceholder.style.display = 'none';
  pdfWrapper.style.display    = 'flex';
}

// ── UI helpers ────────────────────────────────────────────────

function setBadge(state, text) {
  statusBadge.textContent = text;
  statusBadge.className = `header-badge ${state}`;
}

let toastTimer;
function showToast(message) {
  toast.textContent = message;
  toast.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove('show'), 4000);
}
