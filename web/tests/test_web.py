import asyncio
import copy
import json
import time
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from web.app import (Inventory, Manager, create_app, device_ancestors, image_metadata,
                     list_images, mount_entries, parse_lsblk, progress, valid_name)
from web.tests.conftest import FIXTURES, make_image


def wait_for(client, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = client.get("/api/state").json()
        if predicate(state):
            return state
        time.sleep(.025)
    raise AssertionError(f"Timed out: {state}")


def restore(client, image="good", disks=("wwn:0x500abc",)):
    return client.post("/api/restore", json={"image": image, "disks": list(disks), "confirmation": "TAK"})


@pytest.mark.parametrize("fixture,expected", [("sata", "SATA-001"), ("nvme", "NVME-001"), ("usb", "")])
def test_parse_lsblk(fixture, expected):
    disks = parse_lsblk(json.loads((FIXTURES / f"{fixture}.json").read_text()))
    assert len(disks) == 1
    assert disks[0]["serial"] == expected
    assert disks[0]["size"] > 0
    assert disks[0]["mounted"] == (fixture == "nvme")
    assert disks[0]["identifiable"] == bool(expected)
    if fixture == "nvme":
        assert "/" in disks[0]["mountpoints"]  # LVM descendants included.


def test_serial_fallback_and_duplicate_identity():
    payload = json.loads((FIXTURES / "usb.json").read_text())
    result = parse_lsblk(payload, lambda _: "FALLBACK")
    assert result[0]["identity"] == "serial:FALLBACK"
    payload["blockdevices"].append(dict(payload["blockdevices"][0], name="sdc", path="/dev/sdc"))
    assert all(not d["identifiable"] for d in parse_lsblk(payload, lambda _: "FALLBACK"))


def test_auth(client):
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/jobs/anything/log").status_code == 401
    assert client.post("/api/restore", json={}).status_code == 401
    headers = {"X-CYC-Request": "1"}
    assert client.post("/api/login", json={"username": "operator", "password": "wrong"}, headers=headers).status_code == 401
    result = client.post("/api/login", json={"username": "operator", "password": "tajne-ą"}, headers=headers)
    assert result.status_code == 200
    cookie = result.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert client.get("/api/state").status_code == 200
    assert client.post("/api/jobs/clear").status_code == 403
    client.cookies.clear()
    client.cookies.set("cyc_session", "tampered")
    assert client.get("/api/state").status_code == 401


def test_login_limit(client):
    for _ in range(5):
        assert client.post("/api/login", json={"username": "x", "password": "wrong"}, headers={"X-CYC-Request": "1"}).status_code == 401
    assert client.post("/api/login", json={"username": "operator", "password": "tajne-ą"}, headers={"X-CYC-Request": "1", "X-Forwarded-For": "other"}).status_code == 429


def test_no_password_refuses_start(cfg, inv):
    cfg.password = ""
    with pytest.raises(RuntimeError, match="Brak CYC_PASSWORD"):
        with TestClient(create_app(cfg, inv)):
            pass


@pytest.mark.parametrize("name", ["../escape", "a/b", "a..b", "", "bad name", ";touch", "ą", "x" * 97, ".", "-x"])
def test_bad_image_name(name):
    with pytest.raises(HTTPException):
        valid_name(name)


@pytest.mark.parametrize("name", ["linux-01", "win_11.img", "_test", "ABC123"])
def test_good_image_name(name):
    assert valid_name(name) == name


def test_progress():
    job = {"partition_bytes": 1000}
    assert "\033" not in progress("\033[31mCompleted: 34.56%\033[0m", job)
    assert job["percent"] == 34.56
    progress("[INFO] Restoring partition 2/3 to /dev/sdb2...", job)
    assert (job["partition"], job["partitions"], job["percent"], job["partition_path"]) == (2, 3, 0, "/dev/sdb2")
    job["partition_bytes"] = 1000
    progress("500 bytes (500 B) copied, 1 s, 500 B/s", job)
    assert job["percent"] == 50
    progress("[INFO] Installing bootloader...", job)
    assert job["stage"] == "bootloader"
    progress("Backing up /dev/sda1 (filesystem: ext4)...", job)
    assert job["stage"] == "partycja"


@pytest.mark.parametrize("flag,reason", [("protected", "SYSTEMOWY"), ("mounted", "zamontowane")])
def test_refuse_unsafe_target(cfg, inv, logged, flag, reason):
    make_image(cfg)
    inv.disks[0][flag] = True
    response = restore(logged)
    assert response.status_code == 409 and reason in response.json()["detail"]
    assert logged.get("/api/state").json()["jobs"] == []


def test_refuse_unknown_protection(cfg, inv, logged):
    make_image(cfg)
    inv.protection_ok = False
    assert restore(logged).status_code == 409


def test_busy_source_and_target(cfg, logged):
    make_image(cfg, "slow")
    job = restore(logged, "slow").json()[0]
    wait_for(logged, lambda s: s["jobs"][0]["status"] == "running")
    assert restore(logged, "slow").status_code == 409
    assert logged.post("/api/clone", json={"disk": job["identity"], "name": "copy"}).status_code == 409
    assert logged.request("DELETE", "/api/images/slow", json={"confirmation": "TAK"}).status_code == 409
    assert logged.post(f"/api/jobs/{job['id']}/cancel", json={"confirmation": "NO"}).status_code == 422
    assert logged.post(f"/api/jobs/{job['id']}/cancel", json={"confirmation": "TAK"}).status_code == 200
    result = wait_for(logged, lambda s: s["jobs"][0]["status"] == "error")["jobs"][0]
    assert "Anulowano" in result["error"]


@pytest.mark.parametrize("image,expected,code", [("good", "success", 0), ("fail", "error", 1), ("logged", "error", 0)])
def test_engine_state_machine(cfg, logged, image, expected, code):
    make_image(cfg, image)
    job = restore(logged, image).json()[0]
    result = wait_for(logged, lambda s: s["jobs"][0]["status"] not in ("queued", "running", "cancelling"))["jobs"][0]
    assert result["status"] == expected and result["exit_code"] == code
    assert result["disk"]["serial"] == "SATA-001"
    text = logged.get(f"/api/jobs/{job['id']}/log").text
    assert "\033[" not in text
    assert "Completed: 62.50%" in text  # Progress redirected into LOG_FILE.
    assert len(result["tail"]) <= 20
    assert (cfg.data / "jobs.json").is_file()
    if expected == "error":
        assert "Testowy błąd" in result["error"]


def test_parallel_limit_queue_and_hot_swap(cfg, inv, logged):
    make_image(cfg, "slow")
    jobs = restore(logged, "slow", ("wwn:0x500abc", "serial:USB-002")).json()
    result = wait_for(logged, lambda s: sorted(j["status"] for j in s["jobs"]) == ["queued", "running"])
    running = next(j for j in result["jobs"] if j["status"] == "running")
    old = copy.deepcopy(inv.disks[0])
    # sdX immediately reused by another disk must never inherit the process.
    inv.disks[0]["identity"] = "serial:REPLACED"
    result = wait_for(logged, lambda s: any(j["id"] == running["id"] and j["status"] == "error" for j in s["jobs"]))
    failed = next(j for j in result["jobs"] if j["id"] == running["id"])
    assert "dysk zniknął" in failed["error"]
    assert failed["disk"]["serial"] == old["serial"]
    assert len(jobs) == 2


def test_clone_reserves_name_and_passes_optional_argument(cfg, logged):
    result = logged.post("/api/clone", json={"name": "slow_copy", "disk": "wwn:0x500abc"})
    assert result.status_code == 201
    assert logged.post("/api/clone", json={"name": "slow_copy", "disk": "serial:USB-002"}).status_code == 409
    job = result.json()[0]
    wait_for(logged, lambda s: s["jobs"][0]["status"] == "running")
    logged.post(f"/api/jobs/{job['id']}/cancel", json={"confirmation": "TAK"})


def test_target_capacity_and_confirmation(cfg, logged):
    make_image(cfg, required=10**15)
    assert restore(logged).status_code == 409
    assert logged.post("/api/restore", json={"image": "good", "disks": ["wwn:0x500abc"], "confirmation": "yes"}).status_code == 422


def test_restart_marks_queued_and_running_as_error(cfg, inv, logged):
    make_image(cfg)
    restore(logged)
    result = wait_for(logged, lambda s: s["jobs"][0]["status"] == "success")
    saved = result["jobs"][0]
    for status in ("queued", "running", "cancelling"):
        saved["status"] = status
        (cfg.data / "jobs.json").write_text(json.dumps([saved]))
        mgr = Manager(cfg, inv)
        mgr.load()
        assert mgr.jobs[saved["id"]]["status"] == "error"
        assert mgr.jobs[saved["id"]]["error"] == "przerwane restartem"


def test_image_metadata_and_delete(cfg, logged):
    path = make_image(cfg)
    image = image_metadata(cfg.images, "good")
    assert image["required_bytes"] == 1000 and image["restorable"]
    assert list_images(cfg.images)[0]["disk_bytes"] > 0
    assert logged.request("DELETE", "/api/images/good", json={"confirmation": "NO"}).status_code == 422
    assert logged.request("DELETE", "/api/images/good", json={"confirmation": "TAK"}).status_code == 200
    assert not path.exists()
    outside = cfg.data / "outside"
    outside.mkdir()
    (cfg.images / "linked").symlink_to(outside, target_is_directory=True)
    assert logged.request("DELETE", "/api/images/linked", json={"confirmation": "TAK"}).status_code == 404
    assert outside.exists()


def test_clear_completed_preserves_active(cfg, logged):
    make_image(cfg)
    restore(logged)
    wait_for(logged, lambda s: s["jobs"][0]["status"] == "success")
    logged.post("/api/clone", json={"name": "slow_copy", "disk": "serial:USB-002"})
    assert logged.post("/api/jobs/clear", json={}).status_code == 200
    jobs = logged.get("/api/state").json()["jobs"]
    assert len(jobs) == 1 and jobs[0]["image"] == "slow_copy"
    assert len(list((cfg.data / "logs").glob("*.log"))) == 1


def test_mountinfo_and_device_mapper_ancestors(tmp_path):
    assert mount_entries("21 1 8:1 / / rw - ext4 /dev/sda1 rw\n22 1 8:2 / /media/my\\040disk rw - ext4 /dev/sda2 rw") == [("8:1", "/"), ("8:2", "/media/my disk")]
    sys = tmp_path / "sys"
    disk = sys / "devices/block/sda"
    part = disk / "sda1"
    part.mkdir(parents=True)
    (part / "partition").touch()
    (part / "dev").write_text("8:1")
    dm = sys / "devices/block/dm-0"
    (dm / "slaves").mkdir(parents=True)
    (dm / "slaves/sda1").symlink_to(part, target_is_directory=True)
    (sys / "dev/block").mkdir(parents=True)
    (sys / "dev/block/8:1").symlink_to(part, target_is_directory=True)
    (sys / "dev/block/253:0").symlink_to(dm, target_is_directory=True)
    assert device_ancestors("253:0", sys) == {"dm-0", "sda1", "sda"}


def test_two_processes_run_in_parallel_with_separate_logs(cfg, inv):
    cfg.parallel = 2
    make_image(cfg, "slow_parallel")
    with TestClient(create_app(cfg, inv)) as client:
        client.headers["X-CYC-Request"] = "1"
        client.post("/api/login", json={"username": cfg.user, "password": cfg.password})
        created = restore(client, "slow_parallel", ("wwn:0x500abc", "serial:USB-002")).json()
        result = wait_for(client, lambda s: len(s["jobs"]) == 2 and all(j["status"] == "running" and j.get("percent") == 62.5 for j in s["jobs"]))
        assert len({j["id"] for j in result["jobs"]}) == 2
        for job in created:
            text = client.get(f"/api/jobs/{job['id']}/log").text
            assert job["disk"]["serial"] in text
            assert "Completed: 62.50%" in text
            client.post(f"/api/jobs/{job['id']}/cancel", json={"confirmation": "TAK"})
        wait_for(client, lambda s: all(j["status"] == "error" for j in s["jobs"]))


def test_queued_disk_renamed_is_resolved_by_identity(cfg, inv, logged):
    make_image(cfg, "slow")
    restore(logged, "slow", ("wwn:0x500abc", "serial:USB-002"))
    result = wait_for(logged, lambda s: any(j["status"] == "running" for j in s["jobs"]))
    running = next(j for j in result["jobs"] if j["status"] == "running")
    inv.disks[1].update(name="sdf", path="/dev/sdf")
    logged.post(f"/api/jobs/{running['id']}/cancel", json={"confirmation": "TAK"})
    result = wait_for(logged, lambda s: any(j["identity"] == "serial:USB-002" and j["status"] == "running" for j in s["jobs"]))
    moved = next(j for j in result["jobs"] if j["identity"] == "serial:USB-002")
    assert moved["disk"]["path"] == "/dev/sdf"


def test_revalidate_queued_disk_before_start(cfg, inv, logged):
    make_image(cfg, "slow")
    restore(logged, "slow", ("wwn:0x500abc", "serial:USB-002"))
    result = wait_for(logged, lambda s: any(j["status"] == "running" for j in s["jobs"]))
    first = next(j for j in result["jobs"] if j["status"] == "running")
    inv.disks[1]["protected"] = True
    logged.post(f"/api/jobs/{first['id']}/cancel", json={"confirmation": "TAK"})
    result = wait_for(logged, lambda s: all(j["status"] == "error" for j in s["jobs"]))
    protected = next(j for j in result["jobs"] if j["identity"] == "serial:USB-002")
    assert protected["started"] is None and "SYSTEMOWY" in protected["error"]


def test_unfinished_image_marker_survives_history_clear(cfg, logged):
    make_image(cfg, "broken")
    marker = cfg.images / ".broken.cyc-incomplete"
    marker.write_text("interrupted")
    assert not image_metadata(cfg.images, "broken")["restorable"]
    assert restore(logged, "broken").status_code == 409
    logged.post("/api/jobs/clear", json={})
    assert marker.exists()
    assert logged.request("DELETE", "/api/images/broken", json={"confirmation": "TAK"}).status_code == 200
    assert not marker.exists()


def test_unknown_or_ambiguous_device_is_refused(cfg, inv, logged):
    make_image(cfg)
    inv.disks[0]["identifiable"] = False
    assert restore(logged).status_code == 409
    assert restore(logged, disks=("serial:missing",)).status_code == 409


def test_refresh_and_state_do_not_scan_on_every_poll(cfg, inv, logged):
    before = inv.last_refresh
    for _ in range(10):
        assert logged.get("/api/state").status_code == 200
    assert inv.last_refresh == before


def test_host_root_image_and_mounted_disk_protection(cfg, monkeypatch):
    import web.app as module
    cfg.data.mkdir()
    raw = json.loads((FIXTURES / "sata.json").read_text())
    raw["blockdevices"] += json.loads((FIXTURES / "usb.json").read_text())["blockdevices"]
    host = cfg.data.parent / "host-mountinfo"
    host.write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n2 0 8:17 / /media/usb rw - ext4 /dev/sdb1 rw\n")
    cfg.host_mountinfo = host
    original_read = Path.read_text
    local = f"3 0 0:1 / / rw - overlay overlay rw\n4 0 8:17 / {cfg.images} rw - ext4 /dev/sdb1 rw\n"
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **kw: local if str(self) == "/proc/1/mountinfo" else original_read(self, *a, **kw))
    monkeypatch.setattr(module, "command", lambda *a, **kw: json.dumps(raw))
    monkeypatch.setattr(module, "device_ancestors", lambda dev: {"sda", "sda1"} if dev == "8:1" else {"sdb", "sdb1"} if dev == "8:17" else set())
    inv = Inventory(cfg)
    monkeypatch.setattr(inv, "serial", lambda _: "USB-002")
    disks, safe = inv.snapshot()
    assert safe
    assert all(d["protected"] and d["mounted"] for d in disks)
    host.write_text("1 0 0:1 / / rw - overlay overlay rw\n")
    _, safe = inv.snapshot()
    assert not safe
    cfg.protected_serials = {"SATA-001"}
    _, safe = inv.snapshot()
    assert safe


def test_history_survives_application_restart(cfg, inv):
    make_image(cfg)
    def login(client):
        client.headers["X-CYC-Request"] = "1"
        assert client.post("/api/login", json={"username": cfg.user, "password": cfg.password}).status_code == 200
    with TestClient(create_app(cfg, inv)) as client:
        login(client)
        job = restore(client).json()[0]
        wait_for(client, lambda s: s["jobs"][0]["status"] == "success")
    with TestClient(create_app(cfg, inv)) as client:
        login(client)
        saved = client.get("/api/state").json()["jobs"][0]
        assert saved["id"] == job["id"] and saved["status"] == "success"
        assert "Completed: 62.50%" in client.get(f"/api/jobs/{job['id']}/log").text


def test_static_ui_and_logout(logged):
    html = logged.get("/")
    assert 'lang="pl"' in html.text
    assert '<title>CycCloner2000 — Cycrus</title>' in html.text
    assert logged.get("/static/app.js").status_code == 200
    assert logged.get("/static/app.css").status_code == 200
    assert logged.post("/api/logout", json={}).status_code == 200
    assert logged.get("/api/state").status_code == 401


def test_frontend_tables_branding_and_csp(client):
    class Markup(HTMLParser):
        def __init__(self):
            super().__init__()
            self.elements = []

        def handle_starttag(self, tag, attrs):
            self.elements.append((tag, dict(attrs)))

    response = client.get("/")
    markup = Markup()
    markup.feed(response.text)
    assert {attrs["id"] for tag, attrs in markup.elements if tag == "tbody"} == {"disks", "usb-disks", "jobs", "images"}
    logos = [attrs for tag, attrs in markup.elements if tag == "img"]
    assert len(logos) == 2  # Login and dashboard.
    assert all(logo["src"] == "/static/img/logo.png" and logo["alt"] for logo in logos)
    assert any(tag == "link" and attrs.get("rel") == "icon" and attrs.get("href") == "/static/img/favicon.png"
               for tag, attrs in markup.elements)
    for asset in ("logo.png", "favicon.png"):
        image = client.get(f"/static/img/{asset}")
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"
        assert image.content.startswith(b"\x89PNG\r\n\x1a\n")
    for tag, attrs in markup.elements:
        assert tag != "style"
        assert "style" not in attrs
        assert not any(attr.startswith("on") for attr in attrs)
        if tag == "script":
            assert attrs.get("src") == "/static/app.js"
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "style-src 'self'" in csp
    assert "unsafe-inline" not in csp


def test_queued_disk_disappears_without_waiting_for_a_slot(cfg, inv, logged):
    make_image(cfg, "slow")
    restore(logged, "slow", ("wwn:0x500abc", "serial:USB-002"))
    wait_for(logged, lambda s: any(j["status"] == "running" for j in s["jobs"]))
    inv.disks.pop()
    result = wait_for(logged, lambda s: any(j["identity"] == "serial:USB-002" and j["status"] == "error" for j in s["jobs"]))
    queued = next(j for j in result["jobs"] if j["identity"] == "serial:USB-002")
    assert queued["started"] is None and "dysk zniknął" in queued["error"]
    assert any(j["status"] == "running" for j in result["jobs"])


def test_manual_disk_rescan(logged, inv):
    before = inv.last_refresh
    assert logged.post("/api/disks/rescan", json={}).status_code == 200
    assert inv.rescans == 1 and inv.last_refresh > before


def test_manual_disk_rescan_requires_session_and_csrf(client):
    assert client.post("/api/disks/rescan", json={}).status_code == 401
