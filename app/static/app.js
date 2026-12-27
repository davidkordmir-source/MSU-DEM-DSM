import { RasterViewer } from './viewer.js';

const $ = id => document.getElementById(id);
const number = (value, digits = 1) => value == null ? '—' : new Intl.NumberFormat('fa-IR', { maximumFractionDigits: digits }).format(value);
const files = { dsm: null, dem: null };
let reference = null;
let aoiFiles = [];
let busy = false;
let completed = false;
let desktopSession = null;
let outputFolder = null;
let activeInput = null;
let lastResult = null;
let outputLoaded = false;
const invalid = new Map();
let pendingJob = null;
const inputPreviews = { dsm: null, dem: null };
const viewer = new RasterViewer($('map-canvas'), $('renderer-status'));

function showError(message) {
  $('error-message').textContent = message;
  $('error-message').hidden = false;
  if ($('error-message').getBoundingClientRect().bottom > window.innerHeight ||
      $('error-message').getBoundingClientRect().top < 0) $('error-message').scrollIntoView({ block: 'center' });
}

function markStale() {
  if (completed) $('stale-notice').hidden = false;
}

// A rejected replacement is not consent to reuse the previous boundary,
// drop the DEM or skip independent validation. Require removal or correction.
function rejectInput(kind, message) {
  if (busy) return;
  if (kind === 'aoi') setAoi([]);
  else if (kind === 'reference') setReference(null);
  else setFile(kind, null);
  invalid.set(kind, message);
  $(kind + '-zone').classList.add('invalid');
  $(kind + '-name').textContent = 'انتخاب نامعتبر';
  $(kind + '-size').textContent = 'فایل درست را انتخاب یا این مورد را حذف کنید.';
  $(kind + '-remove').hidden = false;
  if ($(kind + '-badge')) $(kind + '-badge').textContent = 'نامعتبر';
  showError(message);
}

function acceptInput(kind) {
  invalid.delete(kind);
  $(kind + '-zone').classList.remove('invalid');
  if (invalid.size) showError(invalid.values().next().value);
  else $('error-message').hidden = true;
  markStale();
}

function hideMap(message) {
  viewer.canvas.hidden = true;
  viewer.setComparison(false);
  $('viewer-status').textContent = message;
  $('map-resolution').textContent = 'پیش‌نمایش نقشهٔ ارتفاعی';
  $('grid-info').textContent = 'شبکهٔ مرجع DSM';
  $('empty-state').hidden = false;
  $('compare').disabled = true;
  $('compare').setAttribute('aria-pressed', 'false');
  $('input-preview-status').textContent = '';
  $('height-legend').hidden = false;
  for (const id of ['map-controls','mask-toggle','comparison-labels','mask-legend','decision-legend','aoi-legend']) {
    $(id).hidden = true;
  }
  document.querySelectorAll('[data-input-layer], [data-layer]').forEach(button => button.classList.remove('active'));
}

function startStaging(kind, file) {
  const promise = file.localToken ? Promise.resolve(file.localToken) : stageInput(file);
  file.ready = promise;
  promise.then(token => requestInputPreview(kind, file, token), () => {
    // Do not permanently cache a rejected promise. Retry the selected file
    // on a subsequent Analyze, without starting a second job automatically.
    file.ready = null;
    throw new Error('ارتباط با برنامه قطع شد. برای ارسال مجدد فایل، تحلیل را دوباره اجرا کنید.');
  }).catch(error => {
    if (files[kind] !== file) return;
    $(kind + '-size').textContent = error.message;
    if (activeInput === kind) {
      $('viewer-status').textContent = 'پیش‌نمایش در دسترس نیست';
      $('input-preview-status').textContent = error.message;
    }
  });
  return promise;
}

function setFile(kind, file) {
  if (busy) return;
  if (file && !/\.tiff?$/i.test(file.name)) {
    return rejectInput(kind, 'فایل باید GeoTIFF با پسوند tif یا tiff باشد.');
  }
  if (file && !file.size) return rejectInput(kind, 'فایل انتخاب‌شده خالی است.');
  files[kind]?.controller?.abort();
  files[kind] = file;
  resetDatum();
  if (kind === 'dsm') $('reference-complete').checked = false;
  if (kind === 'dem') {
    $('dem-badge').textContent = file ? 'انتخاب شد' : 'اختیاری';
    $('dem-confirm').hidden = !file;
    document.querySelector('[data-input-layer="dem"]').hidden = !file;
  }
  inputPreviews[kind] = null;
  document.querySelector('[data-input-layer="' + kind + '"]').disabled = true;
  if (file) {
    activeInput = kind;
    hideMap('آماده‌سازی پیش‌نمایش ' + kind.toUpperCase() + '…');
    startStaging(kind, file);
  } else if (activeInput === kind) {
    const other = kind === 'dem' ? 'dsm' : 'dem';
    if (outputLoaded) activateResult('height');
    else if (inputPreviews[other]) activateInput(other);
    else {
      activeInput = files[other] ? other : null;
      hideMap('آمادهٔ دریافت DSM');
    }
  }
  $(kind + '-name').textContent = file?.name || (kind === 'dem' ? 'انتخاب مدل زمین' : 'فایل سطح را انتخاب کنید');
  $(kind + '-name').dir = file ? 'auto' : 'rtl';
  $(kind + '-size').textContent = file ? number(file.size / 1024 ** 2, 2) + ' مگابایت · ' +
    (file.localToken ? 'خواندن مستقیم از دیسک' : 'آماده‌سازی') : 'یا فایل را اینجا رها کنید';
  $(kind + '-zone').classList.toggle('has-file', !!file);
  $(kind + '-remove').hidden = !file;
  if (!file) $(kind + '-file').value = '';
  acceptInput(kind);
}

async function stageInput(file) {
  const form = new FormData();
  form.append('file', file);
  file.controller = new AbortController();
  const info = await responseJSON(await fetch('/api/inputs', { method: 'POST', body: form, signal: file.controller.signal }));
  file.inputToken = info.token;
  return info.token;
}

async function requestInputPreview(kind, file, token) {
  if (files[kind] !== file) return;
  const form = new FormData();
  form.append('token', token);
  const headers = desktopSession ? { 'X-MSU-Session': desktopSession } : {};
  const entry = await responseJSON(await fetch('/api/previews', { method: 'POST', body: form, headers }));
  while (files[kind] === file) {
    const status = await responseJSON(await fetch('/api/previews/' + entry.id));
    if (files[kind] !== file) return;
    if (status.status === 'error') throw new Error(status.message);
    if (status.status === 'complete') {
      await viewer.loadInput(kind, '/api/previews/' + entry.id + '/image.png', status.result.aspect, () => files[kind] === file);
      if (files[kind] !== file) return;
      inputPreviews[kind] = status.result;
      if (!file.localToken) $(kind + '-size').textContent = number(file.size / 1024 ** 2, 2) + ' مگابایت · آمادهٔ پردازش';
      document.querySelector('[data-input-layer="' + kind + '"]').disabled = false;
      if (activeInput === kind && !busy) activateInput(kind);
      return;
    }
    if (activeInput === kind) $('input-preview-status').textContent = 'پیش‌نمایش ' + kind.toUpperCase() + ' · ' + number(status.progress, 0) + '٪';
    await new Promise(resolve => setTimeout(resolve, 350));
  }
}

function activateInput(kind) {
  const info = inputPreviews[kind];
  if (!info) return;
  activeInput = kind;
  viewer.canvas.hidden = false;
  viewer.setLayer('input_' + kind);
  viewer.reset();
  $('empty-state').hidden = true;
  $('map-controls').hidden = false;
  syncDisplay();
  $('aoi-legend').hidden = true;
  $('demo-badge').hidden = true;
  $('viewer-status').textContent = 'ورودی ' + kind.toUpperCase() + ' · ' + files[kind].name;
  $('map-resolution').textContent = number(info.width, 0) + ' × ' + number(info.height, 0) + ' پیکسل';
  $('grid-info').textContent = info.crs;
  $('input-preview-status').textContent = 'اندازهٔ پیکسل در واحد CRS · ' + info.resolution.map(x => number(x, 8)).join(' × ') + ' · ' + info.note + (info.valid_samples ? '' : ' نمونهٔ معتبر در نمای سریع پیدا نشد.');
  document.querySelectorAll('[data-layer]').forEach(button => button.classList.remove('active'));
  document.querySelectorAll('[data-input-layer]').forEach(button => button.classList.toggle('active', button.dataset.inputLayer === kind));
}

function activateResult(layer) {
  if (!outputLoaded) return;
  viewer.canvas.hidden = false;
  $('empty-state').hidden = true;
  $('map-controls').hidden = false;
  activeInput = null;
  if (viewer.layer.startsWith('input_')) viewer.reset();
  viewer.setLayer(layer);
  syncDisplay();
  $('input-preview-status').textContent = layer === 'decision' || viewer.overlay === 'decision'
    ? 'موارد کهربایی را در هر دو سوی آستانه بررسی کنید. جزئیات باریک ممکن است در پیش‌نمایش کوچک‌شده دیده نشوند.'
    : '';
  document.querySelectorAll('[data-input-layer]').forEach(button => button.classList.remove('active'));
  document.querySelectorAll('[data-layer]').forEach(button => button.classList.toggle('active', button.dataset.layer === layer));
  if (lastResult) {
    const result = lastResult.result;
    $('grid-info').textContent = result.grid.crs;
    $('map-resolution').textContent = number(result.grid.width, 0) + ' × ' + number(result.grid.height, 0) + ' پیکسل · نتیجهٔ استخراج';
    const condition = (result.comparison === '>=' ? 'دست‌کم ' : 'بیش از ') + number(result.threshold_m, 6) + ' متر';
    $('viewer-status').textContent = ({
      ground: 'زمین تخمینی · ارتفاع مطلق بر حسب متر',
      decision: 'بازبینی · ' + condition,
      surface: 'مدل سطح · شبکهٔ DSM',
    })[layer] || 'ارتفاع از زمین · ' + condition;
    $('aoi-legend').hidden = !result.aoi;
    $('demo-badge').hidden = !lastResult.demo;
  }
}

function syncDisplay() {
  const input = viewer.layer.startsWith('input_');
  const categorical = viewer.layer === 'mask' || viewer.layer === 'decision';
  const review = Boolean(lastResult?.result.decision);
  const overlay = input || categorical ? null : (review && $('show-review').checked ? 'decision' : $('show-mask').checked ? 'mask' : null);
  viewer.setOverlay(overlay);
  $('compare').disabled = input || !lastResult;
  if (input) viewer.setComparison(false);
  $('comparison-labels').hidden = !viewer.compare;
  $('compare').setAttribute('aria-pressed', String(viewer.compare));
  $('comparison-layer').textContent = document.querySelector('[data-layer="' + viewer.layer + '"]')?.textContent || '';
  $('mask-toggle').hidden = input || categorical;
  $('review-toggle').hidden = !review;
  $('mask-legend').hidden = viewer.layer !== 'mask';
  $('decision-legend').hidden = viewer.layer !== 'decision' && overlay !== 'decision';
  $('height-legend').hidden = categorical || overlay === 'decision';
}

function resetDatum() {
  $('datum-confirmed').checked = false;
}

for (const kind of ['dsm', 'dem']) {
  const zone = $(`${kind}-zone`);
  zone.addEventListener('click', async event => {
    if (!desktopSession || busy) return;
    event.preventDefault();
    try {
      const result = await responseJSON(await fetch(`/api/desktop/pick-raster?kind=${kind}`, { method: 'POST', headers: { 'X-MSU-Session': desktopSession } }));
      if (result.file) setFile(kind, result.file);
    } catch (error) { showError(error.message); }
  });
  $(`${kind}-file`).addEventListener('change', event => { if (event.target.files.length) setFile(kind, event.target.files[0]); });
  $(`${kind}-remove`).addEventListener('click', () => setFile(kind, null));
  zone.addEventListener('dragover', event => { event.preventDefault(); if (!busy) zone.classList.add('dragover'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('dragover'));
  zone.addEventListener('drop', event => {
    event.preventDefault();
    zone.classList.remove('dragover');
    if (event.dataTransfer.files.length !== 1) return rejectInput(kind, 'فقط یک فایل ارتفاعی را در این کادر رها کنید.');
    setFile(kind, event.dataTransfer.files[0]);
  });
}

function setReference(file) {
  if (busy) return;
  if (file?.size > 32 * 1024 ** 2) {
    return rejectInput('reference', 'حجم فایل مرجع باید حداکثر ۳۲ مگابایت باشد.');
  }
  if (file && (!/\.csv$/i.test(file.name) || !file.size)) {
    return rejectInput('reference', 'دادهٔ مرجع باید یک فایل CSV غیرخالی باشد.');
  }
  reference = file;
  $('reference-name').textContent = file?.name || 'انتخاب دادهٔ مرجع';
  $('reference-name').dir = file ? 'auto' : 'rtl';
  $('reference-size').textContent = file ? number(file.size / 1024, 2) + ' کیلوبایت' : 'یا فایل CSV را اینجا رها کنید';
  $('reference-badge').textContent = file ? 'انتخاب شد' : 'اختیاری';
  $('reference-remove').hidden = !file;
  $('inventory-check').hidden = !file;
  $('reference-complete').checked = false;
  $('reference-zone').classList.toggle('has-file', !!file);
  if (!file) $('reference-file').value = '';
  acceptInput('reference');
}

$('reference-file').addEventListener('change', event => {
  if (event.target.files.length) setReference(event.target.files[0]);
});
$('reference-remove').addEventListener('click', () => setReference(null));
$('reference-zone').addEventListener('dragover', event => {
  event.preventDefault();
  if (!busy) $('reference-zone').classList.add('dragover');
});
$('reference-zone').addEventListener('dragleave', () => $('reference-zone').classList.remove('dragover'));
$('reference-zone').addEventListener('drop', event => {
  event.preventDefault();
  $('reference-zone').classList.remove('dragover');
  if (event.dataTransfer.files.length !== 1) return rejectInput('reference', 'یک فایل مرجع انتخاب کنید.');
  setReference(event.dataTransfer.files[0]);
});

function setAoi(inputFiles) {
  if (busy) return;
  const selected = Array.from(inputFiles || []);
  const extensions = selected.map(file => file.name.split('.').pop().toLowerCase());
  if (extensions.some(ext => !['zip', 'shp', 'shx', 'dbf', 'prj', 'cpg'].includes(ext)) || selected.length > 8) {
    return rejectInput('aoi', 'یک ZIP یا فایل‌های SHP، SHX، DBF و PRJ یک لایه را انتخاب کنید.');
  }
  if (selected.some(file => !file.size) || selected.reduce((sum, file) => sum + file.size, 0) > 50 * 1024 ** 2) {
    return rejectInput('aoi', 'فایل‌های محدوده باید غیرخالی و در مجموع کمتر از ۵۰ مگابایت باشند.');
  }
  if (extensions.includes('zip') && selected.length !== 1) {
    return rejectInput('aoi', 'ZIP محدوده را به‌تنهایی انتخاب کنید.');
  }
  aoiFiles = selected;
  $('reference-complete').checked = false;
  $('aoi-name').textContent = selected.length ? (selected.find(file => /\.(shp|zip)$/i.test(file.name)) || selected[0]).name : 'انتخاب مرز محدوده';
  $('aoi-name').dir = selected.length ? 'auto' : 'rtl';
  $('aoi-size').textContent = selected.length ? `${number(selected.length, 0)} فایل · ${number(selected.reduce((sum, file) => sum + file.size, 0) / 1024 ** 2, 2)} مگابایت` : 'ZIP یا اجزای شیپ‌فایل · حداکثر ۵۰ مگابایت';
  $('aoi-remove').hidden = !selected.length;
  $('aoi-zone').classList.toggle('has-file', !!selected.length);
  if (!selected.length) $('aoi-files').value = '';
  acceptInput('aoi');
}
$('aoi-files').addEventListener('change', event => setAoi(event.target.files));
$('aoi-remove').addEventListener('click', () => setAoi([]));
$('aoi-zone').addEventListener('dragover', event => { event.preventDefault(); if (!busy) $('aoi-zone').classList.add('dragover'); });
$('aoi-zone').addEventListener('dragleave', () => $('aoi-zone').classList.remove('dragover'));
$('aoi-zone').addEventListener('drop', event => { event.preventDefault(); $('aoi-zone').classList.remove('dragover'); setAoi(event.dataTransfer.files); });

$('choose-output').addEventListener('click', async () => {
  if (busy) return;
  try {
    const result = await responseJSON(await fetch('/api/desktop/pick-output', { method: 'POST', headers: { 'X-MSU-Session': desktopSession } }));
    if (result.folder) {
      outputFolder = result.folder;
      $('output-path').textContent = result.folder.path;
      $('output-space').textContent = number(result.folder.free_bytes / 1024 ** 3, 1) + ' گیگابایت فضای آزاد · نتایج در زیرپوشهٔ جدا ذخیره می‌شوند';
    }
  } catch (error) { showError(error.message); }
});

function syncThreshold(value) {
  if (!Number.isFinite(value)) return;
  $('threshold').value = Math.max(0, value);
  $('threshold-range').value = Math.min(150, Math.max(0, value));
  markStale();
}
$('threshold-range').addEventListener('input', event => syncThreshold(Number(event.target.value)));
$('threshold').addEventListener('input', event => {
  $('threshold-range').value = Math.min(150, Math.max(0, Number(event.target.value)));
  markStale();
});
$('decrease').addEventListener('click', () => syncThreshold(Number($('threshold').value) - 1));
$('increase').addEventListener('click', () => syncThreshold(Number($('threshold').value) + 1));
for (const id of ['dsm-unit', 'dem-unit']) $(id).addEventListener('change', resetDatum);
for (const id of ['threshold', 'threshold-range', 'inclusive', 'increase', 'decrease']) {
  $(id).addEventListener(['increase', 'decrease'].includes(id) ? 'click' : 'input', () => { $('reference-complete').checked = false; });
}
for (const id of ['inclusive', 'dsm-unit', 'dem-unit', 'datum-confirmed', 'review-margin', 'reference-complete', 'ground-profile', 'max-object-width', 'ground-grid']) {
  $(id).addEventListener('input', markStale);
}

function setBusy(value) {
  busy = value;
  $('form-fields').disabled = value;
  $('demo-button').disabled = value;
  $('empty-demo').disabled = value;
  $('processing-overlay').hidden = !value;
  $('analysis-form').setAttribute('aria-busy', String(value));
  $('retry-preview').disabled = value;
  if (!value) {
    pendingJob = null;
    $('cancel-job').hidden = true;
    $('cancel-status').textContent = '';
  }
}

function updateProgress(pct, message) {
  $('progress-message').textContent = message;
  $('progress-bar').style.width = `${Math.max(0, Math.min(100, pct))}%`;
  $('progress-label').textContent = `${number(pct, 0)}٪`;
}

async function responseJSON(response) {
  const payload = await response.json();
  if (!response.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : 'درخواست معتبر نیست؛ فایل‌ها و تنظیمات را بررسی کنید.');
  return payload;
}

function upload(form) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open('POST', '/api/jobs');
    if (desktopSession) request.setRequestHeader('X-MSU-Session', desktopSession);
    request.responseType = 'json';
    request.upload.onprogress = event => {
      if (event.lengthComputable) updateProgress(Math.round(event.loaded / event.total * 100), 'ارسال فایل‌های ارتفاعی');
    };
    request.onerror = () => reject(new Error('ارتباط با سرور قطع شد؛ اتصال را بررسی و دوباره تلاش کنید.'));
    request.onload = () => {
      if (request.status >= 200 && request.status < 300) resolve(request.response);
      else reject(new Error(typeof request.response?.detail === 'string' ? request.response.detail : 'بارگذاری انجام نشد؛ فایل‌ها را بررسی کنید.'));
    };
    request.send(form);
  });
}

function remembered(key) {
  try {
    const id = sessionStorage.getItem(key);
    if (id && /^[a-f0-9]{32}$/.test(id)) return id;
  } catch { /* Storage can be disabled, so do not depend on it to run jobs. */ }
  return null;
}

function remember(key, id) {
  try {
    if (id) sessionStorage.setItem(key, id);
    else sessionStorage.removeItem(key);
  } catch { /* The current result remains usable without refresh recovery. */ }
}

$('cancel-job').addEventListener('click', async () => {
  const id = pendingJob;
  if (!id || $('cancel-job').disabled) return;
  $('cancel-job').disabled = true;
  $('cancel-status').textContent = 'درخواست لغو در حال ارسال است…';
  try {
    const result = await responseJSON(await fetch('/api/jobs/' + id + '/cancel', {method: 'POST'}));
    if (pendingJob === id) $('cancel-status').textContent = result.message || 'منتظر توقف پردازش…';
  } catch (error) {
    if (pendingJob !== id) return;
    $('cancel-status').textContent = error.message;
    $('cancel-job').disabled = false;
  }
});

async function poll(id) {
  pendingJob = id;
  $('cancel-job').hidden = false;
  $('cancel-job').disabled = false;
  let failures = 0;
  while (true) {
    let job;
    try {
      const response = await fetch(`/api/jobs/${id}`, { cache: 'no-store' });
      if (response.status === 404) {
        // An expired job cannot be recovered by polling the same ID.
        pendingJob = null;
        $('cancel-job').hidden = true;
        if (remembered('msu-finished') === id) remember('msu-finished', null);
        remember('msu-job', remembered('msu-finished'));
      }
      job = await responseJSON(response);
      failures = 0;
    } catch (error) {
      if (!pendingJob || ++failures >= 4) throw error;
      await new Promise(resolve => setTimeout(resolve, 1500));
      continue;
    }
    updateProgress(job.progress, job.message);
    if (job.status === 'cancelling') $('cancel-job').disabled = true;
    if (['error', 'cancelled', 'complete'].includes(job.status)) {
      pendingJob = null;
      $('cancel-job').hidden = true;
      $('cancel-status').textContent = '';
      // A failed/cancelled job is terminal. Keep the preceding completed
      // report rather than trying to resume the failed one after refresh.
      if (job.status !== 'complete') {
        remember('msu-job', remembered('msu-finished'));
        throw new Error(job.message || 'پردازش متوقف شد.');
      }
      remember('msu-finished', id);
      return job;
    }
    await new Promise(resolve => setTimeout(resolve, 600));
  }
}

async function run(demo = false) {
  if (busy) return;
  $('error-message').hidden = true;
  const threshold = Number($('threshold').value);
  if (!$('threshold').value.trim() || !Number.isFinite(threshold) || threshold < 0) {
    showError('یک آستانهٔ نامنفی و معتبر بر حسب متر وارد کنید.');
    $('threshold').focus();
    return;
  }
  if (!demo && invalid.size) {
    const [kind, message] = invalid.entries().next().value;
    if ($(kind + '-options')) $(kind + '-options').open = true;
    showError(message + ' ورودی نامعتبر را حذف یا جایگزین کنید.');
    return;
  }
  if (!demo && !files.dsm) {
    showError('یک فایل DSM انتخاب کنید.');
    $('dsm-file').focus();
    return;
  }
  if (!$('review-margin').reportValidity()) return;
  if (!demo && files.dem && !$('datum-confirmed').checked) {
    $('dem-options').open = true;
    showError('برای استفاده از DEM، هم‌مکانی و مبنای ارتفاعی فایل‌ها را تأیید کنید یا DEM را حذف کنید.');
    $('datum-confirmed').focus();
    return;
  }
  setBusy(true);
  updateProgress(0, demo ? 'آماده‌سازی منطقهٔ نمونه' : 'ارسال فایل‌های ارتفاعی');
  if ($('viewer-card').getBoundingClientRect().top < -100 || window.innerWidth < 681) $('viewer-card').scrollIntoView({ behavior: 'smooth', block: 'start' });
  try {
    let result;
    if (demo) {
      result = await responseJSON(await fetch(`/api/demo?threshold=${encodeURIComponent(threshold)}&inclusive=${$('inclusive').checked}&review_margin=${encodeURIComponent($('review-margin').value)}`, { method: 'POST' }));
    } else {
      const form = new FormData();
      for (const kind of ['dsm', 'dem']) {
        if (!files[kind]) continue;
        await (files[kind].ready || startStaging(kind, files[kind]));
        if (files[kind].localToken || files[kind].inputToken) form.append(`${kind}_token`, files[kind].localToken || files[kind].inputToken);
        else form.append(kind, files[kind]);
      }
      form.append('threshold', threshold);
      form.append('inclusive', $('inclusive').checked);
      form.append('review_margin', $('review-margin').value);
      if (files.dem) {
        form.append('dem_unit', $('dem-unit').value);
        form.append('datum_confirmed', $('datum-confirmed').checked);
      }
      if (reference) {
        form.append('reference', reference);
        form.append('reference_complete', $('reference-complete').checked);
      }
      form.append('dsm_unit', $('dsm-unit').value);
      form.append('ground_profile', $('ground-profile').value);
      form.append('max_object_width', $('max-object-width').value);
      form.append('ground_grid', $('ground-grid').value);
      aoiFiles.forEach(file => form.append('aoi_files', file));
      if (outputFolder) form.append('output_token', outputFolder.token);
      result = await upload(form);
    }
    remember('msu-job', result.id);
    updateProgress(0, 'در صف پردازش');
    const job = await poll(result.id);
    await showResult(job);
  } catch (error) {
    markStale();
    showError(error instanceof TypeError ? 'ارتباط با برنامه قطع شد. ارسال فایل را دوباره امتحان کنید.' :
      error.message || 'پردازش انجام نشد. دوباره تلاش کنید.');
  } finally {
    setBusy(false);
  }
}

$('analysis-form').addEventListener('submit', event => { event.preventDefault(); run(); });
$('demo-button').addEventListener('click', () => run(true));
$('empty-demo').addEventListener('click', () => run(true));

const methodNames = { none: 'بدون بازنمونه‌برداری', bilinear: 'درون‌یابی دوخطی', average: 'میانگین‌گیری', nearest: 'نزدیک‌ترین همسایه' };
const horizontalUnit = unit => ({ metre: 'متر', meter: 'متر', degree: 'درجه', foot: 'فوت', 'US survey foot': 'فوت پیمایشی' })[unit] || unit;
function resolutionLabel(input) { return `${input.resolution.map(x => number(x, 8)).join(' × ')} ${horizontalUnit(input.horizontal_unit)}`; }

function setDetails(id, entries) {
  $(id).replaceChildren(...entries.flatMap(([label, value]) => {
    const dt = document.createElement('dt'), dd = document.createElement('dd');
    dt.textContent = label;
    dd.dir = 'auto';
    dd.textContent = value;
    return [dt, dd];
  }));
}

function showDecisions(result) {
  const review = result.decision;
  const anchor = result.ground_estimation?.anchor;
  $('review-panel').hidden = !review;
  $('open-review').disabled = true;
  for (const id of ['decision', 'provenance', 'uncertainty']) $('download-' + id).hidden = !review;
  if (!review) return;
  for (const code of ['confirmed', 'uncertain', 'unsupported', 'below']) {
    $('count-' + code).textContent = number(review[code + '_pixels'], 0);
  }
  const n = review.uncertain_selected_pixels;
  $('review-note').textContent = 'از موارد نیازمند بازبینی، ' + number(n, 0) + ' پیکسل شرط عددی را دارند و ' +
    number(review.uncertain_pixels - n, 0) + ' پیکسل خارج از انتخاب‌اند. حداقل حاشیهٔ بازبینی ' +
    number(review.review_margin_m, 3) + ' متر است. این دسته‌بندی وضعیت مدل را نشان می‌دهد و سنجش مستقل دقت نیست.';
  $('review-unsupported').textContent = 'پیکسل‌های منتخب با پشتیبانی ناکافی · ' + number(review.unsupported_selected_pixels, 0) +
    '  |  فاقد داده یا خارج محدوده · ' + number(review.nodata_or_outside_pixels, 0);
  const labels = ['منبع نامعلوم', 'زمین احتمالی', 'صفحهٔ محلی', 'پشتیبانی محدود', 'تفسیر نامشخص', 'کمک DEM', 'اختلاف با DEM', 'DEM مستقیم'];
  setDetails('source-counts', (review.provenance_pixels || []).flatMap((value, i) =>
    value ? [[labels[i], number(value, 0) + ' پیکسل']] : []));
  $('anchor-status').hidden = !anchor;
  if (anchor) {
    $('anchor-status').classList.toggle('rejected', anchor.status !== 'active');
    $('anchor-status').textContent = anchor.status === 'active'
      ? 'DEM به‌عنوان مرجع تقریبی بررسی شد. استفاده در ' + number(anchor.used_cells, 0) +
        ' سلول مدل زمین و حفظ تخمین DSM در ' + number(anchor.conflict_cells, 0) + ' سلول دارای اختلاف. جزئیات در رستر منبع تخمین است.'
      : 'DEM در تخمین به کار نرفت. ' + (anchor.reason || 'هشدارهای گزارش را بررسی کنید.');
  }
}

function showValidation(v, demo) {
  $('download-validation').hidden = !v;
  $('validation-results').hidden = !v;
  if (!v) {
    $('validation-status').textContent = demo
      ? 'این نمونه ساختگی است. نتیجهٔ آن معیاری برای دقت روی منطقهٔ شما نیست.'
      : 'مرجع مستقل وارد نشده است. برای اندازه‌گیری بازیابی و خطای ارتفاع، فایل CSV عوارض مرجع را به تحلیل اضافه کنید.';
    return;
  }
  const rate = (x, ci) => x == null ? '—' : number(100 * x, 2) + '٪' +
    (ci ? ' (' + ci.map(value => number(100 * value, 2)).join(' تا ') + '٪)' : '');
  $('validation-status').textContent = number(v.reference_count, 0) + ' عارضهٔ مرجع · ' +
    number(v.positive_count, 0) + ' عارضهٔ مشمول شرط · ' +
    (v.complete ? 'کامل بودن فهرست را کاربر تأیید کرده است.' : 'فهرست کامل تأیید نشده است. دقت تشخیص و مثبت کاذب گزارش نمی‌شود.');
  $('object-metrics').replaceChildren(...[['شرط عددی', v], ['منتخب با پشتیبانی مدل', v.confirmed]].map(([label, scores]) => {
    const tr = document.createElement('tr');
    for (const value of [
      label, number(scores.prediction_count, 0), number(scores.matched_count, 0), number(scores.missed_count, 0),
      number(scores.false_positives, 0), rate(scores.recall, scores.recall_ci95), rate(scores.precision, scores.precision_ci95)
    ]) {
      const td = document.createElement('td');
      td.textContent = value;
      tr.append(td);
    }
    return tr;
  }));
  $('validation-note').textContent = 'بازیابی سهم عوارض مرجع مشمول شرط است که پیدا شده‌اند. دقت تشخیص سهم منتخب‌های منطبق با مرجع است. بازه‌های داخل پرانتز برآورد ۹۵٪ ویلسون با فرض استقلال عوارض‌اند. نزدیکی مکانی می‌تواند این بازه‌ها را بیش از حد باریک کند. خط تیره یعنی قابل محاسبه نیست.';
  setDetails('height-metrics', [
    ['دارای پوشش کافی', number(v.height_count, 0)],
    ['پوشش ناکافی', number(v.unsupported_count, 0)],
    ['نیازمند بازبینی', number(v.uncertain_count, 0)],
    ['سوگیری (برآورد منهای مرجع)', number(v.bias_m, 3)],
    ['میانگین قدرمطلق خطا (MAE)', number(v.mae_m, 3)],
    ['ریشهٔ میانگین مربعات خطا (RMSE)', number(v.rmse_m, 3)],
    ['سهم خطای حداکثر یک متر', rate(v.within_1m_fraction, v.within_1m_ci95)],
  ]);
  $('height-note').textContent = 'صدک ۹۵ ارتفاع در محدودهٔ هر عارضه با مقدار مستقل مقایسه شده است. حداقل ' +
    number(100 * v.min_supported_coverage, 1) + '٪ پوشش معتبر لازم است. عوارض جامانده با پوشش کافی هم وارد سنجش خطا می‌شوند. این اعداد فقط به همین فهرست مربوط‌اند.';
}

async function showResult(job) {
  const result = job.result;
  lastResult = job;
  $('restore-notice').hidden = true;
  $('history-warning').hidden = !job.message || job.message === 'پردازش کامل شد';
  $('history-warning').textContent = job.message || '';
  showDecisions(result);
  showValidation(result.validation, job.demo);
  $('download-shapefile').href = '/api/jobs/' + job.id + '/files/features.zip';
  $('download-shapefile').hidden = !result.vector;
  $('attribute-preview').hidden = !result.vector;
  $('attribute-count').textContent = result.vector ? number(result.vector.feature_count, 0) + ' عارضه · نمایش حداکثر ۲۰ ردیف' : '';
  $('attribute-rows').replaceChildren(...(result.vector?.sample || []).map(row => {
    const tr = document.createElement('tr');
    for (const name of ['OBJ_ID', 'PIXELS', 'CONF_PX', 'REVIEW_PX', 'UNSUP_PX', 'H_MIN_M', 'H_MAX_M', 'H_MEAN_M', 'AREA_M2', 'GND_SRC', 'WEAK_PX']) {
      const td = document.createElement('td');
      td.textContent = name === 'GND_SRC' ? (row[name] || '—') : number(row[name], 3);
      tr.append(td);
    }
    return tr;
  }));
  $('retention-note').textContent = job.permanent_output ? 'نتایج در ' + job.output_directory + ' ذخیره شدند و خودکار پاک نمی‌شوند.' : 'نتایج موقت تا ۲۴ ساعت نگهداری می‌شوند. خروجی‌های موردنیاز را دریافت کنید.';
  const url = `/api/jobs/${job.id}/files`;
  $('stat-pixels').textContent = number(result.selected_pixels, 0);
  $('stat-percent').textContent = `${number(result.selected_percent)}٪ از پیکسل‌های معتبر`;
  $('stat-area').textContent = number(result.selected_area_m2);
  $('stat-max').textContent = number(result.max_height_m, 2);
  $('stat-mean').textContent = number(result.mean_height_m, 2);
  $('stat-duration').textContent = `پردازش در ${number(result.elapsed_seconds, 2)} ثانیه`;
  $('result-summary').textContent = `${result.comparison === '>=' ? 'بزرگ‌تر یا مساوی' : 'بزرگ‌تر از'} ${number(result.threshold_m, 6)} متر از زمین${result.selected_pixels === 0 ? ' · هیچ پیکسلی انتخاب نشد' : ''}`;
  for (const [id, name] of Object.entries({
    all: 'results.zip', extracted: 'extracted.tif', height: 'height.tif', mask: 'mask.tif', ground: 'ground.tif',
    quality: 'ground_quality.tif', report: 'report.json', decision: 'decision.tif', provenance: 'provenance.tif',
    uncertainty: 'uncertainty.tif', validation: 'validation.csv',
  })) {
    $(`download-${id}`).href = `${url}/${name}`;
    $(`download-${id}`).download = name;
  }
  const anchor = result.ground_estimation?.anchor;
  const entries = [
    ['مبنای زمین', anchor?.status === 'active' ? 'تخمین از DSM با کمک DEM' : result.ground_estimation ? 'تخمین از DSM' : 'DEM'],
    ['فایل سطح', result.inputs.dsm.filename],
    ['واحد ارتفاع DSM', result.inputs.dsm.vertical_unit],
    ['بازنمونه‌برداری زمین', methodNames[result.resampling] || result.resampling],
    ['تفکیک‌پذیری DSM', resolutionLabel(result.inputs.dsm)],
    ['گام مدل زمین', resolutionLabel(result.inputs.ground || result.inputs.dem)],
    ['CRS خروجی', result.grid.crs],
    ['اندازهٔ خروجی', `${number(result.grid.width, 0)} × ${number(result.grid.height, 0)}`],
    ['هسته‌های پردازشی', number(result.resources.cpu_threads, 0)],
    ['محدودهٔ پردازش', result.aoi ? `${result.aoi.layer} · ${number(result.aoi.feature_count, 0)} عارضه` : 'کل DSM'],
  ];
  if (result.ground_estimation) entries.push(['عرض عارضه در مدل', number(result.ground_estimation.max_object_width_m) + ' متر'], ['پیکسل منتخب با پشتیبانی محدود زمین', number(result.weak_selected_pixels, 0)]);
  for (const id of ['ground', 'quality']) $('download-' + id).hidden = !result.ground_estimation;
  if (anchor) {
    entries.push(
      ['فایل DEM', anchor.source?.filename || '—'],
      ['CRS فایل DEM', anchor.source?.crs || '—'],
      ['واحد ارتفاع DEM', anchor.source?.vertical_unit || '—'],
      ['مبنای ارتفاعی ثبت‌شدهٔ DEM', anchor.datum_dem || 'ثبت نشده'],
      ['مبنای ارتفاعی ثبت‌شدهٔ DSM', anchor.datum_dsm || 'ثبت نشده'],
      ['اندازهٔ پیکسل DEM', anchor.resolution_m ? anchor.resolution_m.map(x => number(x, 4)).join(' × ') + ' متر' : '—'],
      ['پوشش DEM در شبکهٔ تخمین', anchor.coverage_percent == null ? '—' : number(anchor.coverage_percent, 2) + '٪'],
      ['نمونه‌های مقایسه', number(anchor.samples, 0)],
      ['اختلاف DEM منهای زمین احتمالی (متر)', number(anchor.bias_m, 3)],
      ['پراکندگی اختلاف (متر)', number(anchor.scatter_m, 3)]
    );
  }
  if (result.aoi) entries.push(['CRS شیپ‌فایل', result.aoi.source_crs]);
  setDetails('alignment-info', entries);
  $('warnings').replaceChildren(...result.warnings.map(warning => {
    const li = document.createElement('li'); li.textContent = warning; return li;
  }));
  const peak = Math.max(...result.histogram.counts, 1);
  $('histogram').replaceChildren(...result.histogram.labels.map((label, index) => {
    const col = document.createElement('div'), bar = document.createElement('div'), text = document.createElement('span');
    col.className = 'bar-column'; bar.className = 'bar'; text.className = 'bar-label';
    bar.style.height = `${result.histogram.counts[index] / peak * 75}px`;
    bar.title = `${label} متر: ${number(result.histogram.counts[index], 0)} پیکسل`;
    bar.setAttribute('aria-label', bar.title);
    text.textContent = label;
    col.append(bar, text); return col;
  }));
  $('demo-badge').hidden = !job.demo;
  $('aoi-legend').hidden = !result.aoi;
  $('grid-info').textContent = result.grid.crs;
  $('map-resolution').textContent = `${number(result.grid.width, 0)} × ${number(result.grid.height, 0)} پیکسل · پیش‌نمایش کاهش‌یافته`;
  $('viewer-status').textContent = `ارتفاع از زمین ${result.comparison === '>=' ? '≥' : '>'} ${number(result.threshold_m, 6)} متر`;
  $('result-details').hidden = false;
  $('stale-notice').hidden = true;
  completed = true;
  await loadResultMap(job);
}

// Associate a map only after every image for this job has loaded. Failed
// downloads must never expose layers belonging to a preceding report.
async function loadResultMap(job) {
  const result = job.result;
  activeInput = null;
  outputLoaded = false;
  $('retry-preview').hidden = true;
  $('open-review').disabled = true;
  document.querySelectorAll('[data-layer]').forEach(button => { button.disabled = true; });
  try {
    viewer.setComparison(false);
    await viewer.load('/api/jobs/' + job.id + '/files', !!result.ground_estimation, !!result.decision);
    outputLoaded = true;
    activateResult('height');
    $('empty-state').hidden = true;
    $('map-controls').hidden = false;
    $('open-review').disabled = false;
    document.querySelectorAll('[data-layer]').forEach(button => {
      button.disabled = (button.dataset.layer === 'ground' && !result.ground_estimation) ||
        (button.dataset.layer === 'decision' && !result.decision);
    });
  } catch (error) {
    hideMap('پیش‌نمایش نتیجه در دسترس نیست');
    $('retry-preview').hidden = false;
    showError(error.message);
  }
}

$('retry-preview').addEventListener('click', async () => {
  if (busy || !lastResult) return;
  setBusy(true);
  updateProgress(0, 'دریافت نقشه از نتیجهٔ ذخیره‌شده');
  $('error-message').hidden = true;
  try { await loadResultMap(lastResult); }
  finally { setBusy(false); }
});

document.querySelectorAll('[data-layer]').forEach(button => button.addEventListener('click', () => {
  activateResult(button.dataset.layer);
}));
document.querySelectorAll('[data-input-layer]').forEach(button => button.addEventListener('click', () => activateInput(button.dataset.inputLayer)));
for (const id of ['show-mask', 'show-review']) {
  $(id).addEventListener('change', event => {
    if (event.target.checked) $(id === 'show-mask' ? 'show-review' : 'show-mask').checked = false;
    activateResult(viewer.layer);
  });
}
$('compare').addEventListener('click', () => {
  viewer.setComparison(!viewer.compare);
  syncDisplay();
});
$('open-review').addEventListener('click', () => {
  activateResult('decision');
  viewer.setComparison(true);
  syncDisplay();
  $('viewer-card').scrollIntoView({ block: 'center' });
});
$('zoom-in').addEventListener('click', () => viewer.zoomBy(1.4));
$('zoom-out').addEventListener('click', () => viewer.zoomBy(1 / 1.4));
$('reset-view').addEventListener('click', () => viewer.reset());
$('fullscreen').addEventListener('click', async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else if ($('viewer-card').requestFullscreen) await $('viewer-card').requestFullscreen();
  } catch { showError('نمایش تمام‌صفحه در این مرورگر در دسترس نیست.'); }
});
$('help-button').addEventListener('click', () => $('help-dialog').showModal());
$('close-help').addEventListener('click', () => $('help-dialog').close());
$('help-dialog').addEventListener('click', event => { if (event.target === $('help-dialog')) $('help-dialog').close(); });

fetch('/api/health').then(responseJSON).then(info => {
  $('hardware-status').textContent = `${number(info.resources.cpu_threads, 0)} هسته · ${number(info.resources.gdal_cache_mb / 1024, 1)} گیگابایت کش`;
  desktopSession = info.desktop_session;
  $('desktop-exit').hidden = !desktopSession;
  $('output-settings').hidden = !desktopSession;
}).catch(() => { $('hardware-status').textContent = 'ارتباط با سرور در دسترس نیست'; });

$('desktop-exit').addEventListener('click', async () => {
  if (busy && !window.confirm('پردازش هنوز در حال انجام است. از برنامه خارج می‌شوید؟')) return;
  try {
    await responseJSON(await fetch('/api/desktop/exit', { method: 'POST', headers: { 'X-MSU-Session': desktopSession } }));
    document.body.replaceChildren(Object.assign(document.createElement('p'), { textContent: 'برنامه بسته شد. می‌توانید این پنجره را ببندید.' }));
    window.close();
  } catch { showError('خروج انجام نشد؛ دوباره تلاش کنید.'); }
});

// Restore settings from the actual report, never file handles, paths or approvals.
async function resume(id) {
  setBusy(true);
  updateProgress(0, 'بازیابی پردازش قبلی');
  try {
    let job;
    try {
      job = await poll(id);
    } catch (error) {
      const previous = remembered('msu-finished');
      if (!previous || previous === id || pendingJob) throw error;
      job = await poll(previous);
      showError(error.message);
    }
    const { result } = job;
    const model = result.ground_estimation;
    syncThreshold(result.threshold_m);
    $('review-margin').value = result.decision?.review_margin_m ?? 2;
    $('inclusive').checked = result.comparison === '>=';
    $('dsm-unit').value = result.inputs.dsm.vertical_unit;
    $('dem-unit').value = model?.anchor?.source?.vertical_unit ?? 'm';
    $('ground-profile').value = model?.profile ?? 'urban';
    $('max-object-width').value = model?.max_object_width_m ?? 200;
    $('ground-grid').value = model?.requested_grid_m ?? 2;
    resetDatum();
    $('reference-complete').checked = false;
    await showResult(job);
    $('restore-notice').hidden = false;
  } catch (error) {
    showError(error.message);
  } finally {
    setBusy(false);
  }
}
const savedJob = remembered('msu-job');
if (savedJob) resume(savedJob);
