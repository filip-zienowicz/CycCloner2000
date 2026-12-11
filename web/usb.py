"""USB packages, validation and the isolated preparation worker.

Importing this module never accesses block devices. Only main() starts the worker.
"""
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys

from fastapi import HTTPException

MIB = 1024 ** 2
FILESYSTEMS = {"fat32", "ntfs", "exfat"}


def is_usb(disk):
    # A removable/hotplug SATA or NVMe drive is still never a USB target.
    tran = str(disk.get("tran") or "").lower()
    flag = lambda v: v is True or v == 1 or v == "1"
    return tran == "usb" or (not tran and not disk["name"].startswith("nvme") and
                             (flag(disk.get("rm")) or flag(disk.get("hotplug"))))


def package_path(images, name):
    root = images / "usb-paczki"
    if (not name or name in {".", ".."} or "/" in name or "\\" in name or
            "\0" in name or len(name) > 255 or root.is_symlink()):
        raise HTTPException(422, "Nieprawidłowa nazwa paczki")
    path = root / name
    if path.is_symlink() or not path.is_dir() or path.resolve().parent != root.resolve():
        raise HTTPException(404, "Nie znaleziono paczki")
    return path


def contents(path, hashes=False):
    """Reject links/special files instead of silently omitting package contents."""
    files, dirs = {}, []
    def scan(parent):
        with os.scandir(parent) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                item = Path(entry.path)
                relative = item.relative_to(path).as_posix()
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    dirs.append(relative)
                    scan(item)
                elif stat.S_ISREG(mode):
                    if hashes:
                        with item.open("rb") as stream:
                            files[relative] = hashlib.file_digest(stream, "sha256").hexdigest()
                    else:
                        files[relative] = entry.stat(follow_symlinks=False).st_size
                else:
                    raise HTTPException(422, f"Paczka zawiera dowiązanie lub plik specjalny: {relative}")
    scan(path)
    return dict(files=files, directories=sorted(dirs))


def package_metadata(images, name):
    if name is None:
        return dict(name=None, size=0, files=0, largest_file=0)
    data = contents(package_path(images, name))
    return dict(name=name, size=sum(data["files"].values()), files=len(data["files"]),
                largest_file=max(data["files"].values(), default=0))


def package_defaults(root, name):
    """Optional sidecar <paczka>.json next to the package dir: {"label": ..., "filesystem": ...}."""
    path = root / (name + ".json")
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() and not path.is_symlink() else {}
    except (OSError, ValueError):
        return {}
    out = {}
    if isinstance(data.get("label"), str) and len(data["label"]) <= 64:
        out["label"] = data["label"]
    if data.get("filesystem") in FILESYSTEMS:
        out["filesystem"] = data["filesystem"]
    return out


def list_packages(images):
    root = images / "usb-paczki"
    if not root.exists():
        return []
    if root.is_symlink():
        raise HTTPException(422, "Katalog usb-paczki nie może być dowiązaniem")
    result = []
    for path in sorted(root.iterdir()):
        if path.is_dir() and not path.is_symlink():
            try:
                result.append(dict(package_metadata(images, path.name), error="",
                                   defaults=package_defaults(root, path.name)))
            except (HTTPException, OSError) as exc:
                result.append(dict(name=path.name, size=0, files=0, largest_file=0,
                                   error=str(getattr(exc, "detail", exc))))
    return result


def volume_label(template, number, filesystem):
    if filesystem not in FILESYSTEMS:
        raise HTTPException(422, "Wybierz FAT32, NTFS lub exFAT")
    label = template.replace("{n}", str(number)).strip()
    if "{" in label or "}" in label:
        raise HTTPException(422, "Etykieta obsługuje tylko szablon {n}")
    if filesystem == "fat32":
        label = label.upper()
        invalid = any(ord(c) < 32 or ord(c) > 126 or c in '"*+,./:;<=>?[\\]|' for c in label)
        limit = 11
    else:
        invalid = any(ord(c) < 32 or c in '"*/:<>?\\|' for c in label)
        limit = 32 if filesystem == "ntfs" else 15
    try:
        length = len(label.encode("utf-16-le")) // 2
    except UnicodeError:
        invalid, length = True, 0
    if invalid or length > limit:
        raise HTTPException(422, f"Nieprawidłowa etykieta {label!r}: {filesystem}, maks. {limit} znaków; FAT32: ASCII wielkimi literami, bez znaków niedozwolonych")
    return label


def validate_capacity(meta, disk, filesystem):
    if filesystem not in FILESYSTEMS:
        raise HTTPException(422, "Wybierz FAT32, NTFS lub exFAT")
    if filesystem == "fat32" and meta["largest_file"] >= 2 ** 32:
        raise HTTPException(422, "FAT32: pojedynczy plik musi być mniejszy niż 4 GiB")
    size = disk["size"]
    if size < 64 * MIB or size > (2 ** 32 - 1) * disk.get("sector_size", 512):
        raise HTTPException(422, f"{disk['name']}: rozmiar poza zakresem MBR / formatowania (min. 64 MiB)")
    # Reserve partition alignment, filesystem metadata and some cluster slack.
    if meta["size"] + max(32 * MIB, size // 50) > size:
        raise HTTPException(422, f"{disk['name']}: paczka za duża (potrzebny zapas na system plików)")


def partitions_of(table):
    """lsblk -J returns a tree on the host but may return a flat list in a container."""
    found = []
    def walk(nodes):
        for node in nodes or []:
            if node.get("type") == "part":
                found.append(node)
            walk(node.get("children"))
    walk(table.get("blockdevices"))
    return found


def run_command(args, input=None):
    print("[INFO] " + " ".join(args), flush=True)
    subprocess.run(args, input=input, text=True, check=True)


def stage(name, percent):
    print(f"[USB] {percent} {name}", flush=True)


def prepare(job, images, mountpoint, run=run_command, refresh_disk=None):
    """Called only after a fresh worker-side identity/protection check."""
    disk, filesystem, label = job["disk"], job["filesystem"], job["label"]
    source = package_path(images, job["package"]) if job["package"] is not None else None
    validate_capacity(package_metadata(images, job["package"]), disk, filesystem)
    stage("manifest SHA-256 paczki", 1)
    expected = contents(source, hashes=True) if source else dict(files={}, directories=[])
    if refresh_disk:
        # Hashing a large package can take minutes. Recheck directly before I/O.
        disk = refresh_disk()
        validate_capacity(package_metadata(images, job["package"]), disk, filesystem)
    device = disk["path"]
    stage("odmontowanie", 2)
    # Unmount deepest mounts first; no lazy/forced unmount before destructive I/O.
    for target in sorted(disk["mountpoints"], key=len, reverse=True):
        run(["umount", "--", target])
    # Mounted LVM/MD or host-only mounts are not eligible in the parent/worker.
    stage("czyszczenie sygnatur", 5)
    run(["wipefs", "-a", device])
    stage("zerowanie początku i końca", 8)
    # Byte offsets work for both 512-byte and 4K logical sectors.
    for offset in (0, disk["size"] - 16 * MIB):
        run(["dd", "if=/dev/zero", "of=" + device, "bs=1M", "count=16",
             "oflag=seek_bytes", "seek=" + str(offset), "conv=notrunc,fsync", "status=none"])
    stage("tablica MBR", 12)
    ptype = "0c" if filesystem == "fat32" else "07"
    run(["sfdisk", "--lock=yes", "--wipe=always", "--wipe-partitions=always", device],
        input=f"label: dos\n\nstart=1MiB, type={ptype}\n")
    run(["partprobe", device])
    run(["udevadm", "settle", "--timeout=10"])
    # Check topology rather than guessing sdb1 vs mmcblk0p1.
    table = json.loads(subprocess.check_output(["lsblk", "-J", "-b", "-o", "PATH,TYPE,SIZE", device], text=True))
    parts = partitions_of(table)
    if len(parts) != 1 or parts[0]["type"] != "part":
        raise RuntimeError("Nie wykryto dokładnie jednej nowej partycji")
    partition = parts[0]["path"]
    stage("formatowanie " + filesystem, 18)
    if filesystem == "fat32":
        run(["mkfs.fat", "-F", "32", *(["-n", label] if label else []), partition])
    elif filesystem == "ntfs":
        run(["mkfs.ntfs", "-Q", *(["-L", label] if label else []), partition])
    else:
        run(["mkfs.exfat", *(["-L", label] if label else []), partition])
    mountpoint.mkdir(parents=True, exist_ok=False)
    mount_type = {"fat32": "vfat", "ntfs": "ntfs-3g", "exfat": "exfat"}[filesystem]
    mount_options = "nodev,nosuid,noexec" + (",utf8=1" if filesystem == "fat32" else "")
    try:
        run(["mount", "-t", mount_type, "-o", mount_options, partition, str(mountpoint)])
        stage("kopiowanie paczki", 25)
        if source:
            run(["rsync", "-r", "--info=progress2", "--", str(source) + "/", str(mountpoint) + "/"])
        stage("sync i ponowne montowanie do odczytu", 70)
        run(["sync", "-f", str(mountpoint)])
        run(["umount", "--", str(mountpoint)])
        run(["mount", "-t", mount_type, "-o", "ro," + mount_options, partition, str(mountpoint)])
        stage("weryfikacja listy plików i SHA-256", 80)
        actual = contents(mountpoint, hashes=True)
        if actual != expected:
            raise RuntimeError("Weryfikacja plików/katalogów i SHA-256 nie powiodła się")
        if source and contents(source, hashes=True) != expected:
            raise RuntimeError("Paczka zmieniła się podczas przygotowania")
        stage("odmontowanie", 98)
    finally:
        if os.path.ismount(mountpoint):
            run(["umount", "--", str(mountpoint)])
        mountpoint.rmdir()
    stage("zakończono", 100)
    print(f"[SUCCESS] SERIAL={disk['serial']} etykieta={label}", flush=True)


def main():
    # A separate process shares cancellation, process groups and logs with restore.
    from web.app import Inventory, Manager, Settings
    payload = json.loads(sys.argv[1])
    job = payload["job"]
    cfg = Settings(images=Path(payload["images"]), data=Path(payload["data"]),
                   protected_disks=set(payload["protected_disks"]),
                   protected_serials=set(payload["protected_serials"]),
                   host_mountinfo=Path(payload["host_mountinfo"]))
    def interrupted(*_):
        raise InterruptedError("Przerwano przygotowanie pendrive'a")
    signal.signal(signal.SIGTERM, interrupted)
    try:
        inv = Inventory(cfg)
        manager = Manager(cfg, inv)
        def checked_disk():
            inv.disks, inv.protection_ok = inv.snapshot()
            disk = manager.disk(job["identity"])
            manager.validate_usb_disk(disk)
            if disk["path"] != job["disk"]["path"] or not manager.same_disk(disk, job["disk"]):
                raise RuntimeError("Zmieniła się tożsamość dysku")
            return disk
        job["disk"] = checked_disk()
        prepare(job, cfg.images, cfg.data / "usb-mounts" / job["id"], refresh_disk=checked_disk)
    except Exception as exc:
        print("[ERROR] " + str(getattr(exc, "detail", exc)), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
