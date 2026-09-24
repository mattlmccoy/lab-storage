"""Find external drives a tool may offload to.

macOS rule (captured 2026-09-23): a mount under /Volumes/ that is not read-only and not
flagged `dontbrowse` (Finder-hidden system volumes such as /Volumes/Recovery, which IS
read-write). FLIR and Vention's older rule (/Volumes/* minus "Macintosh HD") would list
Recovery. Linux and Windows rules are ported from FLIR/Vention and are not yet verified.
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Callable, Iterable


@dataclass(frozen=True)
class Partition:
    device: str
    mountpoint: str
    fstype: str
    opts: str


@dataclass(frozen=True)
class Drive:
    label: str
    mount: str
    fs_type: str
    total_bytes: int
    free_bytes: int
    alloc_unit_bytes: int


def is_external(p: Partition, platform: str) -> bool:
    opts = set(filter(None, p.opts.split(",")))
    if "ro" in opts:
        return False
    if platform == "darwin":
        return (p.mountpoint.startswith("/Volumes/") and "dontbrowse" not in opts
                and Path(p.mountpoint).name != "Macintosh HD")
    if platform.startswith("linux"):
        return p.mountpoint.startswith(("/media/", "/run/media/", "/mnt/"))
    if platform in ("win32", "cygwin"):
        if "cdrom" in opts or not p.fstype:
            return False
        if "removable" in opts:
            return True
        letter = p.mountpoint.rstrip("\\/").upper()
        system = os.environ.get("SystemDrive", "C:").upper()
        return len(letter) == 2 and letter[1] == ":" and letter != system
    return False


def _live_parts() -> list[Partition]:
    import psutil
    return [Partition(p.device, p.mountpoint, p.fstype, p.opts)
            for p in psutil.disk_partitions(all=False)]


def _usage(mount: str) -> tuple[int, int, int]:
    u = shutil.disk_usage(mount)
    return u.total, u.used, u.free


def alloc_unit(mount: str) -> int:
    """Allocation unit in bytes (exFAT SSD: 1 MiB, from statvfs f_frsize). 4096 if unknown."""
    try:
        st = os.statvfs(mount)
        return int(st.f_frsize or st.f_bsize)
    except (AttributeError, OSError):          # Windows: no statvfs
        return 4096


def fs_type_of(path: str, parts: Iterable[Partition] | None = None) -> str:
    """Filesystem type of the volume holding `path` (longest mount-point prefix match),
    lower-cased; "" if unknown. Used to decide whether macOS will add ._ sidecars (exFAT/FAT)."""
    parts = _live_parts() if parts is None else list(parts)
    p = os.path.abspath(str(path))
    best, fs = -1, ""
    for part in parts:
        m = part.mountpoint.rstrip("/\\") or part.mountpoint
        if p == m or p.startswith(m.rstrip("/\\") + os.sep) or m in ("/",):
            if len(m) > best:
                best, fs = len(m), part.fstype.lower()
    return fs


def _label(mount: str) -> str:
    name = Path(mount).name
    if name:
        return name
    return PureWindowsPath(mount).drive or mount


def list_external_drives(platform: str | None = None,
                         parts: Iterable[Partition] | None = None,
                         usage: Callable[[str], tuple[int, int, int]] | None = None,
                         alloc: Callable[[str], int] | None = None) -> list[Drive]:
    platform = platform or sys.platform
    parts = _live_parts() if parts is None else list(parts)
    usage = usage or _usage
    alloc = alloc or alloc_unit
    out = []
    for p in parts:
        if not is_external(p, platform):
            continue
        total, _used, free = usage(p.mountpoint)
        out.append(Drive(label=_label(p.mountpoint), mount=p.mountpoint, fs_type=p.fstype,
                         total_bytes=int(total), free_bytes=int(free),
                         alloc_unit_bytes=int(alloc(p.mountpoint))))
    return out
