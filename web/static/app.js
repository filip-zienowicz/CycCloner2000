'use strict';
const $ = id => document.getElementById(id);
const active = job => ['queued', 'running', 'cancelling'].includes(job.status);
const labels = {queued: 'W kolejce', running: 'W trakcie', cancelling: 'Anulowanie', success: 'OK', error: 'BŁĄD'};
let state = {disks: [], jobs: [], images: []};
let selected = new Set(), loggedIn = false, polling = false, dataCurrent = true;
let usbSelected = new Set(), usbSubmitting = false;
const jobKind = job => ({clone: 'Kopia', restore: 'Wgranie', usb: 'Pendrive'}[job.kind] || job.kind);
const size = n => !n ? '—' : `${(n / 1e9).toLocaleString('pl-PL', {maximumFractionDigits: 1})} GB`;
const duration = j => {
  const seconds = Math.max(0, Math.floor((j.finished || state.now) - (j.started || j.created)));
  return `${Math.floor(seconds / 3600)}:${String(Math.floor(seconds / 60) % 60).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
};
const node = (tag, text, cls) => {const e = document.createElement(tag); if (text !== undefined) e.textContent = text; if (cls) e.className = cls; return e;};
const text = (element, value) => {if (element.textContent !== String(value)) element.textContent = value;};
const badge = (element, label, tone) => {text(element, label); element.className = `badge ${tone}`;};
function usbError(message) {text($('usb-error'), message || ''); $('usb-error').hidden = !message;}
function notice(message) {text($('notice'), message); $('notice').hidden = !message;}
async function api(url, method = 'GET', body) {
  const response = await fetch(url, {method, credentials: 'same-origin', headers: {'Content-Type': 'application/json', 'X-CYC-Request': '1'}, body: body === undefined ? undefined : JSON.stringify(body)});
  let value;
  try {value = await response.json();} catch {throw new Error('Nieprawidłowa odpowiedź serwera');}
  if (response.status === 401 && url !== '/api/login') showLogin();
  if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : 'Nieprawidłowe dane formularza');
  return value;
}
function showLogin() {loggedIn = false; selected.clear(); usbSelected.clear(); $('dashboard').hidden = true; $('login-view').hidden = false;}
function showDashboard() {loggedIn = true; $('dashboard').hidden = false; $('login-view').hidden = true;}
function confirmAction(title, description, lines = '') {
  return new Promise(resolve => {
    const dialog = $('confirm-dialog');
    text($('confirm-title'), title); text($('confirm-description'), description);
    text($('confirm-list'), lines); $('confirm-list').hidden = !lines; $('confirm-word').value = '';
    dialog.returnValue = '';
    $('confirm-cancel').onclick = () => dialog.close();
    const submit = event => {event.preventDefault(); if ($('confirm-word').value === 'TAK') dialog.close('TAK');};
    dialog.querySelector('form').addEventListener('submit', submit);
    dialog.addEventListener('close', () => {dialog.querySelector('form').removeEventListener('submit', submit); resolve(dialog.returnValue === 'TAK');}, {once: true});
    dialog.showModal(); $('confirm-word').focus();
  });
}
function diskText(d) {return `${d.name} | SERIAL: ${d.serial || 'BRAK'} | ${d.model || 'nieznany model'} | ${size(d.size)} | WWN: ${d.wwn || '—'}`;}
function logLink() {const a = node('a', 'Pełny log'); a.target = '_blank'; a.rel = 'noopener'; return a;}
function setLog(link, job) {link.href = `/api/jobs/${encodeURIComponent(job.id)}/log`;}
function jobTone(job) {return active(job) ? 'info' : job.status === 'success' ? 'success' : 'error';}
function progressView(parent) {
  const image = node('p', '', 'progress-job'), bar = node('progress');
  bar.max = 100; bar.setAttribute('aria-label', 'Postęp zadania');
  const label = node('p', '', 'progress-label'), stage = node('p', '', 'progress-stage');
  const empty = node('span', '—', 'muted');
  parent.append(image, bar, label, stage, empty);
  return {image, bar, label, stage, empty};
}
function updateProgress(view, job) {
  for (const element of [view.image, view.bar, view.label, view.stage]) element.hidden = !job;
  view.empty.hidden = Boolean(job);
  if (!job) return;
  const percent = job.status === 'success' ? 100 : Math.min(100, Math.max(0, Number(job.percent) || 0));
  text(view.image, `${jobKind(job)} · ${job.image}${job.kind === 'usb' ? ` · ${job.filesystem} · ${job.label || '(bez etykiety)'}` : ''}`);
  view.bar.value = percent; view.bar.className = job.status;
  const partition = job.partition ? `partycja ${job.partition}/${job.partitions || '?'}, ` : '';
  text(view.label, `${partition}${percent.toFixed(1)}%`);
  text(view.stage, `${job.stage || labels[job.status]} · ${duration(job)}${job.bytes_copied ? ` · ${job.kind === 'usb' ? 'skopiowano' : 'dd'}: ${size(job.bytes_copied)}` : ''}`);
}
function errorView(columns) {
  const row = node('tr', undefined, 'error-row'), cell = node('td'); cell.colSpan = columns; row.hidden = true;
  const panel = node('div', undefined, 'error-panel'), summary = node('div', undefined, 'error-summary');
  const message = node('p', '', 'error-message'), log = logLink();
  summary.append(message, log);
  const details = node('details'), heading = node('summary', 'Ostatnie linie logu i błędy (zwiń / rozwiń)');
  const errors = node('pre', '', 'error-text'), tail = node('pre');
  details.append(heading, errors, tail); panel.append(summary, details); cell.append(panel); row.append(cell);
  return {row, message, log, details, errors, tail, jobId: null};
}
function updateError(view, job) {
  const failed = job && (job.status === 'error' || job.error);
  view.row.hidden = !failed;
  if (!failed) {view.jobId = null; return;}
  if (view.jobId !== job.id) {view.details.open = true; view.jobId = job.id;}
  text(view.message, job.error || 'Błąd procesu'); setLog(view.log, job);
  text(view.errors, (job.errors || []).join('\n')); view.errors.hidden = !job.errors?.length;
  text(view.tail, job.tail?.length ? job.tail.join('\n') : 'Brak ostatnich linii. Otwórz pełny log.');
}
function actionView(parent) {
  const wrap = node('div', undefined, 'actions'), log = logLink(), cancel = node('button', 'Anuluj', 'danger');
  cancel.type = 'button'; wrap.append(log, cancel); parent.append(wrap);
  return {wrap, log, cancel, job: null};
}
function updateActions(view, job) {
  view.job = job; view.wrap.hidden = !job;
  if (!job) return;
  setLog(view.log, job); view.cancel.hidden = !active(job) || job.status === 'cancelling';
  view.cancel.onclick = () => handle(async () => {
    const current = view.job;
    if (await confirmAction('Anulować zadanie?', 'Zapis może pozostać niekompletny.', diskText(current.disk))) {
      await api(`/api/jobs/${encodeURIComponent(current.id)}/cancel`, 'POST', {confirmation: 'TAK'});
    }
  });
}
// Keep rows (including <details>, checkboxes and log scroll positions) across polls.
const tables = new Map();
function reconcile(id, items, keyOf, create, update, columns, emptyMessage) {
  const body = $(id);
  if (!tables.has(id)) tables.set(id, new Map());
  const records = tables.get(id), keys = new Set(items.map(keyOf));
  for (const [key, record] of records) {
    if (!keys.has(key)) {for (const row of record.rows) row.remove(); records.delete(key);}
  }
  body.querySelector('.empty-row')?.remove();
  let cursor = body.firstElementChild;
  for (const item of items) {
    const key = keyOf(item);
    if (!records.has(key)) records.set(key, create());
    const record = records.get(key); update(record, item);
    for (const row of record.rows) {
      if (row !== cursor) body.insertBefore(row, cursor);
      cursor = row.nextElementSibling;
    }
  }
  if (!items.length) {
    const row = node('tr', undefined, 'empty-row'), cell = node('td', emptyMessage, 'empty');
    cell.colSpan = columns; row.append(cell); body.append(row);
  }
}
function latestJob(d) {
  return state.jobs.filter(j => d.identity && j.identity === d.identity)
    .sort((a, b) => Number(active(b)) - Number(active(a)) || b.created - a.created || a.id.localeCompare(b.id))[0];
}
async function copySerial(value) {
  try {await navigator.clipboard.writeText(value);} catch {
    notice('Kopiowanie jest niedostępne. Zaznacz numer seryjny i skopiuj go skrótem Ctrl+C (⌘C).');
  }
}
function createDisk() {
  const row = node('tr'), cells = Array.from({length: 9}, () => node('td')); row.append(...cells);
  const checkbox = node('input', undefined, 'disk-select'); checkbox.type = 'checkbox'; cells[0].append(checkbox);
  cells[1].className = 'disk-name'; cells[2].className = 'serial-cell';
  const serial = node('code', '', 'serial'), copy = node('button', 'Kopiuj', 'copy-serial'); copy.type = 'button'; cells[2].append(serial, copy);
  cells[3].className = 'model-cell'; cells[4].className = 'size-cell';
  const smart = node('span', '', 'badge'), status = node('span', '', 'badge'); cells[5].append(smart); cells[6].append(status);
  cells[7].className = 'progress-cell'; const progress = progressView(cells[7]), actions = actionView(cells[8]);
  const error = errorView(9);
  const record = {row, cells, checkbox, serial, copy, smart, status, progress, actions, error, rows: [row, error.row], disk: null};
  checkbox.onchange = () => {
    const d = record.disk;
    if (!dataCurrent || !d.selectable) {checkbox.checked = false; return;}
    checkbox.checked ? selected.add(d.identity) : selected.delete(d.identity);
    row.classList.toggle('selected', checkbox.checked); updateSelection();
  };
  copy.onclick = async () => {await copySerial(record.disk.serial);};
  return record;
}
function updateDisk(view, d) {
  view.disk = d;
  const job = latestJob(d), failed = job?.status === 'error';
  view.row.className = `disk-row${failed ? ' error' : ''}${selected.has(d.identity) ? ' selected' : ''}`;
  view.row.dataset.disk = d.name;
  view.checkbox.disabled = !d.selectable || !dataCurrent; view.checkbox.checked = selected.has(d.identity);
  view.checkbox.setAttribute('aria-label', `Wybierz ${d.name}, SERIAL: ${d.serial || 'BRAK'}`);
  text(view.cells[1], d.name); text(view.serial, d.serial || 'BRAK'); view.copy.hidden = !d.serial;
  view.copy.setAttribute('aria-label', `Kopiuj numer seryjny ${d.name}`);
  text(view.cells[3], d.model || '—'); text(view.cells[4], size(d.size));
  view.cells[1].title = `WWN: ${d.wwn || '—'}`;
  const smart = String(d.smart || 'Nieznany');
  badge(view.smart, smart, /^(passed|ok)$/i.test(smart) ? 'success' : /fail|bad|błąd/i.test(smart) ? 'error' : 'neutral');
  if (d.blocked_reason && (d.blocked_reason !== 'ZAJĘTY' || !job || !active(job))) {
    badge(view.status, `Zablokowany: ${d.blocked_reason}`, d.blocked_reason === 'SYSTEMOWY' ? 'neutral' : 'warning');
  } else if (job) {
    badge(view.status, active(job) ? 'W trakcie' : labels[job.status], jobTone(job));
  } else {badge(view.status, d.selectable ? 'Wolny' : 'Zablokowany', 'neutral');}
  updateProgress(view.progress, job); updateActions(view.actions, job); updateError(view.error, job);
}
function sortedDisks() {
  return [...state.disks].sort((a, b) => a.name.localeCompare(b.name, 'en', {numeric: true}) || a.identity.localeCompare(b.identity));
}
function renderDisks() {
  reconcile('disks', sortedDisks(), d => `${d.identity}\0${d.path || d.name}`, createDisk, updateDisk, 9, 'Nie wykryto dysków.');
  text($('disk-count'), `${state.disks.length} dysków · ${state.disks.filter(d => d.selectable).length} dostępnych`);
}
function updateSelection() {
  text($('restore-button'), `Wgraj na wybrane (${selected.size})`);
  text($('selected-count'), `Zaznaczono: ${selected.size}`);
  $('restore-button').disabled = !selected.size || !dataCurrent;
  $('select-free').disabled = !dataCurrent;
}
function setOptions(select, options, placeholder) {
  const old = select.value;
  // Avoid replacing an open select every two seconds.
  const key = JSON.stringify(options);
  if (select.dataset.options === key || document.activeElement === select) return;
  select.dataset.options = key; select.replaceChildren(new Option(placeholder, ''));
  for (const [value, label] of options) select.add(new Option(label, value));
  if (options.some(([value]) => value === old)) select.value = old;
}
function imageDetails() {
  const image = state.images.find(i => i.name === $('image').value);
  text($('image-details'), image ? `${image.os} / ${image.boot} · wymagany dysk ≥ ${size(image.required_bytes)}. Zaznacz cele poniżej.` : 'Zaznacz dyski docelowe na liście poniżej.');
}
function labelProblem(body) {
  const label = body.label.replaceAll('{n}', String(body.start)).trim();
  if (!label) return '';
  if (body.filesystem === 'fat32' && (label.length > 11 || /[^\x20-\x7e]|["*+,./:;<=>?\[\\\]|]/.test(label)))
    return `Etykieta „${label}” nie zmieści się na FAT32 (maks. 11 znaków ASCII, bez / . , : itp.). Wybierz NTFS albo skróć etykietę.`;
  if (body.filesystem === 'exfat' && label.length > 15) return `Etykieta „${label}” za długa dla exFAT (maks. 15 znaków). Wybierz NTFS.`;
  if (body.filesystem === 'ntfs' && label.length > 32) return `Etykieta „${label}” za długa dla NTFS (maks. 32 znaki).`;
  return '';
}
function usbBody() {
  return {package: $('usb-package').value || null, filesystem: $('usb-filesystem').value,
    label: $('usb-label').value, start: Number($('usb-start').value), disks: [...usbSelected]};
}
function updateUsbSelection() {
  text($('usb-prepare'), `Przygotuj (${usbSelected.size})`);
  $('usb-prepare').disabled = !usbSelected.size || !dataCurrent || usbSubmitting;
  const body = usbBody();
  usbError(labelProblem(body));
  text($('usb-preview'), [...usbSelected].map((id, i) => {
    const disk = (state.usb_disks || []).find(d => d.identity === id);
    let label = body.label.replaceAll('{n}', String(body.start + i)).trim();
    if (body.filesystem === 'fat32') label = label.toUpperCase();
    return `${i + 1}. ${disk?.name} · SERIAL: ${disk?.serial || 'BRAK'} → ${label || '⚠ BEZ ETYKIETY (pole Etykieta jest puste)'}`;
  }).join('\n'));
  const pack = (state.packages || []).find(p => p.name === body.package);
  text($('usb-package-details'), pack ? `${pack.name} · ${pack.size.toLocaleString('pl-PL')} B · pliki: ${pack.files} · największy plik: ${pack.largest_file.toLocaleString('pl-PL')} B${pack.error ? ` · BŁĄD: ${pack.error}` : ''}` : '(pusta — tylko sformatuj)');
}
function createUsbDisk() {
  const row = node('tr'), cells = Array.from({length: 9}, () => node('td')); row.append(...cells);
  const checkbox = node('input', undefined, 'disk-select'); checkbox.type = 'checkbox'; cells[0].append(checkbox);
  cells[1].className = 'disk-name'; cells[2].className = 'serial';
  const status = node('span', '', 'badge'); cells[6].append(status);
  const progress = progressView(cells[7]), actions = actionView(cells[8]), error = errorView(9);
  const view = {row, cells, checkbox, status, progress, actions, error, rows: [row, error.row], disk: null};
  checkbox.onchange = () => {
    if (checkbox.checked) usbSelected.add(view.disk.identity); else usbSelected.delete(view.disk.identity);
    updateUsbSelection();
  };
  return view;
}
function updateUsbDisk(view, disk) {
  view.disk = disk; view.row.dataset.usb = disk.name;
  const job = state.jobs.filter(j => j.kind === 'usb' && j.identity === disk.identity)
    .sort((a, b) => Number(active(b)) - Number(active(a)) || b.created - a.created)[0];
  view.checkbox.checked = usbSelected.has(disk.identity);
  view.checkbox.disabled = !disk.selectable || !dataCurrent || usbSubmitting;
  view.checkbox.setAttribute('aria-label', `Wybierz pendrive ${disk.name}, SERIAL: ${disk.serial || 'BRAK'}`);
  [disk.name, disk.serial || 'BRAK', disk.model || '—', size(disk.size), (disk.labels || []).join(', ') || '—']
    .forEach((value, i) => text(view.cells[i + 1], value));
  badge(view.status, disk.blocked_reason || (job ? labels[job.status] : 'Wolny'), job ? jobTone(job) : 'neutral');
  updateProgress(view.progress, job); updateActions(view.actions, job); updateError(view.error, job);
}
function renderUsb() {
  const disks = [...(state.usb_disks || [])].sort((a, b) => a.name.localeCompare(b.name, 'en', {numeric: true}));
  const available = new Set(disks.filter(d => d.selectable).map(d => d.identity));
  usbSelected = new Set([...usbSelected].filter(id => available.has(id)));
  reconcile('usb-disks', disks, d => `${d.identity}\0${d.path}`, createUsbDisk, updateUsbDisk, 9, 'Nie wykryto dostępnych pendrive’ów USB.');
  setOptions($('usb-package'), (state.packages || []).filter(p => !p.error).map(p => [p.name, `${p.name} · ${p.size} B · pliki: ${p.files} · max: ${p.largest_file} B`]), '(pusta — tylko sformatuj)');
  updateUsbSelection();
}
function createJob() {
  const row = node('tr'), cells = Array.from({length: 8}, () => node('td')); row.append(...cells);
  cells[0].className = 'time-cell'; cells[2].className = 'image-name'; cells[3].className = 'job-disk'; cells[5].className = 'duration-cell'; cells[6].className = 'progress-cell';
  const name = node('strong'), serial = node('small', '', 'serial'); cells[3].append(name, serial);
  const status = node('span', '', 'badge'), exit = node('small', '', 'muted'); cells[4].append(status, exit);
  const progress = progressView(cells[6]), actions = actionView(cells[7]), error = errorView(8);
  return {row, cells, name, serial, status, exit, progress, actions, error, rows: [row, error.row]};
}
function updateJob(view, job) {
  view.row.className = `job-row ${job.status}`;
  text(view.cells[0], new Date(job.created * 1000).toLocaleString('pl-PL'));
  text(view.cells[1], jobKind(job)); text(view.cells[2], job.image);
  text(view.name, job.disk.name); text(view.serial, job.disk.serial || 'BRAK SERIAL'); view.cells[3].title = diskText(job.disk);
  badge(view.status, labels[job.status] || job.status, jobTone(job));
  text(view.exit, `Kod: ${job.exit_code ?? '—'}`); text(view.cells[5], duration(job));
  updateProgress(view.progress, job); updateActions(view.actions, job); updateError(view.error, job);
}
function createImage() {
  const row = node('tr'), cells = Array.from({length: 8}, () => node('td')); row.append(...cells);
  cells[0].className = 'image-name'; cells[4].className = 'size-cell'; cells[5].className = 'size-cell';
  const status = node('span', '', 'badge'), remove = node('button', 'Usuń', 'danger'); remove.type = 'button'; cells[6].append(status); cells[7].append(remove);
  return {cells, status, remove, rows: [row]};
}
function updateImage(view, image) {
  [image.name, image.date || '—', image.os || '—', image.boot || '—', size(image.disk_bytes), size(image.required_bytes)].forEach((value, i) => text(view.cells[i], value));
  badge(view.status, image.restorable ? 'Kompletny' : 'Niekompletny', image.restorable ? 'success' : 'warning');
  view.remove.disabled = state.jobs.some(j => j.kind !== 'usb' && j.image === image.name && active(j));
  view.remove.setAttribute('aria-label', `Usuń obraz ${image.name}`);
  view.remove.onclick = () => handle(async () => {
    if (await confirmAction('Usunąć obraz?', 'Cała kopia zostanie trwale usunięta.', image.name)) {
      await api(`/api/images/${encodeURIComponent(image.name)}`, 'DELETE', {confirmation: 'TAK'});
    }
  });
}
function render() {
  // Updating text or inserting a disk must not move the operator's viewport.
  const position = {x: window.scrollX, y: window.scrollY};
  const scrolls = [...document.querySelectorAll('.table-scroll, .error-panel pre')].map(element => [element, element.scrollLeft, element.scrollTop]);
  const available = new Set(state.disks.filter(d => d.selectable).map(d => d.identity));
  selected = new Set([...selected].filter(id => available.has(id)));
  renderDisks(); updateSelection(); renderUsb();
  setOptions($('source'), sortedDisks().filter(d => d.selectable).map(d => [d.identity, diskText(d)]), 'Wybierz dysk źródłowy');
  setOptions($('image'), state.images.filter(i => i.restorable && !state.jobs.some(j => active(j) && j.kind === 'clone' && j.image === i.name)).map(i => [i.name, `${i.name} (${i.os}, ${size(i.required_bytes)})`]), 'Wybierz obraz');
  imageDetails();
  reconcile('jobs', state.jobs, j => j.id, createJob, updateJob, 8, 'Brak zadań.');
  text($('queue-info'), `${state.jobs.filter(j => j.status === 'running').length} w trakcie · ${state.jobs.filter(j => j.status === 'queued').length} w kolejce · limit równoległych: ${state.max_parallel}`);
  reconcile('images', state.images, i => i.name, createImage, updateImage, 8, 'Brak obrazów. Utwórz kopię dysku wzorcowego.');
  text($('station'), state.hostname || ''); $('station').hidden = !state.hostname; if (state.hostname) document.title = `${state.hostname} — CycCloner2000`;
  for (const [element, left, top] of scrolls) {element.scrollLeft = left; element.scrollTop = top;}
  if (window.scrollX !== position.x || window.scrollY !== position.y) window.scrollTo(position.x, position.y);
}
async function refresh() {
  state = await api('/api/state'); dataCurrent = true; showDashboard(); render();
  $('connection').textContent = `Połączono · ${new Date().toLocaleTimeString('pl-PL')}`;
  notice([state.inventory_error, state.images_error, state.packages_error].filter(Boolean).join('\n'));
}
async function handle(work) {
  try {await work(); if (loggedIn) await refresh();} catch (error) {notice(error.message);}
}
$('login-form').onsubmit = async event => {
  event.preventDefault(); $('login-error').textContent = '';
  try {await api('/api/login', 'POST', {username: $('username').value, password: $('password').value}); $('password').value = ''; await refresh();} catch (error) {$('login-error').textContent = error.message;}
};
$('logout').onclick = () => handle(async () => {await api('/api/logout', 'POST'); showLogin();});
$('clone-form').onsubmit = event => {event.preventDefault(); handle(async () => {
  const name = $('image-name').value;
  if (name.includes('..')) throw new Error('Nazwa obrazu nie może zawierać ..');
  await api('/api/clone', 'POST', {disk: $('source').value, name}); $('image-name').value = '';
});};
$('restore-form').onsubmit = event => {event.preventDefault(); handle(async () => {
  const image = $('image').value, targets = state.disks.filter(d => selected.has(d.identity) && d.selectable);
  if (!image || !targets.length) throw new Error('Wybierz obraz i dyski docelowe');
  if (await confirmAction('Nadpisać wybrane dyski?', `Obraz: ${image}. Wszystkie dane na poniższych dyskach zostaną zniszczone.`, targets.map(diskText).join('\n'))) {
    await api('/api/restore', 'POST', {image, disks: targets.map(d => d.identity), confirmation: 'TAK'}); selected.clear();
  }
});};
$('select-free').onclick = () => {const image = state.images.find(i => i.name === $('image').value); selected = new Set(state.disks.filter(d => d.selectable && (!image || d.size >= image.required_bytes)).map(d => d.identity)); renderDisks(); updateSelection();};
$('deselect').onclick = () => {selected.clear(); renderDisks(); updateSelection();};
$('rescan').onclick = () => handle(async () => {
  const button = $('rescan'); button.disabled = true; button.textContent = 'Odświeżanie…';
  try {await api('/api/disks/rescan', 'POST', {});} finally {button.disabled = false; button.textContent = '⟳ Odśwież listę dysków';}
});
$('image').onchange = imageDetails;
for (const id of ['usb-filesystem', 'usb-label', 'usb-start']) $(id).oninput = updateUsbSelection;
$('usb-package').oninput = () => {
  // Ustawienia zapisane przy paczce (etykieta, system plików) wpisują się same.
  const pack = (state.packages || []).find(p => p.name === $('usb-package').value);
  const d = pack ? (pack.defaults || {}) : {filesystem: 'fat32', label: 'EGZAMIN-{n}'};
  if (d.filesystem) $('usb-filesystem').value = d.filesystem;
  if (d.label !== undefined) $('usb-label').value = d.label;
  updateUsbSelection();
};
$('usb-form').onsubmit = event => {event.preventDefault(); handle(async () => {
  if (!dataCurrent || usbSubmitting || !usbSelected.size) return;
  usbSubmitting = true; renderUsb();
  try {
    const body = usbBody();
    const plan = await api('/api/usb/preview', 'POST', body);
    const lines = plan.disks.map(item => `${diskText(item.disk)} → etykieta: ${item.label || '(bez etykiety)'}`).join('\n');
    if (await confirmAction('Przygotować pendrive’y?', `Paczka: ${body.package || '(pusta — tylko sformatuj)'}, ${body.filesystem}. Wszystkie dane na poniższych dyskach zostaną zniszczone.`, lines)) {
      await api('/api/usb/prepare', 'POST', {...body, confirmation: 'TAK'}); usbSelected.clear();
    }
  } catch (error) {usbError(error.message); throw error;} finally {usbSubmitting = false; renderUsb();}
});};
$('clear-jobs').onclick = () => handle(async () => {if (await confirmAction('Wyczyścić zakończone zadania?', 'Historia i logi zakończonych zadań zostaną usunięte.')) await api('/api/jobs/clear', 'POST', {});});
async function poll() {
  if (polling) return;
  polling = true;
  try {if (loggedIn) await refresh();} catch (error) {dataCurrent = false; renderDisks(); updateSelection(); renderUsb(); $('connection').textContent = 'BRAK POŁĄCZENIA'; notice(`Nie można odświeżyć stanu: ${error.message}. Dane na ekranie mogą być nieaktualne.`); for (const button of [$('restore-button'), $('select-free')]) button.disabled = true;} finally {polling = false;}
}
// Check existing cookie once; later poll only while logged in.
refresh().catch(() => showLogin());
setInterval(poll, 2000);
