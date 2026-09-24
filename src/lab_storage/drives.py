"""Find external drives a tool may offload to.

macOS rule (captured 2026-09-23): a mount under /Volumes/ that is not read-only and not
flagged `dontbrowse` (Finder-hidden system volumes such as /Volumes/Recovery, which IS
read-write). FLIR and Vention's older rule (/Volumes/* minus "Macintosh HD") would list
Recovery. Linux and Windows rules are ported from FLIR/Vention and are not yet verified.
"""
from __future__ import annotations

import logging
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Callable, Iterable

logger = logging.getLogger(__name__)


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
        name = Path(p.mountpoint).name
        return (p.mountpoint.startswith("/Volumes/") and "dontbrowse" not in opts
                and "local" in opts                      # network shares lack "local"
                and not name.startswith(".")             # hidden (e.g. Time Machine)
                and "/." not in p.mountpoint[len("/Volumes"):]
                and name != "Macintosh HD")
    if platform.startswith("linux"):
        return p.mountpoint.startswith(("/media/", "/run/media/", "/mnt/"))
    if platform in ("win32", "cygwin"):
        if "cdrom" in opts or "remote" in opts or not p.fstype:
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


def _windows_cluster_bytes(mount: str) -> int:
    import ctypes
    spc, bps, free_c, total_c = (ctypes.c_ulong() for _ in range(4))
    ok = ctypes.windll.kernel32.GetDiskFreeSpaceW(
        ctypes.c_wchar_p(mount), ctypes.byref(spc), ctypes.byref(bps),
        ctypes.byref(free_c), ctypes.byref(total_c))
    if not ok:
        raise ctypes.WinError()
    return int(spc.value * bps.value)


def alloc_unit(mount: str) -> int:
    """Allocation unit in bytes (exFAT SSD: 1 MiB, from statvfs f_frsize; Windows: cluster size
    from GetDiskFreeSpaceW). Raises OSError when it cannot be read -- never guesses, because a
    guessed 4 KiB on a 1 MiB-cluster drive under-counts the space a move needs by up to 256x."""
    if sys.platform == "win32":
        return _windows_cluster_bytes(mount)
    st = os.statvfs(mount)
    unit = int(st.f_frsize or st.f_bsize)
    if unit <= 0:
        raise OSError(f"{mount}: statvfs reported allocation unit {unit}")
    return unit


def fs_type_of(path: str, *, parts: Iterable[Partition] | None = None,
               platform: str | None = None) -> str:
    """Filesystem type of the volume holding `path`, lower-cased; "" if unknown.
    Symlinks are resolved first (a link into the SSD reports the SSD's type), then the longest
    mount point that prefixes the path wins, ending at a separator; matching ignores case on
    macOS and Windows. Used to decide whether macOS will add ._ sidecars (exFAT/FAT)."""
    platform = platform or sys.platform
    parts = _live_parts() if parts is None else list(parts)
    fold = platform in ("darwin", "win32", "cygwin")
    norm = (lambda s: s.casefold()) if fold else (lambda s: s)
    p = norm(os.path.realpath(str(path)))
    best, fs = -1, ""
    for part in parts:
        m = norm(part.mountpoint.rstrip("/\\") or part.mountpoint)
        if m in ("/",) or p == m or p.startswith(m.rstrip("/\\") + os.sep):
            if len(m) > best:
                best, fs = len(m), part.fstype.lower()
    return fs


def _windows_volume_label(mount: str) -> str:
    """Volume label via GetVolumeInformationW; "" if unavailable."""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(261)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(mount), buf, len(buf), None, None, None, None, 0)
        return buf.value if ok else ""
    except (AttributeError, OSError):
        return ""


def _label(mount: str, platform: str) -> str:
    if platform == "win32":
        label = _windows_volume_label(mount)
        # PureWindowsPath, not Path: mount is a Windows-style string even when this process
        # itself runs on macOS/Linux (the "shape-only" Windows tests), so the host's native
        # pathlib must not be used to parse it.
        return label or PureWindowsPath(mount).drive or mount
    name = Path(mount).name
    if name:
        return name
    return PureWindowsPath(mount).drive or mount


def list_external_drives(platform: str | None = None, *,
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
        try:
            total, _used, free = usage(p.mountpoint)
            unit = int(alloc(p.mountpoint))
        except OSError as e:                       # ejected mid-listing, or unreadable
            logger.warning("skipping drive %s: %s", p.mountpoint, e)
            continue
        out.append(Drive(label=_label(p.mountpoint, platform), mount=p.mountpoint,
                         fs_type=p.fstype, total_bytes=int(total), free_bytes=int(free),
                         alloc_unit_bytes=unit))
    return out
