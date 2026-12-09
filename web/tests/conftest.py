import asyncio
import copy
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from web.app import Inventory, Settings, create_app, parse_lsblk

FIXTURES = Path(__file__).parent / "fixtures"


class FakeInventory(Inventory):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.disks = parse_lsblk(json.loads((FIXTURES / "sata.json").read_text()))
        self.disks += parse_lsblk(json.loads((FIXTURES / "usb.json").read_text()), lambda _: "USB-002")
        self.protection_ok = True
        self.error = ""

    async def refresh(self):
        self.last_refresh += 1

    async def loop(self, manager):
        while True:
            async with manager.lock:
                manager.check_missing(copy.deepcopy(self.disks))
            await asyncio.sleep(.02)

    async def rescan_loop(self):
        await asyncio.Event().wait()

    def rescan(self):
        # Never touch /sys of the test machine.
        self.rescans = getattr(self, "rescans", 0) + 1


def make_image(cfg, name="good", required=1000):
    path = cfg.images / name
    path.mkdir()
    (path / "metadata.txt").write_text(f"SOURCE_SIZE_BYTES={required}\nPARTITION_COUNT=2\nFAILED_PARTITIONS=0\nOS_TYPE=LINUX\nBOOT_MODE=UEFI\nBACKUP_DATE=2026-12-03\n")
    (path / "partition-table.sfdisk").write_text("label: gpt\n/dev/sda1 : start=2048, size=1, type=83\n/dev/sda2 : start=2049, size=1, type=82\n")
    for i in (1, 2):
        (path / f"partition_{i}.img.gz").write_bytes(b"not a real image")
    return path


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("CYC_CLONER_BIN", str(Path(__file__).parent / "fake_cloner.py"))
    settings = Settings(user="operator", password="tajne-ą", secret="test-secret", data=tmp_path / "data", images=tmp_path / "images", parallel=1)
    settings.usb_engine = str(Path(__file__).parent / "fake_usb.py")
    settings.images.mkdir()
    return settings


@pytest.fixture
def inv(cfg):
    return FakeInventory(cfg)


@pytest.fixture
def app(cfg, inv):
    return create_app(cfg, inv)


@pytest.fixture
def client(app):
    with TestClient(app) as client:
        yield client


@pytest.fixture
def logged(client):
    result = client.post("/api/login", json={"username": "operator", "password": "tajne-ą"}, headers={"X-CYC-Request": "1"})
    assert result.status_code == 200
    client.headers["X-CYC-Request"] = "1"
    return client
