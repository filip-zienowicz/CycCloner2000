import asyncio
import json
from unittest.mock import Mock

import pytest
import sentry_sdk
from fastapi import Request
from fastapi.testclient import TestClient
from sentry_sdk.transport import Transport

from web.app import Manager, create_app
from web.reporting import Reporter, normalize_error, scrubber
from web.tests.conftest import make_image
from web.tests.test_web import restore, wait_for


class MemoryTransport(Transport):
    def __init__(self):
        super().__init__()
        self.events = []

    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.headers.get('type') == 'event':
                self.events.append(item.payload.json)


@pytest.fixture
def reporting(cfg, monkeypatch):
    monkeypatch.setenv('SENTRY_DSN', 'https://public@example.invalid/1')
    monkeypatch.setenv('SENTRY_ENVIRONMENT', 'tests')
    monkeypatch.setenv('CYC_VERSION', 'sha-fixture')
    monkeypatch.setenv('CYC_STATION', 'station-fixture')
    transport = MemoryTransport()
    reporter = Reporter(cfg, transport=transport)
    assert reporter.client is not None
    yield reporter, transport.events
    reporter.close()
    reporter.pending.join()
    sentry_sdk.init(dsn='', default_integrations=False)


def test_disabled_without_dsn(cfg, monkeypatch):
    monkeypatch.delenv('SENTRY_DSN', raising=False)
    init = Mock()
    monkeypatch.setattr(sentry_sdk, 'init', init)
    assert Reporter(cfg).client is None
    init.assert_not_called()


def test_privacy_filter(cfg):
    event = {'request': {'data': {'password': cfg.password}, 'body': 'private body', 'cookies': 'session',
                         'query_string': 'password=query', 'url': 'http://example.test/api/login?password=query',
                         'headers': {'Authorization': 'bearer token', 'Cookie': 'session cookie',
                                     'X-Forwarded-For': '1.2.3.4', 'Accept': 'application/json'},
                         'env': {'REMOTE_ADDR': '1.2.3.4'}},
             'user': {'ip_address': '1.2.3.4'},
             'extra': {'password': 'other password', 'message': f'{cfg.password} at 1.2.3.4', 'body': 'hidden'},
             'exception': {'values': [{'stacktrace': {'frames': [{'vars': {'password': cfg.password}}]}}]}}
    original = json.dumps(event)
    filtered = scrubber(cfg.password)(event, {})
    payload = json.dumps(filtered)
    for private in (cfg.password, 'private body', 'bearer token', 'session cookie', '1.2.3.4', 'other password', 'password=query'):
        assert private not in payload
    assert filtered['request']['headers'] == {'Accept': 'application/json'}
    assert json.dumps(event) == original


@pytest.mark.parametrize('kind', ['clone', 'restore'])
@pytest.mark.parametrize('image', ['fail', 'logged'])
def test_every_failed_job_has_context(cfg, inv, reporting, kind, image):
    reporter, events = reporting
    if kind == 'restore':
        make_image(cfg, image)
    app = create_app(cfg, inv, reporter)
    with TestClient(app) as client:
        client.headers['X-CYC-Request'] = '1'
        client.post('/api/login', json={'username': cfg.user, 'password': cfg.password})
        response = restore(client, image) if kind == 'restore' else client.post('/api/clone', json={'disk': inv.disks[0]['identity'], 'name': image})
        assert response.status_code == 201
        wait_for(client, lambda s: s['jobs'][0]['status'] == 'error')
        reporter.pending.join()
    assert len(events) == 1
    event = events[0]
    assert event['level'] == 'error'
    assert event['release'] == 'sha-fixture' and event['environment'] == 'tests'
    assert event['tags'] == dict(kind=kind, image=image, disk_serial='SATA-001', stage='partycja', host='station-fixture')
    extra = event['extra']
    assert extra['disk']['wwn'] == '0x500abc'
    assert extra['disk']['size'] > 0 and extra['disk']['model']
    assert (extra['partition'], extra['partitions']) == (2, 2)
    assert extra['exit_code'] == (1 if image == 'fail' else 0)
    assert 'Completed: 62.50%' in extra['log_tail']
    assert event['fingerprint'] == [kind, 'partycja', '[ERROR] Testowy błąd nośnika']


def terminal_job(inv, **updates):
    job = dict(id='fixture', kind='restore', image='good', disk=inv.disks[0].copy(),
               status='error', stage='partycja', error='[ERROR] Failed /dev/sdb2: code 123',
               partition=1, partitions=2, exit_code=1, tail=[])
    job.update(updates)
    return job


def test_first_error_fingerprint_and_thirty_log_lines(cfg, inv, reporting):
    reporter, events = reporting
    (cfg.data / 'logs').mkdir(parents=True)
    mgr = Manager(cfg, inv, reporter)
    job = terminal_job(inv)
    mgr.append(job, '[ERROR] Failed /dev/sdb2: code 123')
    for i in range(40):
        mgr.append(job, f'log {i}')
    mgr.append(job, '[ERROR] summary 999')
    reporter.job(job)
    reporter.job(job)
    reporter.pending.join()
    assert len(events) == 1
    assert events[0]['fingerprint'] == ['restore', 'partycja', '[ERROR] Failed <disk>: code #']
    assert len(events[0]['extra']['log_tail'].splitlines()) == 30
    assert events[0]['extra']['log_tail'].splitlines()[-1] == '[ERROR] summary 999'
    assert len(job['tail']) == 20
    assert normalize_error('Failed sda 42') == normalize_error('Failed sdzzz 999')
    assert normalize_error('Failed /dev/nvme2n1p3') == normalize_error('Failed /dev/sdc4')


@pytest.mark.parametrize('reason,level', [('Anulowano przez operatora', None), ('przerwane restartem', 'warning'),
                                        ('dysk zniknął (lub zmienił nazwę / tożsamość)', 'warning')])
def test_cancellation_reporting(cfg, inv, reporting, reason, level):
    reporter, events = reporting
    (cfg.data / 'logs').mkdir(parents=True)
    mgr = Manager(cfg, inv, reporter)
    job = terminal_job(inv, status='queued', identity='test')
    mgr.jobs[job['id']] = job
    mgr.cancel(job, reason)
    reporter.pending.join()
    assert [event['level'] for event in events] == ([level] if level else [])


def test_restart_load_reports_warning(cfg, inv, reporting):
    reporter, events = reporting
    (cfg.data / 'logs').mkdir(parents=True)
    mgr = Manager(cfg, inv, reporter)
    mgr.jobs['fixture'] = terminal_job(inv, status='running')
    mgr.save()
    mgr.load()
    reporter.pending.join()
    assert len(events) == 1 and events[0]['level'] == 'warning'


def test_scheduler_spawn_failure_is_reported(cfg, inv, reporting):
    reporter, events = reporting
    cfg.engine = '/fixture/no-such-engine'
    make_image(cfg)
    with TestClient(create_app(cfg, inv, reporter)) as client:
        client.headers['X-CYC-Request'] = '1'
        client.post('/api/login', json={'username': cfg.user, 'password': cfg.password})
        restore(client)
        wait_for(client, lambda s: s['jobs'][0]['status'] == 'error')
        reporter.pending.join()
    assert len(events) == 1 and events[0]['level'] == 'error'
    assert events[0]['extra']['exit_code'] is None


def test_fastapi_unhandled_exception_is_scrubbed(cfg, inv, reporting):
    reporter, events = reporting
    app = create_app(cfg, inv, reporter)
    @app.get('/fixture-error')
    async def crash(request: Request):
        password = cfg.password
        raise RuntimeError(f'fixture exception {password} {request.client.host}')
    with TestClient(app, raise_server_exceptions=False, client=('192.0.2.1', 12345)) as client:
        response = client.get('/fixture-error?password=query-secret', headers={'Authorization': 'token-secret', 'Cookie': 'cookie-secret'})
        assert response.status_code == 500
    assert len(events) == 1
    assert events[0]['exception']['values'][-1]['type'] == 'RuntimeError'
    payload = json.dumps(events[0], ensure_ascii=False)
    for secret in (cfg.password, 'query-secret', 'token-secret', 'cookie-secret', '192.0.2.1'):
        assert secret not in payload
    options = reporter.client.options
    assert options['send_default_pii'] is False
    assert options['include_local_variables'] is False
    assert options['traces_sample_rate'] == 0


def test_reporting_transport_cannot_block_event_loop(cfg, inv, reporting, monkeypatch):
    import threading
    reporter, events = reporting
    entered, release = threading.Event(), threading.Event()
    def unavailable(envelope):
        entered.set()
        release.wait(5)
        raise OSError('network unavailable')
    monkeypatch.setattr(reporter.client.transport, 'capture_envelope', unavailable)
    async def exercise():
        reporter.job(terminal_job(inv))
        assert await asyncio.to_thread(entered.wait, 1)
        # The worker is blocked in the fake transport; asyncio can still schedule.
        await asyncio.wait_for(asyncio.sleep(.01), timeout=.5)
        reporter.inventory('timeout')
        assert reporter.pending.qsize() == 1
    try:
        asyncio.run(exercise())
    finally:
        release.set()
        reporter.pending.join()
    assert not events


def test_inventory_warning_once_per_episode_with_transport(cfg, inv, reporting, monkeypatch):
    import time
    from types import SimpleNamespace
    import web.app as module
    from web.app import Inventory
    reporter, events = reporting
    clock = [0.0]
    monkeypatch.setattr(module, 'time', SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    inventory = Inventory(cfg)
    inventory.snapshot = Mock(side_effect=TimeoutError('lsblk timeout'))
    mgr = Manager(cfg, inventory, reporter)
    async def exercise():
        for now in (0, 15, 29, 30, 45, 80):
            clock[0] = now
            await inventory.poll(mgr)
    asyncio.run(exercise())
    reporter.pending.join()
    assert len(events) == 1 and events[0]['level'] == 'warning'
    assert events[0]['tags']['kind'] == 'inventory'
    assert 'lsblk timeout' in events[0]['extra']['error']


def test_process_reader_failure_is_reported(cfg, inv, reporting):
    reporter, events = reporting
    (cfg.data / 'logs').mkdir(parents=True)
    mgr = Manager(cfg, inv, reporter)
    job = terminal_job(inv, status='running', errors=[])
    mgr.jobs[job['id']] = job
    class BrokenOutput:
        async def read(self, size):
            raise OSError('fixture output failed')
    class Process:
        stdout = BrokenOutput()
        returncode = -9
        async def wait(self):
            return self.returncode
    asyncio.run(mgr.run(job, Process()))
    reporter.pending.join()
    assert len(events) == 1 and events[0]['extra']['exit_code'] == -9
    assert events[0]['extra']['error'] == 'fixture output failed'


def test_failed_usb_uses_existing_glitchtip_reporting(cfg, inv, reporting):
    from web.tests.test_usb import make_package, body
    reporter, events = reporting
    make_package(cfg, 'fail')
    with TestClient(create_app(cfg, inv, reporter)) as client:
        client.headers['X-CYC-Request'] = '1'
        client.post('/api/login', json={'username': cfg.user, 'password': cfg.password})
        response = client.post('/api/usb/prepare', json={**body(), 'package': 'fail', 'confirmation': 'TAK'})
        assert response.status_code == 201
        wait_for(client, lambda s: s['jobs'][0]['status'] == 'error')
        reporter.pending.join()
    assert len(events) == 1
    assert events[0]['tags']['kind'] == 'usb'
    assert events[0]['tags']['disk_serial'] == 'USB-002'
    assert events[0]['extra']['image'] == 'fail'
    assert 'Testowy błąd USB' in events[0]['extra']['log_tail']
