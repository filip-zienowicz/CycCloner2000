import asyncio
import copy
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import web.app as module
from web.app import Inventory, Manager, create_app, image_metadata, progress
from web.tests.conftest import make_image


def test_inventory_grace_and_recovery(cfg, monkeypatch):
    async def exercise():
        clock = [0.0]
        monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
        inv = Inventory(cfg)
        reporter = Mock()
        mgr = Manager(cfg, inv, reporter)
        mgr.stop_running = Mock()
        inv.snapshot = Mock(side_effect=TimeoutError('lsblk timeout'))
        for now in (0, 10, 29.9):
            clock[0] = now
            await inv.poll(mgr)
            assert 'lsblk timeout' in inv.error
            mgr.stop_running.assert_not_called()
            reporter.inventory.assert_not_called()
        clock[0] = 30
        await inv.poll(mgr)
        mgr.stop_running.assert_called_once()
        reporter.inventory.assert_called_once()
        clock[0] = 40
        await inv.poll(mgr)
        reporter.inventory.assert_called_once()
        inv.snapshot = Mock(return_value=([], True))
        await inv.poll(mgr)
        assert inv.failure_since is None and not inv.error
        inv.snapshot = Mock(side_effect=TimeoutError('again'))
        clock[0] = 50
        await inv.poll(mgr)
        clock[0] = 81
        await inv.poll(mgr)
        assert reporter.inventory.call_count == 2
    asyncio.run(exercise())


def test_successful_manual_read_resets_failure_episode(cfg, monkeypatch):
    async def exercise():
        inv = Inventory(cfg)
        inv.failure_since = 1
        inv.failure_reported = True
        inv.snapshot = Mock(return_value=([], True))
        await inv.refresh()
        assert inv.failure_since is None and not inv.failure_reported
    asyncio.run(exercise())


def test_lsblk_timeout_is_twenty_seconds(cfg, monkeypatch):
    seen = []
    def command(args, timeout):
        seen.append((args, timeout))
        raise TimeoutError('fixture ends snapshot before any filesystem reads')
    monkeypatch.setattr(module, 'command', command)
    with pytest.raises(TimeoutError):
        Inventory(cfg).snapshot()
    assert seen == [(module.LSBLK, 20)]


@pytest.mark.parametrize('status', ['queued', 'running'])
def test_missing_disk_needs_two_consecutive_snapshots(cfg, inv, status):
    mgr = Manager(cfg, inv, Mock())
    job = dict(id='test', status=status, identity=inv.disks[0]['identity'], disk=copy.deepcopy(inv.disks[0]))
    mgr.jobs[job['id']] = job
    mgr.cancel = Mock()
    mgr.check_missing([])
    mgr.cancel.assert_not_called()
    mgr.check_missing(inv.disks)
    mgr.check_missing([])
    mgr.cancel.assert_not_called()
    mgr.check_missing([])
    mgr.cancel.assert_called_once_with(job, 'dysk zniknął (lub zmienił nazwę / tożsamość)')


def test_visibility_failure_interrupts_missing_confirmation(cfg, inv):
    async def exercise():
        mgr = Manager(cfg, inv, Mock())
        mgr.missing['test'] = 1
        async def fail():
            raise HTTPException(503, 'timeout')
        inv.refresh = fail
        await inv.poll(mgr)
        assert mgr.missing == {}
    asyncio.run(exercise())


@pytest.mark.parametrize('change', ['path', 'serial', 'wwn', 'model', 'size'])
def test_disk_change_requires_confirmation(cfg, inv, change):
    mgr = Manager(cfg, inv, Mock())
    job = dict(id='test', status='running', identity=inv.disks[0]['identity'], disk=copy.deepcopy(inv.disks[0]))
    mgr.jobs[job['id']] = job
    disks = copy.deepcopy(inv.disks)
    disks[0][change] = 42 if change == 'size' else 'changed'
    mgr.cancel = Mock()
    mgr.check_missing(disks)
    mgr.cancel.assert_not_called()
    mgr.check_missing(disks)
    mgr.cancel.assert_called_once()


@pytest.mark.parametrize('address', ['127.0.0.1', '::1'])
def test_busy_loopback_without_login(cfg, inv, address):
    app = create_app(cfg, inv)
    with TestClient(app, client=(address, 12345)) as client:
        assert client.get('/api/busy').json() == {'busy': False, 'active': 0}
        # Other endpoints keep their auth requirements, even on loopback.
        assert client.get('/api/state').status_code == 401
        for status in ('queued', 'running', 'cancelling'):
            app.state.manager.jobs[status] = dict(id=status, status=status, identity=status)
        app.state.manager.jobs['done'] = dict(id='done', status='success', identity='done')
        assert client.get('/api/busy').json() == {'busy': True, 'active': 3}
        app.state.manager.jobs.clear()


@pytest.mark.parametrize('address', ['172.17.0.1', '192.168.1.1', '::ffff:192.168.1.1', 'testclient'])
def test_busy_external_cannot_spoof_loopback(cfg, inv, address):
    with TestClient(create_app(cfg, inv), client=(address, 12345)) as client:
        assert client.get('/api/busy', headers={'X-Forwarded-For': '127.0.0.1', 'X-Real-IP': '::1'}).status_code == 401
        client.post('/api/login', headers={'X-CYC-Request': '1'}, json={'username': cfg.user, 'password': cfg.password})
        assert client.get('/api/busy').json() == {'busy': False, 'active': 0}


def test_script_completion_and_legacy_images(cfg):
    path = make_image(cfg)
    assert image_metadata(cfg.images, 'good')['restorable']
    metadata = path / 'metadata.txt'
    # Old images may omit FAILED_PARTITIONS; missing metadata/data is still refused.
    metadata.write_text(metadata.read_text().replace('FAILED_PARTITIONS=0\n', ''))
    assert image_metadata(cfg.images, 'good')['restorable']
    metadata.write_text(metadata.read_text() + 'BACKUP_FORMAT_VERSION=3\n')
    assert not image_metadata(cfg.images, 'good')['restorable']
    (path / 'backup.complete').touch()
    assert image_metadata(cfg.images, 'good')['restorable']
    (path / 'backup.incomplete').touch()
    assert not image_metadata(cfg.images, 'good')['restorable']
    (path / 'backup.incomplete').unlink()
    (path / 'partition_1.img.gz').unlink()
    (path / 'partition_1.img.gz.type').write_text('partclone')
    assert not image_metadata(cfg.images, 'good')['restorable']
    (path / 'partition_1.img.gz.type').write_text('swap')
    assert image_metadata(cfg.images, 'good')['restorable']
    (path / 'partition_1.img.gz.type').write_text('unknown')
    assert not image_metadata(cfg.images, 'good')['restorable']


def test_partition_mapping_and_mbr_contract(cfg):
    path = make_image(cfg)
    table = path / 'partition-table.sfdisk'
    table.write_text('label: dos\n/dev/sda1 : start=1, size=1, type=83\n/dev/sda4 : start=2, size=1, type=f\n')
    assert not image_metadata(cfg.images, 'good')['restorable']
    (path / 'mbr-backup.bin').write_bytes(b'0' * 446)
    (path / 'partition_2.img.gz').unlink()
    (path / 'partition_2.img.gz.type').write_text('extended')
    assert image_metadata(cfg.images, 'good')['restorable']
    mapping = path / 'partition_2.img.gz.partnum'
    mapping.write_text('1')
    assert not image_metadata(cfg.images, 'good')['restorable']
    mapping.write_text('4')
    assert image_metadata(cfg.images, 'good')['restorable']
    table.write_text(table.read_text().replace('type=f', 'type=83'))
    assert not image_metadata(cfg.images, 'good')['restorable']


@pytest.mark.parametrize('line', ['Installing Windows BIOS bootloader on sda...', 'Installing Windows-only bootloader...',
                                 'Installing Linux-only bootloader (GRUB)...', 'Installing bootloader for dual-boot system...',
                                 'Installing GRUB...'])
def test_bootloader_messages(line):
    job = {}
    progress(line, job)
    assert job['stage'] == 'bootloader'
