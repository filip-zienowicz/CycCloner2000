'use strict';
const $ = id => document.getElementById(id);
const active = job => ['queued', 'running', 'cancelling'].includes(job.status);
const labels = {queued: 'KOLEJKA', running: 'W TRAKCIE', cancelling: 'ANULOWANIE', success: 'OK', error: 'BŁĄD'};
let state = {disks: [], jobs: [], images: []};
let selected = new Set(), loggedIn = false, polling = false;
const size = n => !n ? '—' : `${(n / 1e9).toLocaleString('pl-PL', {maximumFractionDigits: 1})} GB`;
const duration = j => {
  const seconds = Math.max(0, Math.floor(((j.finished || state.now) - (j.started || j.created))));
  return `${Math.floor(seconds / 3600)}:${String(Math.floor(seconds / 60) % 60).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
};
const node = (tag, text, cls) => {const e = document.createElement(tag); if (text !== undefined) e.textContent = text; if (cls) e.className = cls; return e;};
function notice(message) {$('notice').textContent = message; $('notice').hidden = !message;}
async function api(url, method = 'GET', body) {
  const response = await fetch(url, {method, credentials: 'same-origin', headers: {'Content-Type': 'application/json', 'X-CYC-Request': '1'}, body: body === undefined ? undefined : JSON.stringify(body)});
  let value;
  try {value = await response.json();} catch {throw new Error('Nieprawidłowa odpowiedź serwera');}
  if (response.status === 401 && url !== '/api/login') showLogin();
  if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : 'Nieprawidłowe dane formularza');
  return value;
}
function showLogin() {loggedIn = false; selected.clear(); $('dashboard').hidden = true; $('login-view').hidden = false;}
function showDashboard() {loggedIn = true; $('dashboard').hidden = false; $('login-view').hidden = true;}
function confirmAction(title, description, lines = '') {
  return new Promise(resolve => {
    const dialog = $('confirm-dialog');
    $('confirm-title').textContent = title; $('confirm-description').textContent = description;
    $('confirm-list').textContent = lines; $('confirm-list').hidden = !lines; $('confirm-word').value = '';
    dialog.returnValue = '';
    $('confirm-cancel').onclick = () => dialog.close();
    const submit = event => {event.preventDefault(); if ($('confirm-word').value === 'TAK') dialog.close('TAK');};
    dialog.querySelector('form').addEventListener('submit', submit);
    dialog.addEventListener('close', () => {dialog.querySelector('form').removeEventListener('submit', submit); resolve(dialog.returnValue === 'TAK');}, {once: true});
    dialog.showModal(); $('confirm-word').focus();
  });
}
function diskText(d) {return `${d.name} | SERIAL: ${d.serial || 'BRAK'} | ${d.model || 'nieznany model'} | ${size(d.size)} | WWN: ${d.wwn || '—'}`;}
function jobProgress(job, parent) {
  const label = node('p', `${job.stage} · ${job.partition ? `partycja ${job.partition}/${job.partitions}, ` : ''}${Number(job.percent || 0).toFixed(1)}% · ${duration(job)}${job.bytes_copied ? ` · dd: ${size(job.bytes_copied)}` : ''}`, 'progress-label');
  parent.append(label);
  const bar = node('progress'); bar.max = 100; bar.value = job.percent || 0; bar.setAttribute('aria-label', 'Postęp partycji'); parent.append(bar);
}
function logLink(job) {const a = node('a', 'Pełny log'); a.href = `/api/jobs/${job.id}/log`; a.target = '_blank'; a.rel = 'noopener'; return a;}
function errorDetails(job, parent) {
  if (job.status !== 'error' && !job.error) return;
  parent.append(node('p', job.error || 'Błąd procesu', 'error-text'));
  if (job.errors?.length) parent.append(node('pre', job.errors.join('\n'), 'error-text'));
  const details = node('details'); details.append(node('summary', 'Ostatnie 20 linii')); details.append(node('pre', (job.tail || []).join('\n'))); parent.append(details);
}
function latestJob(d) {return state.jobs.find(j => j.identity === d.identity);}
function renderDisks() {
  const container = $('disks'); container.replaceChildren();
  for (const d of state.disks) {
    const j = latestJob(d);
    const card = node('article', undefined, `disk ${j?.status || ''}${selected.has(d.identity) ? ' selected' : ''}`);
    const top = node('div', undefined, 'disk-top'); top.append(node('h3', d.name), node('span', d.blocked_reason === 'SYSTEMOWY' ? 'SYSTEMOWY' : j ? labels[j.status] : d.selectable ? 'WOLNY' : 'BLOKADA', 'badge')); card.append(top);
    const dl = node('dl');
    for (const [label, value] of [['SERIAL', d.serial || 'BRAK'], ['Model', d.model || '—'], ['Rozmiar', size(d.size)], ['WWN', d.wwn || '—'], ['SMART', d.smart], ['Stan', d.blocked_reason || 'Gotowy']]) dl.append(node('dt', label), node('dd', value));
    card.append(dl);
    if (j) {card.append(node('p', `${j.kind === 'clone' ? 'KOPIA' : 'WGRANIE'} · ${j.image}`, 'muted')); jobProgress(j, card); errorDetails(j, card); card.append(logLink(j));}
    const label = node('label', undefined, 'choice'), checkbox = node('input'); checkbox.type = 'checkbox'; checkbox.disabled = !d.selectable; checkbox.checked = selected.has(d.identity);
    checkbox.onchange = () => {checkbox.checked ? selected.add(d.identity) : selected.delete(d.identity); renderDisks(); updateSelection();};
    label.append(checkbox, node('span', 'Dysk docelowy')); card.append(label); container.append(card);
  }
  if (!state.disks.length) container.append(node('p', 'Nie wykryto dysków.', 'muted'));
  $('disk-count').textContent = `${state.disks.length} dysków · ${state.disks.filter(d => d.selectable).length} dostępnych`;
}
function updateSelection() {$('restore-button').textContent = `Wgraj na wybrane (${selected.size})`; $('restore-button').disabled = !selected.size;}
function setOptions(select, options, placeholder) {
  const old = select.value;
  const focus = document.activeElement === select;
  // Avoid replacing an open select every two seconds.
  const key = JSON.stringify(options);
  if (select.dataset.options === key || focus) return;
  select.dataset.options = key; select.replaceChildren(new Option(placeholder, ''));
  for (const [value, text] of options) select.add(new Option(text, value));
  if (options.some(([value]) => value === old)) select.value = old;
}
function imageDetails() {
  const image = state.images.find(i => i.name === $('image').value);
  $('image-details').textContent = image ? `${image.os} / ${image.boot} · wymagany dysk ≥ ${size(image.required_bytes)}. Zaznacz cele poniżej.` : 'Zaznacz dyski docelowe na kafelkach poniżej.';
}
function render() {
  const available = new Set(state.disks.filter(d => d.selectable).map(d => d.identity));
  selected = new Set([...selected].filter(id => available.has(id)));
  renderDisks(); updateSelection();
  setOptions($('source'), state.disks.filter(d => d.selectable).map(d => [d.identity, diskText(d)]), 'Wybierz dysk źródłowy');
  setOptions($('image'), state.images.filter(i => i.restorable && !state.jobs.some(j => active(j) && j.kind === 'clone' && j.image === i.name)).map(i => [i.name, `${i.name} (${i.os}, ${size(i.required_bytes)})`]), 'Wybierz obraz');
  imageDetails();
  const jobs = $('jobs'); jobs.replaceChildren();
  for (const j of state.jobs) {
    const row = node('article', undefined, `job ${j.status}`);
    row.append(node('p', `${labels[j.status]} · ${j.kind === 'clone' ? 'KOPIA' : 'WGRANIE'} · ${j.image}`, 'job-title'), node('p', diskText(j.disk), 'muted'));
    row.append(node('p', `${new Date(j.created * 1000).toLocaleString('pl-PL')} · kod wyjścia: ${j.exit_code ?? '—'}`, 'muted'));
    jobProgress(j, row); errorDetails(j, row);
    const actions = node('div', undefined, 'toolbar'); actions.append(logLink(j));
    if (active(j) && j.status !== 'cancelling') {const cancel = node('button', 'Anuluj', 'danger'); cancel.onclick = () => handle(async () => {if (await confirmAction('Anulować zadanie?', 'Zapis może pozostać niekompletny.', diskText(j.disk))) await api(`/api/jobs/${j.id}/cancel`, 'POST', {confirmation: 'TAK'});}); actions.append(cancel);}
    row.append(actions); jobs.append(row);
  }
  if (!state.jobs.length) jobs.append(node('p', 'Brak zadań.', 'muted'));
  $('queue-info').textContent = `${state.jobs.filter(j => j.status === 'running').length} w trakcie · ${state.jobs.filter(j => j.status === 'queued').length} w kolejce · limit równoległych: ${state.max_parallel}`;
  const images = $('images'); images.replaceChildren();
  for (const image of state.images) {
    const row = node('tr'), title = node('td', image.name); title.append(node('small', image.date || 'Niekompletny obraz'));
    row.append(title, node('td', `${image.os} / ${image.boot}${image.restorable ? '' : ' · NIEKOMPLETNY'}`), node('td', size(image.disk_bytes)), node('td', size(image.required_bytes)));
    const actions = node('td'), remove = node('button', 'Usuń', 'danger'); remove.disabled = state.jobs.some(j => j.image === image.name && active(j));
    remove.onclick = () => handle(async () => {if (await confirmAction('Usunąć obraz?', 'Cała kopia zostanie trwale usunięta.', image.name)) await api(`/api/images/${encodeURIComponent(image.name)}`, 'DELETE', {confirmation: 'TAK'});}); actions.append(remove); row.append(actions); images.append(row);
  }
}
async function refresh() {
  state = await api('/api/state'); showDashboard(); render();
  $('connection').textContent = `Połączono · ${new Date().toLocaleTimeString('pl-PL')}`;
  notice([state.inventory_error, state.images_error].filter(Boolean).join('\n'));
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
$('image').onchange = imageDetails;
$('clear-jobs').onclick = () => handle(async () => {if (await confirmAction('Wyczyścić zakończone zadania?', 'Historia i logi zakończonych zadań zostaną usunięte.')) await api('/api/jobs/clear', 'POST', {});});
async function poll() {
  if (polling) return;
  polling = true;
  try {if (loggedIn) await refresh();} catch (error) {$('connection').textContent = 'BRAK POŁĄCZENIA'; notice(`Nie można odświeżyć stanu: ${error.message}. Dane na ekranie mogą być nieaktualne.`); for (const button of [$('restore-button'), $('select-free')]) button.disabled = true;} finally {polling = false;}
}
// Check existing cookie once; later poll only while logged in.
refresh().catch(() => showLogin());
setInterval(poll, 2000);
