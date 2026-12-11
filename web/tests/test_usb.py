import copy
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from web import usb
from web.app import Inventory, Manager, USBPlan, image_metadata, list_images, parse_lsblk, progress
from web.tests.test_web import wait_for


@pytest.fixture(autouse=True)
def no_device_commands(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError(f"Unexpected device command: {args}")
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "check_output", forbidden)


def make_package(cfg, name="egzamin"):
    path = cfg.images / "usb-paczki" / name
    (path / "pusty" / "zagnieżdżony").mkdir(parents=True)
    (path / "plik.txt").write_text("INF.02\n")
    (path / ".ukryty").write_bytes(b"abc")
    return path


def body(**extra):
    return dict(package=None, disks=["serial:USB-002"], filesystem="fat32",
                label="egzamin-{n}", start=1, **extra)


@pytest.mark.parametrize("tran,rm,hotplug,name,allowed", [
    ("usb", False, False, "sdb", True), (None, True, False, "sdb", True),
    ("", "0", "1", "sdb", True), (None, "0", "0", "sdb", False),
    ("sata", True, True, "sda", False), ("ata", False, True, "sda", False),
    ("nvme", True, True, "nvme0n1", False), (None, True, True, "nvme0n1", False),
])
def test_usb_filter(tran, rm, hotplug, name, allowed):
    assert usb.is_usb(dict(tran=tran, rm=rm, hotplug=hotplug, name=name)) == allowed


def test_lsblk_labels_and_topology():
    disk = parse_lsblk({"blockdevices": [dict(name="sdb", type="disk", tran="usb", serial="SER",
            size=10**9, children=[dict(name="sdb1", type="part", label="STARY", size=10**8)])]})[0]
    assert disk["labels"] == ["STARY"] and disk["usb"]
    assert not disk["complex_topology"]


@pytest.mark.parametrize("fs,template,number,result", [
    ("fat32", "egzamin-{n}", 9, "EGZAMIN-9"), ("fat32", "", 1, ""),
    ("fat32", "a" * 11, 1, "A" * 11), ("ntfs", "ą" * 32, 1, "ą" * 32),
    ("exfat", "ż" * 15, 1, "ż" * 15), ("ntfs", "{n}-{n}", 15, "15-15"),
])
def test_labels(fs, template, number, result):
    assert usb.volume_label(template, number, fs) == result


@pytest.mark.parametrize("fs,label", [
    ("fat32", "ą"), ("fat32", "A" * 12), ("fat32", "a+b"), ("fat32", "a.b"),
    ("ntfs", "A" * 33), ("exfat", "A" * 16), ("ntfs", "😀" * 17),
    ("ntfs", "x/y"), ("exfat", "x\\y"), ("fat32", "x\ny"),
    ("ntfs", "x\0y"), ("fat32", "{x}"), ("ext4", "OK"),
])
def test_bad_labels(fs, label):
    with pytest.raises(HTTPException):
        usb.volume_label(label, 1, fs)


def test_capacity_and_fat32_boundary():
    disk = dict(name="sdb", size=64 * 1024**3)
    meta = dict(size=2**32, largest_file=2**32)
    with pytest.raises(HTTPException, match="4 GiB"):
        usb.validate_capacity(meta, disk, "fat32")
    for fs in ("ntfs", "exfat"):
        usb.validate_capacity(meta, disk, fs)
    usb.validate_capacity(dict(size=2**32-1, largest_file=2**32-1), disk, "fat32")
    for size in (1, 2**42):
        with pytest.raises(HTTPException):
            usb.validate_capacity(dict(size=0, largest_file=0), dict(name="sdb", size=size), "ntfs")
    with pytest.raises(HTTPException, match="za duża"):
        usb.validate_capacity(dict(size=disk["size"], largest_file=1), disk, "ntfs")


def test_packages_metadata_and_paths(cfg):
    path = make_package(cfg, "INF 02")
    meta = usb.package_metadata(cfg.images, "INF 02")
    assert meta == dict(name="INF 02", size=10, files=2, largest_file=7)
    assert usb.contents(path, hashes=True)["directories"] == ["pusty", "pusty/zagnieżdżony"]
    assert usb.list_packages(cfg.images)[0]["name"] == "INF 02"
    assert list_images(cfg.images) == []
    for name in ("../data", "a/b", "", "..", "."):
        with pytest.raises(HTTPException):
            usb.package_metadata(cfg.images, name)
    (path / "link").symlink_to(cfg.images)
    with pytest.raises(HTTPException, match="dowiązanie"):
        usb.package_metadata(cfg.images, "INF 02")
    assert usb.list_packages(cfg.images)[0]["error"]
    (cfg.images / "usb-paczki" / "outside").symlink_to(cfg.data)
    with pytest.raises(HTTPException):
        usb.package_metadata(cfg.images, "outside")
    with pytest.raises(HTTPException):
        image_metadata(cfg.images, "usb-paczki")


def test_packages_endpoint_and_auth(cfg, client, logged):
    make_package(cfg)
    assert logged.get('/api/usb/packages').json()[0]["files"] == 2
    logged.post('/api/logout', json={})
    assert client.get('/api/usb/packages').status_code == 401
    assert client.post('/api/usb/prepare', json=body()).status_code == 401


def test_preview_order_and_confirmation(cfg, inv, logged):
    other = copy.deepcopy(inv.disks[1])
    other.update(identity="serial:USB-003", serial="USB-003", name="sdc", path="/dev/sdc")
    inv.disks.append(other)
    payload = body()
    payload.update(disks=["serial:USB-003", "serial:USB-002"], start=9)
    result = logged.post('/api/usb/preview', json=payload)
    assert result.status_code == 200
    assert [d["label"] for d in result.json()["disks"]] == ["EGZAMIN-9", "EGZAMIN-10"]
    assert not logged.get('/api/state').json()["jobs"]
    assert logged.post('/api/usb/prepare', json={**payload, "confirmation": "NIE"}).status_code == 422
    logged.headers.pop("X-CYC-Request")
    assert logged.post('/api/usb/prepare', json={**payload, "confirmation": "TAK"}).status_code == 403


@pytest.mark.parametrize("changes", [dict(protected=True), dict(tran="sata"),
    dict(tran="nvme"), dict(identifiable=False), dict(host_mounted=True), dict(complex_topology=True)])
def test_refuse_unsafe_targets(inv, logged, changes):
    inv.disks[1].update(changes)
    assert logged.post('/api/usb/prepare', json={**body(), "confirmation": "TAK"}).status_code == 409
    if changes.get("protected") or changes.get("tran"):
        assert logged.get('/api/state').json()["usb_disks"] == []
    assert logged.get('/api/state').json()["jobs"] == []


def test_endpoint_validation_is_atomic(cfg, inv, logged):
    path = make_package(cfg)
    with (path / "huge").open('wb') as stream:
        stream.truncate(2**32)
    payload = {**body(), "package": "egzamin", "confirmation": "TAK"}
    assert logged.post('/api/usb/prepare', json=payload).status_code == 422
    inv.disks[1]["size"] = 100 * usb.MIB
    assert logged.post('/api/usb/prepare', json={**payload, "filesystem": "ntfs"}).status_code == 422
    assert logged.post('/api/usb/prepare', json={**payload, "filesystem": "ext4"}).status_code == 422
    assert logged.post('/api/usb/prepare', json={**body(), "disks": ["serial:USB-002"] * 2, "confirmation": "TAK"}).status_code == 422
    assert logged.get('/api/state').json()["jobs"] == []


@pytest.mark.parametrize("package,status", [(None, "success"), ("egzamin", "success"), ("fail", "error")])
def test_jobs_logs_history_reporting(cfg, app, logged, package, status, monkeypatch):
    if package:
        make_package(cfg, package)
    reports = []
    monkeypatch.setattr(app.state.manager.reporter, "job", lambda j: reports.append(copy.deepcopy(j)))
    response = logged.post('/api/usb/prepare', json={**body(), "package": package, "confirmation": "TAK"})
    assert response.status_code == 201
    result = wait_for(logged, lambda s: s["jobs"] and s["jobs"][0]["status"] == status)["jobs"][0]
    assert result["kind"] == "usb" and result["disk"]["serial"] == "USB-002"
    assert result["label"] == "EGZAMIN-1"
    assert "SERIAL=USB-002" in logged.get(f"/api/jobs/{result['id']}/log").text
    saved = json.loads((cfg.data / "jobs.json").read_text())[0]
    assert saved["status"] == status and reports[0]["id"] == result["id"]


def test_parallel_reservations_cancellation_and_queue_revalidation(cfg, inv, logged):
    make_package(cfg, "slow")
    other = copy.deepcopy(inv.disks[1])
    other.update(identity="serial:USB-003", serial="USB-003", name="sdc", path="/dev/sdc")
    inv.disks.append(other)
    cfg.parallel = 2
    payload = {**body(), "package": "slow", "disks": ["serial:USB-002", "serial:USB-003"], "confirmation": "TAK"}
    jobs = logged.post('/api/usb/prepare', json=payload).json()
    wait_for(logged, lambda s: len(s["jobs"]) == 2 and all(j["percent"] == 25 for j in s["jobs"]))
    assert logged.post('/api/usb/prepare', json=payload).status_code == 409
    assert logged.post('/api/clone', json=dict(name="copy", disk="serial:USB-002")).status_code == 409
    for job in jobs:
        assert logged.post(f"/api/jobs/{job['id']}/cancel", json={"confirmation": "TAK"}).status_code == 200
    wait_for(logged, lambda s: all(j["status"] == "error" for j in s["jobs"]))


def test_queued_usb_is_revalidated(cfg, inv, logged):
    make_package(cfg, "slow")
    other = copy.deepcopy(inv.disks[1])
    other.update(identity="serial:USB-003", serial="USB-003", name="sdc", path="/dev/sdc")
    inv.disks.append(other)
    jobs = logged.post('/api/usb/prepare', json={**body(), "package": "slow", "disks": ["serial:USB-002", "serial:USB-003"], "confirmation": "TAK"}).json()
    wait_for(logged, lambda s: sorted(j["status"] for j in s["jobs"]) == ["queued", "running"])
    other["protected"] = True
    logged.post(f"/api/jobs/{jobs[0]['id']}/cancel", json={"confirmation": "TAK"})
    state = wait_for(logged, lambda s: all(j["status"] == "error" for j in s["jobs"]))
    queued = next(j for j in state["jobs"] if j["identity"] == "serial:USB-003")
    assert queued["started"] is None and "SYSTEMOWY" in queued["error"]


def test_copy_progress():
    job = dict(kind="usb")
    progress("1,024 50% 1.0MB/s", job)
    assert job["bytes_copied"] == 1024 and job["percent"] == 47.5


def test_reservation_is_held_during_mount_cleanup(cfg, inv, monkeypatch):
    import web.app as module
    async def scenario():
        cfg.data.mkdir()
        (cfg.data / "logs").mkdir()
        manager = Manager(cfg, inv)
        job = (await manager.usb_plan(USBPlan(**body()), reserve=True))[0]
        job["status"] = "running"
        reader = asyncio.StreamReader()
        reader.feed_eof()
        async def wait():
            return 0
        proc = SimpleNamespace(stdout=reader, wait=wait, returncode=0)
        entered, release = asyncio.Event(), asyncio.Event()
        async def cleanup(*a, **kw):
            entered.set()
            await release.wait()
        monkeypatch.setattr(module.os.path, 'ismount', lambda _: True)
        monkeypatch.setattr(module.asyncio, 'to_thread', cleanup)
        task = asyncio.create_task(manager.run(job, proc))
        await entered.wait()
        assert job["identity"] in manager.busy()
        release.set()
        await task
        assert job["identity"] not in manager.busy() and job["status"] == 'success'
    asyncio.run(scenario())


@pytest.mark.parametrize("filesystem,tool,ptype", [("fat32", "mkfs.fat", "0c"), ("ntfs", "mkfs.ntfs", "07"), ("exfat", "mkfs.exfat", "07")])
@pytest.mark.parametrize("corrupt", [False, True])
def test_worker_command_sequence_and_hash_verification(cfg, inv, monkeypatch, filesystem, tool, ptype, corrupt):
    source = make_package(cfg)
    mount = cfg.data / "mount"
    commands, mounted = [], set()
    disk = inv.disks[1]
    disk["mountpoints"] = ["/media/old"]
    def fake_run(args, input=None):
        commands.append((args, input))
        if args[0] == "mount":
            mounted.add(str(mount))
        if args[0] == "rsync":
            shutil.copytree(source, mount, dirs_exist_ok=True)
            if corrupt:
                (mount / 'plik.txt').write_text('BROKEN!')  # Same length, wrong SHA-256.
        if args[0] == "umount" and args[-1] == str(mount):
            mounted.discard(str(mount))
            # Simulate mount contents disappearing only after final unmount.
            if sum(c[0][0] == 'mount' for c in commands) == 2:
                shutil.rmtree(mount)
                mount.mkdir()
    monkeypatch.setattr(usb.os.path, "ismount", lambda p: str(p) in mounted)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: json.dumps({"blockdevices": [{"children": [{"path": "/dev/fake1", "type": "part"}]}]}))
    job = dict(disk=disk, filesystem=filesystem, label="EGZAMIN", package="egzamin")
    if corrupt:
        with pytest.raises(RuntimeError, match="Weryfikacja"):
            usb.prepare(job, cfg.images, mount, run=fake_run)
    else:
        usb.prepare(job, cfg.images, mount, run=fake_run)
    names = [args[0] for args, _ in commands]
    assert names[:5] == ['umount', 'wipefs', 'dd', 'dd', 'sfdisk']
    assert tool in names and names[-1] == 'umount'
    assert f'type={ptype}' in commands[4][1]
    assert 'seek=' + str(disk['size'] - 16 * usb.MIB) in commands[3][0]
    assert names.index('sync') < names.index('umount', 1)
    assert not mounted and not mount.exists()


@pytest.mark.parametrize("changes", [dict(protected=True), dict(tran="sata"), dict(host_mounted=True), dict(serial="REPLACED")])
def test_worker_rechecks_inventory_before_touching_devices(cfg, inv, monkeypatch, changes, capsys):
    disk = copy.deepcopy(inv.disks[1])
    job = dict(id="fake", identity=disk["identity"], disk=disk, package=None, filesystem="fat32", label="")
    payload = dict(job=job, images=str(cfg.images), data=str(cfg.data), protected_disks=[],
                   protected_serials=[], host_mountinfo=str(cfg.host_mountinfo))
    inv.disks[1].update(changes)
    monkeypatch.setattr(Inventory, 'snapshot', lambda _: (inv.disks, True))
    monkeypatch.setattr(sys, 'argv', ['usb', json.dumps(payload)])
    previous = usb.signal.getsignal(usb.signal.SIGTERM)
    try:
        assert usb.main() == 1
    finally:
        usb.signal.signal(usb.signal.SIGTERM, previous)
    assert '[ERROR]' in capsys.readouterr().out


@pytest.mark.parametrize("failure", ['umount', 'wipefs', 'dd', 'sfdisk', 'mkfs.fat', 'mount', 'rsync', 'sync'])
def test_worker_stops_on_command_errors_and_unmounts(cfg, inv, monkeypatch, failure):
    make_package(cfg)
    mount, mounted, commands = cfg.data / "mount", set(), []
    disk = copy.deepcopy(inv.disks[1])
    disk["mountpoints"] = ["/media/old"]
    def fake_run(args, input=None):
        commands.append(args[0])
        if args[0] == failure:
            raise RuntimeError('fixture command failure')
        if args[0] == 'mount':
            mounted.add(str(mount))
        elif args[0] == 'umount':
            mounted.discard(args[-1])
    monkeypatch.setattr(usb.os.path, 'ismount', lambda p: str(p) in mounted)
    monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: json.dumps({"blockdevices": [{"children": [{"path": "/dev/fake1", "type": "part"}]}]}))
    with pytest.raises(RuntimeError, match='fixture command failure'):
        usb.prepare(dict(disk=disk, filesystem='fat32', label='', package='egzamin'), cfg.images, mount, run=fake_run)
    assert not mounted and not mount.exists()
    assert commands[-1] in {failure, 'umount'}
    if failure == 'umount':
        assert commands == ['umount']


def test_check_after_hashing_prevents_wiping_replaced_disk(cfg, inv):
    make_package(cfg)
    def changed():
        raise RuntimeError('disk changed after hashing')
    # The default command runner is forbidden by no_device_commands.
    with pytest.raises(RuntimeError, match='disk changed'):
        usb.prepare(dict(disk=inv.disks[1], filesystem='fat32', label='', package='egzamin'),
                    cfg.images, cfg.data / 'mount', refresh_disk=changed)


def test_partitions_of_tree_and_flat_lsblk():
    from web.usb import partitions_of
    tree = {"blockdevices": [{"path": "/dev/sda", "type": "disk", "children": [{"path": "/dev/sda1", "type": "part"}]}]}
    flat = {"blockdevices": [{"path": "/dev/sda", "type": "disk"}, {"path": "/dev/sda1", "type": "part"}]}
    assert [p["path"] for p in partitions_of(tree)] == ["/dev/sda1"]
    assert [p["path"] for p in partitions_of(flat)] == ["/dev/sda1"]


def test_package_defaults_sidecar(tmp_path):
    from web.usb import list_packages
    root = tmp_path / "usb-paczki"; (root / "P1").mkdir(parents=True); (root / "P1" / "a.txt").write_text("x")
    (root / "P1.json").write_text('{"label": "PROGRAMY DOKUMENTACJA", "filesystem": "ntfs"}', encoding="utf-8")
    (root / "P2").mkdir(); (root / "P2.json").write_text("zly json")
    got = {p["name"]: p.get("defaults") for p in list_packages(tmp_path)}
    assert got["P1"] == {"label": "PROGRAMY DOKUMENTACJA", "filesystem": "ntfs"}
    assert got["P2"] == {}
