// Run with Node's test runner; see web/tests/FRONTEND.md for browser setup.
const {test, before, after} = require('node:test');
const assert = require('node:assert/strict');
const {createServer} = require('node:http');
const {readFileSync, mkdirSync} = require('node:fs');
const {join} = require('node:path');
const {chromium} = require('playwright');

let browser, server, origin;
const staticRoot = join(__dirname, '../static');
const csp = readFileSync(join(__dirname, '../app.py'), 'utf8')
  .match(/response.headers\["Content-Security-Policy"\] = "([^"]+)"/)[1];
before(async () => {
  browser = await chromium.launch({headless: true, ...(process.env.CYC_TEST_CHROMIUM ? {executablePath: process.env.CYC_TEST_CHROMIUM} : {})});
  server = createServer((request, response) => {
    const path = request.url === '/' ? 'index.html' : request.url.replace(/^\/static\//, '');
    if (!['index.html', 'app.js', 'app.css', 'img/logo.png', 'img/favicon.png'].includes(path)) {
      response.writeHead(404).end(); return;
    }
    const type = path.endsWith('.html') ? 'text/html' : path.endsWith('.js') ? 'text/javascript' : path.endsWith('.css') ? 'text/css' : 'image/png';
    response.writeHead(200, {'Content-Type': type, 'Content-Security-Policy': csp});
    response.end(readFileSync(join(staticRoot, path)));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  origin = `http://127.0.0.1:${server.address().port}`;
});
after(async () => {await browser?.close(); if (server) await new Promise(resolve => server.close(resolve));});

const disk = (name, extra = {}) => ({name, path: `/dev/${name}`, identity: `serial:SER-${name}`, serial: `SER-${name}`, wwn: '', model: 'Samsung SSD', size: 500e9, smart: 'PASSED', selectable: true, blocked_reason: '', ...extra});
const job = (d, extra = {}) => ({id: `job-${d.name}`, identity: d.identity, disk: {...d}, kind: 'restore', image: 'linux', status: 'running', created: 1000, started: 1002, finished: null, stage: 'partycja', partition: 2, partitions: 3, percent: 62.5, errors: [], tail: [], error: '', ...extra});
function fixture() {
  const disks = [disk('sdd'), disk('sdb', {selectable: false, blocked_reason: 'ZAJĘTY'}), disk('sda', {selectable: false, blocked_reason: 'SYSTEMOWY'}), disk('sdc'), disk('sde', {selectable: false, blocked_reason: 'ZAMONTOWANY'}), disk('sdf', {serial: '', identity: '', selectable: false, blocked_reason: 'Brak jednoznacznego SERIAL/WWN'}), disk('sdg')];
  return {disks, usb_disks: [disk('sdy', {labels: ['STARY']}), disk('sdz', {labels: []})], packages: [{name: 'INF 02', size: 1234, files: 2, largest_file: 1000, error: ''}], jobs: [job(disks[1]), job(disks[3], {status: 'error', finished: 1050, error: 'Testowy błąd <script>alert(1)</script>', errors: ['[ERROR] Uszkodzona partycja'], tail: Array.from({length: 20}, (_, i) => `Linia ${i}`)}), job(disks[6], {status: 'success', finished: 1055, percent: 10})], images: [{name: 'linux', date: '2026-12-03', os: 'Linux', boot: 'UEFI', disk_bytes: 10e9, required_bytes: 250e9, restorable: true}, {name: 'niepelny', date: '', os: 'Windows', boot: 'BIOS', disk_bytes: 1e9, required_bytes: 500e9, restorable: false}], max_parallel: 2, now: 1060};
}
async function panel(t, options = {}) {
  const context = await browser.newContext({viewport: {width: 1366, height: 768}, ...options});
  t.after(() => context.close());
  const page = await context.newPage(), state = fixture(), requests = [], errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => {if (message.type() === 'error') errors.push(message.text());});
  let authenticated = true, unavailable = false, calls = 0;
  await page.route('**/api/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname;
    if (path === '/api/state') {
      calls++;
      if (unavailable) {await route.abort(); return;}
      await route.fulfill({status: authenticated ? 200 : 401, json: authenticated ? state : {detail: 'Zaloguj się'}}); return;
    }
    requests.push({path, method: request.method(), body: request.postDataJSON(), header: request.headers()['x-cyc-request']});
    if (path === '/api/usb/preview') {
      const body = request.postDataJSON();
      const disks = body.disks.map((id, i) => ({disk: state.usb_disks.find(d => d.identity === id), label: body.label.replaceAll('{n}', String(body.start + i)).toUpperCase()}));
      await route.fulfill({json: {disks, filesystem: body.filesystem}}); return;
    }
    if (path.endsWith('/cancel')) {
      const current = state.jobs.find(j => path === `/api/jobs/${j.id}/cancel`);
      Object.assign(current, {status: 'error', finished: state.now, error: 'Anulowano przez operatora'});
    }
    if (path === '/api/jobs/clear') state.jobs = state.jobs.filter(j => ['queued', 'running', 'cancelling'].includes(j.status));
    if (request.method() === 'DELETE') state.images = state.images.filter(i => path !== `/api/images/${i.name}`);
    if (path === '/api/logout') authenticated = false;
    if (path === '/api/login') authenticated = true;
    await route.fulfill({json: {ok: true}});
  });
  await page.clock.install();
  await page.goto(origin);
  await page.locator('#disks .disk-row').last().waitFor();
  return {page, state, requests, errors, setUnavailable: value => {unavailable = value;}, tick: async () => {
    const previous = calls;
    const response = page.waitForResponse('**/api/state');
    await page.clock.fastForward(2000);
    await response;
    assert.ok(calls > previous);
    // Flush the fetch body and DOM update before assertions.
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => resolve())));
  }};
}
async function confirm(page) {await page.locator('#confirm-word').fill('TAK'); await page.locator('#confirm-submit').click();}

test('tabele, branding, stany, bezpieczny tekst i postęp na laptopie oraz dużym ekranie', async t => {
  const {page, errors} = await panel(t);
  assert.equal(await page.title(), 'CycCloner2000 — Cycrus');
  assert.deepEqual(await page.locator('#disks .disk-name').allTextContents(), ['sda', 'sdb', 'sdc', 'sdd', 'sde', 'sdf', 'sdg']);
  assert.equal(await page.locator('#disks tr.disk-row').count(), 7);
  assert.equal(await page.locator('#jobs tr.job-row').count(), 3);
  assert.equal(await page.locator('#images tr').count(), 2);
  assert.equal(await page.locator('[data-disk="sda"] .badge').last().textContent(), 'Zablokowany: SYSTEMOWY');
  assert.equal(await page.locator('[data-disk="sdb"] .badge').last().textContent(), 'W trakcie');
  assert.equal(await page.locator('[data-disk="sdc"] .badge').last().textContent(), 'BŁĄD');
  assert.equal(await page.locator('[data-disk="sdd"] .badge').last().textContent(), 'Wolny');
  assert.equal(await page.locator('[data-disk="sde"] .badge').last().textContent(), 'Zablokowany: ZAMONTOWANY');
  assert.equal(await page.locator('[data-disk="sdg"] .badge').last().textContent(), 'OK');
  assert.equal(await page.locator('[data-disk="sdg"] progress').evaluate(el => el.value), 100);
  assert.match(await page.locator('[data-disk="sdb"] .progress-label').textContent(), /partycja 2\/3, 62.5%/);
  assert.match(await page.locator('[data-disk="sdb"] .progress-stage').textContent(), /partycja · 0:00:58/);
  assert.equal(await page.locator('#disks .error-row:not([hidden]) details').evaluate(el => el.open), true);
  assert.match(await page.locator('#disks .error-message').allTextContents().then(x => x.join('')), /<script>alert\(1\)<\/script>/);
  assert.equal(await page.locator('#disks script').count(), 0);
  assert.equal(await page.locator('#station').isHidden(), true);
  assert.equal(await page.locator('.brand-logo').evaluate(el => el.complete && el.naturalWidth > 0), true);
  for (const width of [1366, 1920, 390]) {
    await page.setViewportSize({width, height: 900});
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.equal(await page.locator('.disk-table th').count(), 9);
    if (process.env.CYC_TEST_SCREENSHOTS) {
      mkdirSync(process.env.CYC_TEST_SCREENSHOTS, {recursive: true});
      await page.screenshot({path: join(process.env.CYC_TEST_SCREENSHOTS, `panel-${width}.png`), fullPage: true});
    }
  }
  assert.deepEqual(errors, []);
});

test('polling zachowuje zaznaczenia, DOM, fokus, rozwinięcia i przewijanie; hot swap usuwa wybór', async t => {
  const {page, state, tick} = await panel(t, {viewport: {width: 1100, height: 768}});
  await page.locator('[data-disk="sdd"] input').check();
  await page.locator('#disks .error-row:not([hidden]) summary').click();
  await page.evaluate(() => {
    window.savedCheckbox = document.querySelector('[data-disk="sdd"] input');
    window.savedDetails = document.querySelector('#disks .error-row:not([hidden]) details');
    window.savedCheckbox.focus();
    document.querySelector('.disk-table').parentElement.scrollLeft = 120;
    window.scrollTo(0, 450);
    window.savedScroll = window.scrollY;
  });
  state.disks.reverse(); state.now += 2; state.jobs[0].percent = 64;
  await tick();
  assert.equal(await page.locator('[data-disk="sdd"] input').isChecked(), true);
  assert.equal(await page.locator('#selected-count').textContent(), 'Zaznaczono: 1');
  assert.equal(await page.locator('[data-disk="sdb"] progress').evaluate(el => el.value), 64);
  assert.deepEqual(await page.evaluate(() => [window.savedCheckbox === document.querySelector('[data-disk="sdd"] input'), window.savedDetails === document.querySelector('#disks .error-row:not([hidden]) details'), window.savedDetails.open, document.activeElement === window.savedCheckbox, window.scrollY === window.savedScroll, document.querySelector('.disk-table').parentElement.scrollLeft]), [true, true, false, true, true, 120]);
  await page.locator('#jobs .error-row:not([hidden]) summary').click();
  await tick();
  assert.equal(await page.locator('#jobs .error-row:not([hidden]) details').evaluate(el => el.open), false);
  state.disks = state.disks.map(d => d.name === 'sdd' ? disk('sdd', {serial: 'NOWY', identity: 'serial:NOWY'}) : d);
  await tick();
  assert.equal(await page.locator('[data-disk="sdd"] input').isChecked(), false);
  assert.equal(await page.locator('#selected-count').textContent(), 'Zaznaczono: 0');
});

test('wybór wolnych dysków, kopiowanie SERIAL i wymagane TAK z pełną listą celów', async t => {
  const {page, requests} = await panel(t, {permissions: ['clipboard-read', 'clipboard-write']});
  await page.locator('#image').selectOption('linux');
  await page.locator('#select-free').click();
  assert.equal(await page.locator('#disks input:checked').count(), 3);
  assert.equal(await page.locator('#disks input:disabled:checked').count(), 0);
  await page.locator('#deselect').click();
  assert.equal(await page.locator('#disks input:checked').count(), 0);
  await page.locator('[data-disk="sdd"] input').check();
  await page.locator('[data-disk="sdd"] .copy-serial').click();
  assert.equal(await page.evaluate(() => navigator.clipboard.readText()), 'SER-sdd');
  await page.locator('#restore-button').click();
  assert.match(await page.locator('#confirm-list').textContent(), /sdd \| SERIAL: SER-sdd \| Samsung SSD \| 500 GB/);
  await page.locator('#confirm-word').fill('NIE');
  await page.locator('#confirm-submit').click();
  assert.equal(requests.length, 0);
  await page.locator('#confirm-cancel').click();
  assert.equal(requests.length, 0);
  await page.locator('#restore-button').click();
  await confirm(page);
  await page.waitForFunction(() => document.querySelector('#selected-count').textContent === 'Zaznaczono: 0');
  assert.deepEqual(requests[0], {path: '/api/restore', method: 'POST', body: {image: 'linux', disks: ['serial:SER-sdd'], confirmation: 'TAK'}, header: '1'});
});

test('logowanie, kopia, anulowanie, usuwanie i czyszczenie historii zachowują API oraz nagłówek', async t => {
  const {page, requests} = await panel(t);
  assert.equal(await page.locator('#images tr').first().getByRole('button').isDisabled(), true);
  assert.equal(await page.locator('[data-disk="sdb"] a').getAttribute('href'), '/api/jobs/job-sdb/log');
  await page.locator('[data-disk="sdb"] button.danger').click(); await confirm(page);
  await page.locator('#images tr').first().getByRole('button').click(); await confirm(page);
  await page.locator('#clear-jobs').click(); await confirm(page);
  await page.locator('.clone-panel summary').click();
  await page.locator('#source').selectOption('serial:SER-sdd');
  await page.locator('#image-name').fill('nowy_obraz'); await page.locator('#clone-form button').click();
  await page.waitForFunction(() => document.querySelector('#image-name').value === '');
  await page.locator('#logout').click(); await page.locator('#login-view').waitFor({state: 'visible'});
  assert.equal(await page.locator('.login-logo').evaluate(el => el.complete && el.naturalWidth > 0), true);
  await page.locator('#username').fill('operator'); await page.locator('#password').fill('tajne');
  await page.locator('#login-form button').click(); await page.locator('#dashboard').waitFor({state: 'visible'});
  assert.deepEqual(requests.map(r => [r.path, r.method, r.header]), [['/api/jobs/job-sdb/cancel', 'POST', '1'], ['/api/images/linux', 'DELETE', '1'], ['/api/jobs/clear', 'POST', '1'], ['/api/clone', 'POST', '1'], ['/api/logout', 'POST', '1'], ['/api/login', 'POST', '1']]);
  assert.deepEqual(requests[3].body, {disk: 'serial:SER-sdd', name: 'nowy_obraz'});
  assert.deepEqual(requests[5].body, {username: 'operator', password: 'tajne'});
});

test('utrata połączenia blokuje wybór, a udany polling ponownie go włącza', async t => {
  const {page, setUnavailable, tick} = await panel(t);
  await page.locator('[data-disk="sdd"] input').check();
  setUnavailable(true);
  await page.clock.fastForward(2000);
  await page.waitForFunction(() => document.querySelector('#connection').textContent === 'BRAK POŁĄCZENIA');
  assert.equal(await page.locator('#select-free').isDisabled(), true);
  assert.equal(await page.locator('#restore-button').isDisabled(), true);
  assert.equal(await page.locator('[data-disk="sdd"] input').isDisabled(), true);
  setUnavailable(false); await tick();
  assert.equal(await page.locator('#select-free').isDisabled(), false);
  assert.equal(await page.locator('#restore-button').isDisabled(), false);
  assert.equal(await page.locator('[data-disk="sdd"] input').isChecked(), true);
});

test('pendrive’y: podgląd etykiet według zaznaczenia, paczka, TAK i oddzielny wybór celów', async t => {
  const {page, state, requests, errors, tick} = await panel(t);
  assert.equal(await page.locator('#usb-disks [data-usb]').count(), 2);
  assert.equal(await page.locator('#usb-disks [data-usb="sda"]').count(), 0);
  assert.match(await page.locator('[data-usb="sdy"]').textContent(), /STARY/);
  await page.locator('#usb-package').selectOption('INF 02');
  await page.locator('#usb-label').fill('egzamin-{n}');
  await page.locator('#usb-start').fill('9');
  await page.locator('[data-usb="sdz"] input').check();
  await page.locator('[data-usb="sdy"] input').check();
  assert.match(await page.locator('#usb-preview').textContent(), /sdz.*EGZAMIN-9\nsdy|sdz.*EGZAMIN-9\n2\. sdy.*EGZAMIN-10/);
  assert.match(await page.locator('#usb-package-details').textContent(), /pliki: 2.*największy plik: 1.?000 B/);
  state.usb_disks.reverse(); await tick();
  assert.equal(await page.locator('[data-usb="sdz"] input').isChecked(), true);
  assert.equal(await page.locator('#selected-count').textContent(), 'Zaznaczono: 0');
  await page.locator('#usb-prepare').click();
  await page.locator('#confirm-dialog').waitFor({state: 'visible'});
  assert.match(await page.locator('#confirm-list').textContent(), /SER-sdz.*EGZAMIN-9\nsdy.*SER-sdy.*EGZAMIN-10/);
  assert.equal(requests.filter(r => r.path === '/api/usb/prepare').length, 0);
  await page.locator('#confirm-cancel').click();
  await page.locator('#usb-prepare').click(); await confirm(page);
  await page.waitForFunction(() => document.querySelector('#usb-prepare').textContent === 'Przygotuj (0)');
  const sent = requests.find(r => r.path === '/api/usb/prepare');
  assert.deepEqual(sent, {path: '/api/usb/prepare', method: 'POST', header: '1', body: {package: 'INF 02', filesystem: 'fat32', label: 'egzamin-{n}', start: 9, disks: ['serial:SER-sdz', 'serial:SER-sdy'], confirmation: 'TAK'}});
  assert.deepEqual(errors, []);
});

test('pendrive’y: utrata łączności blokuje przygotowanie, hot swap usuwa zaznaczenie', async t => {
  const {page, state, setUnavailable, tick} = await panel(t);
  await page.locator('[data-usb="sdz"] input').check();
  setUnavailable(true);
  await page.clock.fastForward(2000);
  await page.waitForFunction(() => document.querySelector('#connection').textContent === 'BRAK POŁĄCZENIA');
  assert.equal(await page.locator('#usb-prepare').isDisabled(), true);
  assert.equal(await page.locator('[data-usb="sdz"] input').isDisabled(), true);
  setUnavailable(false); await tick();
  assert.equal(await page.locator('#usb-prepare').isDisabled(), false);
  state.usb_disks = state.usb_disks.map(d => d.name === 'sdz' ? disk('sdz', {identity: 'serial:NEW', serial: 'NEW'}) : d);
  await tick();
  assert.equal(await page.locator('[data-usb="sdz"] input').isChecked(), false);
  assert.equal(await page.locator('#usb-prepare').isDisabled(), true);
});
