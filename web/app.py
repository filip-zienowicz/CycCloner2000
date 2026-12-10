"""Panel stacji klonującej. Import nie wykonuje żadnego dostępu do urządzeń.

Uruchamiaj dokładnie jeden worker: kolejka i rezerwacje dysków należą do procesu.
"""
import asyncio
import base64
import contextlib
import codecs
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from web.reporting import Reporter
from web.usb import is_usb, list_packages, package_metadata, validate_capacity, volume_label

LOG = logging.getLogger("cyc.web")
ACTIVE = {"queued", "running", "cancelling"}
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}\Z")
LSBLK = ["lsblk", "-J", "-b", "-o",
         "NAME,PATH,SIZE,MODEL,SERIAL,WWN,TRAN,TYPE,RM,HOTPLUG,MOUNTPOINTS,FSTYPE,LABEL,LOG-SEC"]


def valid_name(name):
    if not NAME.fullmatch(name) or ".." in name:
        raise HTTPException(422, "Nazwa: 1–96 liter ASCII, cyfr, _, . lub -; początek: litera, cyfra lub _. Bez '..'.")
    return name


def split_env(value):
    return set(filter(None, re.split(r"[,\s]+", value)))


@dataclass
class Settings:
    user: str = field(default_factory=lambda: os.getenv("CYC_USER", "admin"))
    password: str = field(default_factory=lambda: os.getenv("CYC_PASSWORD", ""))
    secret: str = field(default_factory=lambda: os.getenv("CYC_SECRET") or secrets.token_hex(32))
    data: Path = field(default_factory=lambda: Path(os.getenv("CYC_DATA_DIR", "/data")))
    images: Path = field(default_factory=lambda: Path(os.getenv("BACKUP_DIR", "/images")))
    engine: str = field(default_factory=lambda: os.getenv("CYC_CLONER_BIN", "/opt/cyccloner/cyc-cloner.sh"))
    usb_engine: str = field(default_factory=lambda: os.getenv("CYC_USB_BIN", ""))
    parallel: int = field(default_factory=lambda: max(1, int(os.getenv("CYC_MAX_PARALLEL", "8"))))
    protected_disks: set = field(default_factory=lambda: split_env(os.getenv("CYC_PROTECTED_DISKS", "")))
    protected_serials: set = field(default_factory=lambda: split_env(os.getenv("CYC_PROTECTED_SERIALS", "")))
    secure_cookie: bool = field(default_factory=lambda: os.getenv("CYC_COOKIE_SECURE", "false").lower() == "true")
    smart: bool = field(default_factory=lambda: os.getenv("CYC_SMART", "false").lower() == "true")
    host_mountinfo: Path = field(default_factory=lambda: Path(os.getenv("CYC_HOST_MOUNTINFO", "/host/proc/1/mountinfo")))


def command(args, timeout=10):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=True)
    return result.stdout


def walk(node):
    yield node
    for child in node.get("children", []):
        yield from walk(child)


def parse_lsblk(payload, serial_lookup=lambda path: ""):
    """Keep topology, including mounted LVM/MD descendants, for safety checks."""
    result = []
    for node in payload.get("blockdevices", []):
        if node.get("type") != "disk" or re.match(r"^(loop|zram|sr|ram)", node["name"]):
            continue
        disk = {k: node.get(k) for k in ("name", "path", "model", "serial", "wwn", "tran", "rm", "hotplug")}
        disk["path"] = disk["path"] or "/dev/" + disk["name"]
        for key in ("model", "serial", "wwn"):
            disk[key] = str(disk[key] or "").strip()
        disk["serial"] = disk["serial"] or serial_lookup(disk["path"])
        disk["size"] = int(node.get("size") or 0)
        disk["sector_size"] = int(node.get("log-sec") or 512)
        disk["labels"] = [str(n["label"]) for n in walk(node) if n.get("label")]
        disk["usb"] = is_usb(disk)
        disk["complex_topology"] = any(n.get("type") not in {"disk", "part"} for n in walk(node))
        disk["identity"] = ("wwn:" + disk["wwn"] if disk["wwn"] else
                            "serial:" + disk["serial"] if disk["serial"] else "")
        disk["partitions"] = [{"path": n.get("path") or "/dev/" + n["name"],
                               "size": int(n.get("size") or 0), "fstype": n.get("fstype")}
                              for n in walk(node) if n.get("type") == "part"]
        disk["mountpoints"] = sorted({m for n in walk(node) for m in (n.get("mountpoints") or []) if m})
        disk["mounted"] = bool(disk["mountpoints"])
        disk["protected"] = False
        disk["smart"] = "—"
        result.append(disk)
    counts = defaultdict(int)
    for disk in result:
        counts[disk["identity"]] += 1
    for disk in result:
        disk["identifiable"] = bool(disk["identity"]) and counts[disk["identity"]] == 1
    return result


def mount_entries(text):
    entries = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) > 6 and "-" in parts:
            entries.append((parts[2], re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), parts[4])))
    return entries


def device_ancestors(devnum, sysroot=Path("/sys"), seen=None):
    """Map mount major:minor through partitions, device-mapper and MD slaves."""
    seen = set() if seen is None else seen
    if devnum in seen:
        return set()
    seen.add(devnum)
    link = sysroot / "dev/block" / devnum
    if not link.exists():
        return set()
    resolved = link.resolve()
    names = {resolved.name}
    if (resolved / "partition").exists():
        names.add(resolved.parent.name)
    for slave in (resolved / "slaves").glob("*"):
        with contextlib.suppress(OSError):
            names |= device_ancestors((slave / "dev").read_text().strip(), sysroot, seen)
    return names


class Inventory:
    def __init__(self, cfg):
        self.cfg = cfg
        self.disks = []
        self.error = "Trwa wykrywanie dysków"
        self.protection_ok = False
        self.smart_cache = {}
        self.last_refresh = 0
        self.failure_since = None
        self.failure_reported = False

    def serial(self, path):
        # Query every snapshot: sdX may now be a different physical device.
        try:
            props = command(["udevadm", "info", "--query=property", "--name=" + path], 3)
            return next((line.split("=", 1)[1] for line in props.splitlines()
                         if line.startswith("ID_SERIAL_SHORT=")), "")
        except (OSError, subprocess.SubprocessError):
            return ""

    def snapshot(self):
        disks = parse_lsblk(json.loads(command(LSBLK, timeout=20)), self.serial)
        host_entries = mount_entries(self.cfg.host_mountinfo.read_text()) if self.cfg.host_mountinfo.exists() else []
        local_entries = mount_entries(Path("/proc/1/mountinfo").read_text())
        protected = set()
        mounted = set()
        root_found = False
        for devnum, mountpoint in host_entries:
            names = device_ancestors(devnum)
            mounted |= names
            if mountpoint == "/":
                protected |= names
                root_found = bool(names)
        # Outside Docker /proc/1 can be the host; overlay roots deliberately do not count.
        for devnum, mountpoint in local_entries:
            if mountpoint in ("/", str(self.cfg.images.resolve()), str(self.cfg.data.resolve())):
                names = device_ancestors(devnum)
                protected |= names
                if mountpoint == "/":
                    root_found |= bool(names)
        for path in (self.cfg.images, self.cfg.data):
            dev = path.stat().st_dev
            protected |= device_ancestors(f"{os.major(dev)}:{os.minor(dev)}")
        manual_match = False
        for disk in disks:
            disk["protected"] = (disk["name"] in protected or
                                 disk["name"] in self.cfg.protected_disks or
                                 disk["path"] in self.cfg.protected_disks or
                                 disk["serial"] in self.cfg.protected_serials or
                                 disk["wwn"] in self.cfg.protected_serials)
            manual_match |= (disk["name"] in self.cfg.protected_disks or
                             disk["path"] in self.cfg.protected_disks or
                             disk["serial"] in self.cfg.protected_serials or
                             disk["wwn"] in self.cfg.protected_serials)
            disk["mounted"] |= disk["name"] in mounted
            disk["host_mounted"] = disk["name"] in mounted
            disk["smart"] = self.smart_cache.get(disk["identity"], (0, "—"))[1]
        return disks, root_found or manual_match

    async def refresh(self):
        try:
            disks, protection_ok = await asyncio.to_thread(self.snapshot)
            self.disks, self.protection_ok = disks, protection_ok
            self.error = "" if protection_ok else "Nie ustalono dysku systemowego. Ustaw CYC_PROTECTED_SERIALS lub CYC_PROTECTED_DISKS. Operacje zablokowane."
            self.last_refresh = time.time()
            self.visibility(protection_ok)
        except Exception as exc:
            self.error = "Błąd wykrywania dysków: " + str(exc)
            self.protection_ok = False
            self.visibility(False)
            raise HTTPException(503, self.error) from exc

    def visibility(self, ok):
        if ok:
            self.failure_since = None
            self.failure_reported = False
        elif self.failure_since is None:
            self.failure_since = time.monotonic()

    def rescan(self):
        for scan in Path("/sys/class/scsi_host").glob("host*/scan"):
            try:
                scan.write_text("- - -\n")
            except OSError as exc:
                LOG.warning("Skan %s: %s", scan, exc)
        command(["udevadm", "settle", "--timeout=3"], 5)

    async def loop(self, manager):
        while True:
            await self.poll(manager)
            await asyncio.sleep(2)

    async def poll(self, manager):
        ok = False
        try:
            await self.refresh()
            ok = self.protection_ok
        except HTTPException:
            pass
        async with manager.lock:
            self.visibility(ok)
            if ok:
                manager.check_missing(self.disks)
            else:
                # Retain the last snapshot for display; block new starts, but
                # tolerate transient lsblk failures during heavy I/O.
                manager.missing.clear()
                if time.monotonic() - self.failure_since >= 30:
                    if not self.failure_reported:
                        manager.reporter.inventory(self.error)
                        self.failure_reported = True
                    manager.stop_running("Utracono bezpieczny odczyt listy dysków przez co najmniej 30 s")

    async def rescan_loop(self):
        while True:
            try:
                await asyncio.to_thread(self.rescan)
            except (OSError, subprocess.SubprocessError) as exc:
                LOG.warning("Hot-swap: %s", exc)
            await asyncio.sleep(5)

    async def smart_loop(self):
        while True:
            for disk in list(self.disks):
                key = disk["identity"]
                if not key or time.time() - self.smart_cache.get(key, (0, ""))[0] < 300:
                    continue
                try:
                    proc = await asyncio.to_thread(subprocess.run, ["smartctl", "-H", disk["path"]],
                                                   capture_output=True, text=True, timeout=8)
                    text = proc.stdout + proc.stderr
                    health = "FAILED" if re.search(r"FAILED|BAD", text) else "PASSED" if re.search(r"PASSED|Health Status: OK", text) else "NIEDOSTĘPNY"
                except (OSError, subprocess.SubprocessError):
                    health = "NIEDOSTĘPNY"
                self.smart_cache[key] = (time.time(), health)
            await asyncio.sleep(30)


def progress(line, job):
    line = ANSI.sub("", line)
    match = re.match(r"\[USB\] (\d+) (.+)", line)
    if match:
        job.update(percent=min(100, int(match[1])), stage=match[2])
    if job.get("kind") == "usb":
        match = re.match(r"\s*([\d,]+)\s+(\d+)%\s", line)
        if match:
            job.update(bytes_copied=int(match[1].replace(",", "")),
                       percent=25 + .45 * min(100, int(match[2])), stage="kopiowanie paczki")
    match = re.search(r"Restoring partition (\d+)/(\d+).*?(/dev/\S+)", line)
    if match:
        job.update(partition=int(match[1]), partitions=int(match[2]), partition_path=match[3].rstrip("."), partition_bytes=0, bytes_copied=0, percent=0, stage="partycja")
    match = re.search(r"Backing up (/dev/\S+) \(filesystem:", line)
    if match:
        job.update(partition=job.get("partition", 0) + 1, partition_path=match[1], partition_bytes=0, bytes_copied=0, percent=0, stage="partycja")
    if "partition table" in line.lower():
        job.update(stage="tablica partycji", percent=0)
    if re.search(r"Installing .*?(?:bootloader|GRUB)", line):
        job.update(stage="bootloader", percent=0)
    match = re.search(r"Completed:\s*([\d.]+)%", line, re.I)
    if match:
        job["percent"] = min(100, max(0, float(match[1])))
    match = re.search(r"(?:^|\s)(\d+) bytes.*copied", line)
    if match:
        job["bytes_copied"] = int(match[1])
        total = job.get("partition_bytes", 0)
        if total:
            job["percent"] = min(100, 100 * int(match[1]) / total)
    return line


class Manager:
    def __init__(self, cfg, inventory, reporter=None):
        self.cfg, self.inventory = cfg, inventory
        self.jobs = {}
        self.processes = {}
        self.tasks = set()
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.stopping = False
        self.history = cfg.data / "jobs.json"
        self.missing = {}
        self.reporter = reporter or Reporter(cfg)

    def load(self):
        if self.history.exists():
            # Refuse startup on corrupt history rather than silently losing reservations.
            self.jobs = {job["id"]: job for job in json.loads(self.history.read_text())}
            for job in self.jobs.values():
                if job["status"] in ACTIVE:
                    job.update(status="error", error="przerwane restartem", finished=time.time(), warning=True)
                    job.pop("report_scheduled", None)
                    self.append(job, "[ERROR] przerwane restartem")
                    self.reporter.job(job)
            self.save()

    def save(self):
        tmp = self.history.with_suffix(".tmp")
        with tmp.open("w") as stream:
            json.dump(list(self.jobs.values()), stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(self.history)

    def log_path(self, job):
        return self.cfg.data / "logs" / (job["id"] + ".log")

    def append(self, job, line):
        with self.log_path(job).open("a") as stream:
            stream.write(line + "\n")
        job["tail"] = (job.get("tail", []) + [line])[-20:]
        job["report_tail"] = (job.get("report_tail", []) + [line])[-30:]
        if "[ERROR]" in line:
            job.setdefault("first_error", line)
            job["errors"] = (job.get("errors", []) + [line])[-5:]

    def busy(self):
        return {job["identity"] for job in self.jobs.values() if job["status"] in ACTIVE}

    def image_busy(self, name):
        return any(j["kind"] != "usb" and j["image"] == name and j["status"] in ACTIVE for j in self.jobs.values())

    def disk(self, identity):
        matches = [d for d in self.inventory.disks if d["identity"] == identity]
        if len(matches) != 1 or not matches[0]["identifiable"]:
            raise HTTPException(409, "Dysk zniknął lub nie ma jednoznacznego SERIAL/WWN")
        return matches[0]

    def validate_disk(self, disk, own_id=None, allow_mounted=False):
        if not self.inventory.protection_ok:
            raise HTTPException(409, self.inventory.error or "Nie ustalono dysku systemowego")
        if disk["protected"]:
            raise HTTPException(409, "Dysk SYSTEMOWY jest chroniony")
        if disk["mounted"] and not allow_mounted:
            raise HTTPException(409, "Dysk ma zamontowane partycje (także na hoście)")
        if any(j["identity"] == disk["identity"] and j["status"] in ACTIVE and j["id"] != own_id for j in self.jobs.values()):
            raise HTTPException(409, "Dysk zajęty przez zadanie")

    def validate_usb_disk(self, disk, own_id=None):
        self.validate_disk(disk, own_id, allow_mounted=True)
        if not is_usb(disk):
            raise HTTPException(409, "Wybierz wyłącznie pendrive USB; SATA/NVMe są niedozwolone")
        if disk.get("host_mounted"):
            raise HTTPException(409, "Najpierw odmontuj pendrive na hoście")
        if disk.get("complex_topology"):
            raise HTTPException(409, "Pendrive zawiera urządzenia LVM/RAID/crypt")

    async def usb_plan(self, body, reserve=False):
        async with self.lock:
            await self.inventory.refresh()
            if len(set(body.disks)) != len(body.disks):
                raise HTTPException(422, "Wybierz różne dyski")
            meta = await asyncio.to_thread(package_metadata, self.cfg.images, body.package)
            plan = []
            for index, identity in enumerate(body.disks):
                disk = self.disk(identity)
                self.validate_usb_disk(disk)
                label = volume_label(body.label, body.start + index, body.filesystem)
                validate_capacity(meta, disk, body.filesystem)
                plan.append(dict(disk=dict(disk), label=label, number=body.start + index))
            if not reserve:
                return dict(package=meta, filesystem=body.filesystem, disks=plan)
            created = []
            for item in plan:
                disk = item["disk"]
                job = dict(id=uuid.uuid4().hex, kind="usb", image=body.package or "(pusta)",
                           package=body.package, filesystem=body.filesystem, label=item["label"],
                           number=item["number"], identity=disk["identity"], disk=disk,
                           status="queued", created=time.time(), started=None, finished=None,
                           exit_code=None, percent=0, stage="kolejka", partition=0, partitions=1,
                           tail=[], errors=[], error="")
                self.jobs[job["id"]] = job
                self.append(job, f"usb {job['image']} -> {disk['name']} SERIAL={disk['serial']} FS={body.filesystem} LABEL={job['label']}")
                created.append(job)
            self.save()
            self.wake.set()
            return created

    async def submit(self, kind, image, identities):
        async with self.lock:
            await self.inventory.refresh()  # Fresh safety/identity check; never trust browser fields.
            valid_name(image)
            if len(set(identities)) != len(identities) or not identities:
                raise HTTPException(422, "Wybierz różne dyski")
            if kind == "clone":
                if len(identities) != 1:
                    raise HTTPException(422, "Wybierz jeden dysk źródłowy")
                if (self.cfg.images / image).exists() or self.image_busy(image):
                    raise HTTPException(409, "Nazwa obrazu jest już używana")
                metadata = {}
            else:
                metadata = image_metadata(self.cfg.images, image)
                if not metadata["restorable"]:
                    raise HTTPException(409, "Obraz jest niekompletny lub brakuje wymaganej pojemności")
                if self.image_busy(image) and any(j["kind"] == "clone" and j["image"] == image and j["status"] in ACTIVE for j in self.jobs.values()):
                    raise HTTPException(409, "Obraz jest właśnie tworzony")
            disks = [self.disk(i) for i in identities]
            for disk in disks:
                self.validate_disk(disk)
                if kind == "restore" and disk["size"] < metadata["required_bytes"]:
                    raise HTTPException(409, f"{disk['name']}: za mały dysk")
            created = []
            for disk in disks:
                job = dict(id=uuid.uuid4().hex, kind=kind, image=image, identity=disk["identity"],
                           disk=dict(disk), status="queued", created=time.time(), started=None,
                           finished=None, exit_code=None, percent=0, stage="kolejka", partition=0,
                           partitions=len(disk["partitions"]) if kind == "clone" else metadata["partitions"],
                           tail=[], errors=[], error="")
                self.jobs[job["id"]] = job
                self.append(job, f"{kind} {image} -> {disk['name']} SERIAL={disk['serial']} WWN={disk['wwn']}")
                created.append(job)
            self.save()
            self.wake.set()
            return created

    def signal_group(self, job_id, sig):
        proc = self.processes.get(job_id)
        if proc:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, sig)

    async def kill_later(self, job_id):
        await asyncio.sleep(3)
        self.signal_group(job_id, signal.SIGKILL)

    def track(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def cancel(self, job, reason="Anulowano przez operatora"):
        if job["status"] not in ACTIVE:
            raise HTTPException(409, "Zadanie jest już zakończone")
        job["error"] = reason
        job["operator_cancelled"] = reason == "Anulowano przez operatora"
        job["warning"] = not job["operator_cancelled"]
        self.append(job, "[ERROR] " + reason)
        if job["status"] == "queued":
            job.update(status="error", finished=time.time())
            self.reporter.job(job)
        else:
            job["status"] = "cancelling"
            self.signal_group(job["id"], signal.SIGTERM)
            self.track(self.kill_later(job["id"]))
        self.save()
        self.wake.set()

    def stop_running(self, reason):
        for job in self.jobs.values():
            if job["status"] == "running":
                self.cancel(job, reason)

    @staticmethod
    def same_disk(before, after):
        return all(before.get(key) == after.get(key) for key in ("serial", "wwn", "model", "size"))

    def check_missing(self, disks):
        for job in self.jobs.values():
            if job["status"] not in {"queued", "running"}:
                self.missing.pop(job["id"], None)
                continue
            found = [d for d in disks if d["identity"] == job["identity"] and d["identifiable"]]
            if (len(found) != 1 or not self.same_disk(job["disk"], found[0]) or
                    (job["status"] == "running" and found[0]["path"] != job["disk"]["path"])):
                self.missing[job["id"]] = self.missing.get(job["id"], 0) + 1
                if self.missing[job["id"]] >= 2:
                    self.cancel(job, "dysk zniknął (lub zmienił nazwę / tożsamość)")
                continue
            self.missing.pop(job["id"], None)
            for part in found[0]["partitions"]:
                if part["path"] == job.get("partition_path"):
                    job["partition_bytes"] = part["size"]

    async def scheduler(self):
        while not self.stopping:
            self.wake.clear()
            async with self.lock:
                count = sum(j["status"] in {"running", "cancelling"} for j in self.jobs.values())
                for job in list(self.jobs.values()):
                    if job["status"] != "queued" or count >= self.cfg.parallel:
                        continue
                    try:
                        try:
                            await self.inventory.refresh()
                        except HTTPException as exc:
                            if exc.status_code == 503:
                                continue
                            raise
                        if not self.inventory.protection_ok:
                            continue
                        # The inventory loop confirms disappearance in two
                        # snapshots; a queued job must wait for that decision.
                        try:
                            disk = self.disk(job["identity"])
                        except HTTPException:
                            continue
                        if not self.same_disk(job["disk"], disk):
                            continue
                        if job["kind"] == "usb":
                            self.validate_usb_disk(disk, job["id"])
                            meta = await asyncio.to_thread(package_metadata, self.cfg.images, job["package"])
                            validate_capacity(meta, disk, job["filesystem"])
                        else:
                            self.validate_disk(disk, job["id"])
                        if job["kind"] == "restore":
                            meta = image_metadata(self.cfg.images, job["image"])
                            if not meta["restorable"] or disk["size"] < meta["required_bytes"]:
                                raise HTTPException(409, "Obraz niekompletny lub cel za mały")
                        job.update(disk=dict(disk), status="running", started=time.time(), stage="start")
                        # Spawn inside the reservation lock. A cancellation cannot miss the process.
                        args = (["clone", disk["path"], job["image"]] if job["kind"] == "clone" else
                                ["restore", str(self.cfg.images / job["image"]), disk["path"]])
                        env = dict(os.environ, BACKUP_DIR=str(self.cfg.images), LOG_FILE="/dev/stderr",
                                   CYC_CONFIG="/dev/null", AUTO_REFRESH_DISKS="true", CYC_SKIP_GLOBAL_REFRESH="true", PYTHONUNBUFFERED="1",
                                   LC_ALL="C", PIGZ="-p " + str(max(1, int(os.getenv("CYC_PIGZ_THREADS", "2")))))
                        executable = [self.cfg.engine, *args]
                        if job["kind"] == "usb":
                            env["LC_ALL"] = "C.UTF-8"
                            # The parent reports one final result, including worker failures.
                            env["SENTRY_DSN"] = ""
                            payload = dict(job=job, images=str(self.cfg.images), data=str(self.cfg.data),
                                           protected_disks=list(self.cfg.protected_disks),
                                           protected_serials=list(self.cfg.protected_serials),
                                           host_mountinfo=str(self.cfg.host_mountinfo))
                            executable = ([self.cfg.usb_engine] if self.cfg.usb_engine else
                                          [sys.executable, "-m", "web.usb"])
                            executable.append(json.dumps(payload))
                        proc = await asyncio.create_subprocess_exec(*executable, env=env,
                                                                   stdout=asyncio.subprocess.PIPE,
                                                                   stderr=asyncio.subprocess.STDOUT,
                                                                   start_new_session=True)
                        self.processes[job["id"]] = proc
                        self.track(self.run(job, proc))
                        count += 1
                    except Exception as exc:
                        job.update(status="error", finished=time.time(), error=str(getattr(exc, "detail", exc)))
                        self.append(job, "[ERROR] " + job["error"])
                        self.reporter.job(job)
                    self.save()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass

    async def run(self, job, proc):
        pending, previous = "", None
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        last_save = time.monotonic()
        try:
            while chunk := await proc.stdout.read(4096):
                pending += decoder.decode(chunk)
                lines = re.split(r"[\r\n]", pending)
                pending = lines.pop()
                for line in lines:
                    line = ANSI.sub("", line).strip()
                    if not line or line == previous:
                        continue  # Engine tee writes both stdout and LOG_FILE=/dev/stderr.
                    previous = line
                    self.append(job, progress(line, job))
                if len(pending) > 16384:
                    self.append(job, ANSI.sub("", pending[:16384]))
                    pending = pending[16384:]
                if time.monotonic() - last_save >= 2:
                    self.save()
                    last_save = time.monotonic()
            pending += decoder.decode(b"", final=True)
            if pending.strip():
                self.append(job, progress(pending.strip(), job))
            code = await proc.wait()
            # The legacy clone function may return 0 after logging partition errors.
            failed = code != 0 or bool(job["errors"]) or bool(job["error"])
            job.update(exit_code=code, status="error" if failed else "success", finished=time.time())
            if failed:
                job["error"] = job["error"] or (job["errors"][-1] if job["errors"] else f"Proces zakończony kodem {code}")
            else:
                job.update(percent=100, stage="zakończono")
                if job["kind"] == "clone":
                    # Clean up a sentinel left by an older GUI before mkdir.
                    (self.cfg.images / f".{job['image']}.cyc-incomplete").unlink(missing_ok=True)
        except Exception as exc:
            self.signal_group(job["id"], signal.SIGKILL)
            await proc.wait()
            job.update(status="error", error=str(exc), finished=time.time(), exit_code=proc.returncode)
            self.append(job, "[ERROR] " + str(exc))
        finally:
            # Kill lingering descendants before releasing the disk reservation.
            self.signal_group(job["id"], signal.SIGKILL)
            if job["kind"] == "usb":
                outcome = job["status"]
                # Keep the shared disk reservation until cleanup has completed.
                job["status"] = "cancelling"
                mountpoint = self.cfg.data / "usb-mounts" / job["id"]
                try:
                    if os.path.ismount(mountpoint):
                        await asyncio.to_thread(command, ["umount", "--", str(mountpoint)], 30)
                    if mountpoint.exists():
                        mountpoint.rmdir()
                    job["status"] = "error" if job["error"] else outcome
                except Exception as exc:
                    job.update(status="error", error="Błąd odmontowania: " + str(exc))
                    self.append(job, "[ERROR] " + job["error"])
            self.processes.pop(job["id"], None)
            self.reporter.job(job)
            self.save()
            self.wake.set()

    async def close(self):
        self.stopping = True
        for job in self.jobs.values():
            if job["status"] in {"queued", "running"}:
                self.cancel(job, "przerwane restartem")
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)


def image_metadata(root, name):
    valid_name(name)
    if name == "usb-paczki":
        raise HTTPException(422, "usb-paczki jest magazynem paczek, nie obrazem dysku")
    path = root / name
    if path.is_symlink() or not path.is_dir() or path.resolve().parent != root.resolve():
        raise HTTPException(404, "Nie znaleziono obrazu")
    values = {}
    with contextlib.suppress(OSError):
        for line in (path / "metadata.txt").read_text()[:65536].splitlines():
            key, sep, value = line.partition("=")
            if sep and key not in values:
                values[key] = value
    def number(key):
        try:
            return max(0, int(values.get(key, "0")))
        except ValueError:
            return 0
    count = number("PARTITION_COUNT")
    required = number("SOURCE_SIZE_BYTES")
    # Mirror validate_backup's on-disk contract without executing a disk tool.
    # Keep recognizing the old GUI sentinel, but only the engine writes new ones.
    version = values.get("BACKUP_FORMAT_VERSION", "")
    boot = values.get("BOOT_MODE", "?")
    complete = bool(0 < count <= 4096 and required and
                    re.fullmatch(r"[1-9][0-9]{0,3}", values.get("PARTITION_COUNT", "")) and
                    values.get("FAILED_PARTITIONS", "") in {"", "0"} and
                    version in {"", "1", "2", "3"} and
                    not (path / "backup.incomplete").exists() and
                    not (root / f".{name}.cyc-incomplete").exists() and
                    (version != "3" or ((path / "backup.complete").is_file() and
                                        values.get("BOOT_MODE") in {"UEFI", "BIOS"})))
    try:
        table = (path / "partition-table.sfdisk").read_text()
        if version != "3":
            boot = "UEFI" if re.search(r"type=\s*(?:c12a7328-f81f-11d2-ba4b-00a0c93ec93b|ef)(?:,|\s|$)", table, re.I) else "BIOS"
        rows = [line for line in table.splitlines() if line.startswith("/dev/")]
        numbers = [re.search(r"(\d+)$", row.split(":", 1)[0].strip())[1] for row in rows]
        complete &= len(numbers) == count
        if "label: dos" in table.splitlines():
            complete &= (path / "mbr-backup.bin").stat().st_size == 446
        seen = set()
        for i in range(1, count + 1) if complete else ():
            image = path / f"partition_{i}.img.gz"
            mapping = Path(str(image) + ".partnum")
            info = path / f"partition_{i}.info"
            legacy = re.match(r"^/dev/[^:]*?([0-9]+):", info.read_text().splitlines()[0]) if info.is_file() and info.stat().st_size else None
            part = mapping.read_text().rstrip("\n") if mapping.is_file() else legacy[1] if legacy else numbers[i - 1]
            complete &= bool(re.fullmatch(r"[1-9][0-9]*", part) and part in numbers and part not in seen)
            seen.add(part)
            sidecar = Path(str(image) + ".type")
            kind = sidecar.read_text().rstrip("\n") if sidecar.is_file() else ""
            if kind == "extended":
                row = rows[numbers.index(part)]
                ptype = re.search(r"\btype=\s*([^,\s]+)", row)
                complete &= bool(ptype and ptype[1].lower() in {"5", "05", "f", "0f", "85", "0x5", "0x05", "0xf", "0x0f", "0x85"})
            elif kind != "swap":
                complete &= kind in {"", "dd", "partclone"} and image.is_file() and image.stat().st_size > 0
    except (OSError, ValueError, TypeError, IndexError):
        complete = False
    return dict(name=name, date=values.get("BACKUP_DATE", ""), os=values.get("OS_TYPE", "?"),
                boot=boot, required_bytes=required, partitions=count,
                restorable=complete)


def list_images(root):
    result = []
    for path in sorted(root.iterdir()):
        if path.name == "usb-paczki":
            continue
        if not path.is_dir() or path.is_symlink() or not NAME.fullmatch(path.name) or ".." in path.name:
            continue
        meta = image_metadata(root, path.name)
        size = 0
        # lstat: no traversal into symlinked directories or files.
        for parent, dirs, files in os.walk(path, followlinks=False):
            for item in files:
                with contextlib.suppress(OSError):
                    size += (Path(parent) / item).lstat().st_blocks * 512
        meta["disk_bytes"] = size
        result.append(meta)
    return result


class Login(BaseModel):
    username: str = Field(max_length=256)
    password: str = Field(max_length=1024)


class Clone(BaseModel):
    disk: str = Field(max_length=512)
    name: str = Field(max_length=96)


class Restore(BaseModel):
    image: str = Field(max_length=96)
    disks: list[str] = Field(min_length=1, max_length=128)
    confirmation: str


class Confirm(BaseModel):
    confirmation: str


class USBPlan(BaseModel):
    package: str | None = Field(default=None, max_length=255)
    filesystem: str = Field(default="fat32", max_length=16)
    disks: list[str] = Field(min_length=1, max_length=128)
    label: str = Field(default="", max_length=256)
    start: int = Field(default=1, ge=0, le=999999999)


class USBPrepare(USBPlan):
    confirmation: str


def station_name():
    return (os.getenv("CYC_STATION") or "").strip() or socket.gethostname()


def require_confirm(body):
    if body.confirmation != "TAK":
        raise HTTPException(422, "Wpisz TAK, aby potwierdzić")


def create_app(cfg=None, inventory=None, reporter=None):
    cfg = cfg or Settings()
    inv = inventory or Inventory(cfg)
    manager = Manager(cfg, inv, reporter)
    attempts = defaultdict(deque)
    secret = cfg.secret.encode()
    image_cache = {"items": [], "error": "", "updated": 0}
    package_cache = {"items": [], "error": ""}

    async def images_loop():
        while True:
            try:
                image_cache.update(items=await asyncio.to_thread(list_images, cfg.images), error="", updated=time.time())
            except Exception as exc:
                image_cache["error"] = "Błąd odczytu obrazów: " + str(exc)
            try:
                package_cache.update(items=await asyncio.to_thread(list_packages, cfg.images), error="")
            except Exception as exc:
                package_cache["error"] = "Błąd odczytu paczek: " + str(getattr(exc, "detail", exc))
            await asyncio.sleep(5)

    @asynccontextmanager
    async def lifespan(app):
        if not cfg.password:
            raise RuntimeError("Brak CYC_PASSWORD. Ustaw hasło w .env; aplikacja odmawia startu.")
        cfg.data.mkdir(parents=True, exist_ok=True)
        (cfg.data / "logs").mkdir(exist_ok=True)
        cfg.images.mkdir(parents=True, exist_ok=True)
        (cfg.images / "usb-paczki").mkdir(exist_ok=True)
        # Exclusive flock also prevents accidental multiple uvicorn workers.
        import fcntl
        lockfile = (cfg.data / "web.lock").open("w")
        try:
            fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
            manager.load()
            with contextlib.suppress(HTTPException):
                await inv.refresh()
            background = [asyncio.create_task(inv.loop(manager)), asyncio.create_task(inv.rescan_loop()),
                          asyncio.create_task(manager.scheduler()), asyncio.create_task(images_loop())]
            if cfg.smart:
                background.append(asyncio.create_task(inv.smart_loop()))
            try:
                yield
            finally:
                manager.stopping = True
                # Wait until any in-flight spawn has registered its process group.
                async with manager.lock:
                    pass
                for task in background:
                    task.cancel()
                await asyncio.gather(*background, return_exceptions=True)
                await manager.close()
                manager.reporter.close()
        finally:
            lockfile.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.manager, app.state.inventory = manager, inv

    def signed(payload):
        return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()

    def session(token):
        try:
            payload, signature = token.rsplit(".", 1)
            if not hmac.compare_digest(signed(payload), signature):
                return False
            data = json.loads(base64.urlsafe_b64decode(payload))
            return data["exp"] > time.time() and data["user"] == cfg.user
        except (ValueError, KeyError, TypeError):
            return False

    @app.middleware("http")
    async def auth(request, call_next):
        if request.client:
            manager.reporter.bind_client_ip(request.client.host)
        if request.url.path.startswith("/api/"):
            local_busy = (request.method == "GET" and request.url.path == "/api/busy" and
                          request.client is not None and request.client.host in {"127.0.0.1", "::1"})
            if request.url.path != "/api/login" and not local_busy and not session(request.cookies.get("cyc_session", "")):
                return JSONResponse({"detail": "Zaloguj się"}, 401)
            if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("X-CYC-Request") != "1":
                return JSONResponse({"detail": "Brak nagłówka ochrony CSRF"}, 403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.post("/api/login")
    async def login(body: Login, request: Request):
        ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        # Bound storage; client IP comes from the socket, never X-Forwarded-For.
        for key in list(attempts):
            while attempts[key] and now - attempts[key][0] >= 60:
                attempts[key].popleft()
            if not attempts[key]:
                del attempts[key]
        if len(attempts[ip]) >= 5 or len(attempts) > 10000:
            raise HTTPException(429, "Za dużo prób. Odczekaj minutę.")
        attempts[ip].append(now)
        good_user = hmac.compare_digest(hashlib.sha256(body.username.encode()).digest(), hashlib.sha256(cfg.user.encode()).digest())
        good_password = hmac.compare_digest(hashlib.sha256(body.password.encode()).digest(), hashlib.sha256(cfg.password.encode()).digest())
        if not (good_user & good_password):
            raise HTTPException(401, "Nieprawidłowy login lub hasło")
        payload = base64.urlsafe_b64encode(json.dumps({"user": cfg.user, "exp": time.time() + 43200, "nonce": secrets.token_hex(16)}).encode()).decode()
        response = JSONResponse({"ok": True})
        response.set_cookie("cyc_session", payload + "." + signed(payload), max_age=43200, httponly=True,
                            samesite="strict", secure=cfg.secure_cookie)
        return response

    @app.post("/api/logout")
    async def logout():
        response = JSONResponse({"ok": True})
        response.delete_cookie("cyc_session", httponly=True, samesite="strict", secure=cfg.secure_cookie)
        return response

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/busy")
    async def busy():
        active = sum(job["status"] in ACTIVE for job in manager.jobs.values())
        return {"busy": bool(active), "active": active}

    @app.get("/api/state")
    async def state():
        disks = []
        usb_disks = []
        busy = manager.busy()
        for disk in inv.disks:
            item = dict(disk)
            reason = ("SYSTEMOWY" if disk["protected"] else "ZAMONTOWANY" if disk["mounted"] else
                      "ZAJĘTY" if disk["identity"] in busy else "Brak jednoznacznego SERIAL/WWN" if not disk["identifiable"] else
                      "Ochrona systemu nieustalona" if not inv.protection_ok else "")
            item.update(selectable=not bool(reason), blocked_reason=reason)
            disks.append(item)
            if is_usb(disk) and not disk["protected"]:
                usb = dict(disk)
                try:
                    manager.validate_usb_disk(disk)
                    usb.update(selectable=bool(disk["identifiable"]), blocked_reason="" if disk["identifiable"] else "Brak jednoznacznego SERIAL/WWN")
                except HTTPException as exc:
                    usb.update(selectable=False, blocked_reason=str(exc.detail))
                usb_disks.append(usb)
        ordered = sorted(manager.jobs.values(), key=lambda j: j["created"], reverse=True)
        jobs = [j for j in ordered if j["status"] in ACTIVE] + [j for j in ordered if j["status"] not in ACTIVE][:50]
        return dict(disks=disks, usb_disks=usb_disks, packages=package_cache["items"], packages_error=package_cache["error"],
                    jobs=jobs, images=image_cache["items"], inventory_error=inv.error,
                    images_error=image_cache["error"], inventory_updated=inv.last_refresh,
                    max_parallel=cfg.parallel, hostname=station_name(), now=time.time())

    @app.post("/api/clone", status_code=201)
    async def clone(body: Clone):
        return await manager.submit("clone", body.name, [body.disk])

    @app.post("/api/restore", status_code=201)
    async def restore(body: Restore):
        require_confirm(body)
        return await manager.submit("restore", body.image, body.disks)

    @app.get("/api/usb/packages")
    async def usb_packages():
        return await asyncio.to_thread(list_packages, cfg.images)

    @app.post("/api/usb/preview")
    async def usb_preview(body: USBPlan):
        return await manager.usb_plan(body)

    @app.post("/api/usb/prepare", status_code=201)
    async def usb_prepare(body: USBPrepare):
        require_confirm(body)
        return await manager.usb_plan(body, reserve=True)

    def get_job(job_id):
        if job_id not in manager.jobs:
            raise HTTPException(404, "Nie znaleziono zadania")
        return manager.jobs[job_id]

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel(job_id: str, body: Confirm):
        require_confirm(body)
        async with manager.lock:
            manager.cancel(get_job(job_id))
        return {"ok": True}

    @app.get("/api/jobs/{job_id}/log")
    async def log(job_id: str):
        job = get_job(job_id)
        return FileResponse(manager.log_path(job), media_type="text/plain; charset=utf-8", filename=job_id + ".log")

    @app.post("/api/disks/rescan")
    async def rescan_disks():
        # Ręczne odświeżenie: skan magistral SCSI/SATA + udev, potem świeży odczyt lsblk.
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            await asyncio.to_thread(inv.rescan)
        await inv.refresh()
        return {"ok": True, "disks": len(inv.disks)}

    @app.post("/api/jobs/clear")
    async def clear():
        async with manager.lock:
            for job_id, job in list(manager.jobs.items()):
                if job["status"] not in ACTIVE:
                    manager.log_path(job).unlink(missing_ok=True)
                    del manager.jobs[job_id]
            manager.save()
        return {"ok": True}

    @app.delete("/api/images/{name}")
    async def delete_image(name: str, body: Confirm):
        require_confirm(body)
        async with manager.lock:
            image_metadata(cfg.images, name)
            if manager.image_busy(name):
                raise HTTPException(409, "Obraz używany przez zadanie")
            await asyncio.to_thread(shutil.rmtree, cfg.images / name)
            (cfg.images / f".{name}.cyc-incomplete").unlink(missing_ok=True)
            image_cache["items"] = [i for i in image_cache["items"] if i["name"] != name]
        return {"ok": True}

    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    async def index():
        return FileResponse(static / "index.html")

    return app


app = create_app()
