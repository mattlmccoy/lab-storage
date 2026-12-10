import sys
import json
import logging
import os
from pathlib import Path

import pytest

from lab_storage import drives as dr

SAMPLE = Path(__file__).parent / "samples" / "mac_partitions_2026-09-23.json"


def _mac_parts():
    return [dr.Partition(**p) for p in json.loads(SAMPLE.read_text())]


def _usage(mount):
    return (2_000_354_803_712, 62_884_151_296, 1_937_470_652_416)


def test_captured_mac_sample_yields_only_the_flir_ssd():
    """Captured 2026-09-23: /Volumes/Recovery is rw but dontbrowse; the Kiro CLI DMG is ro;
    system volumes are dontbrowse or outside /Volumes. Only the SSD is a real external drive."""
    found = dr.list_external_drives("darwin", parts=_mac_parts(), usage=_usage,
                                    alloc=lambda m: 1_048_576)
    assert [d.mount for d in found] == ["/Volumes/FLIR SSD"]
    d = found[0]
    assert (d.label, d.fs_type, d.alloc_unit_bytes) == ("FLIR SSD", "exfat", 1_048_576)
    assert d.free_bytes == 1_937_470_652_416


def test_recovery_volume_is_excluded_even_though_it_is_rw():
    rec = [p for p in _mac_parts() if p.mountpoint == "/Volumes/Recovery"][0]
    assert "ro" not in rec.opts.split(",")
    assert not dr.is_external(rec, "darwin")


def test_linux_rule_ported_not_captured():
    """Shape-only: ported from FLIR/Vention, no captured Linux sample exists yet."""
    ok = dr.Partition("/dev/sdb1", "/media/matt/SSD", "exfat", "rw,nosuid")
    ro = dr.Partition("/dev/sdb2", "/media/matt/CD", "iso9660", "ro")
    root = dr.Partition("/dev/sda1", "/", "ext4", "rw")
    assert dr.is_external(ok, "linux") and not dr.is_external(ro, "linux")
    assert not dr.is_external(root, "linux")


@pytest.mark.skipif(sys.platform == "win32", reason="Mac mount paths; realpath rewrites them to a drive letter on Windows")
def test_fs_type_of_uses_the_longest_mount_prefix():
    parts = _mac_parts()
    assert dr.fs_type_of("/Volumes/FLIR SSD/HEATR-data/outputs_eqs", parts=parts) == "exfat"
    assert dr.fs_type_of("/Users/someone/lab-storage", parts=parts) == "apfs"
    assert dr.fs_type_of("/Volumes/FLIR SSDX/x", parts=parts) == "apfs"   # prefix must end at a separator


def test_windows_rule_ported_not_captured(monkeypatch):
    """Shape-only: ported from FLIR/Vention, NOT verified on a real Windows machine."""
    monkeypatch.setenv("SystemDrive", "C:")
    e = dr.Partition("E:\\", "E:\\", "exFAT", "rw,fixed")
    c = dr.Partition("C:\\", "C:\\", "NTFS", "rw,fixed")
    cd = dr.Partition("D:\\", "D:\\", "", "cdrom")
    assert dr.is_external(e, "win32") and not dr.is_external(c, "win32")
    assert not dr.is_external(cd, "win32")


def test_a_drive_ejected_mid_listing_is_skipped_not_fatal(caplog):
    parts = [dr.Partition("/dev/disk4s1", "/Volumes/FLIR SSD", "exfat", "rw,local"),
             dr.Partition("/dev/disk5s1", "/Volumes/Gone", "exfat", "rw,local")]

    def usage(mount):
        if mount == "/Volumes/Gone":
            raise FileNotFoundError(2, "No such file or directory", mount)
        return _usage(mount)

    with caplog.at_level(logging.WARNING, logger="lab_storage.drives"):
        found = dr.list_external_drives("darwin", parts=parts, usage=usage,
                                        alloc=lambda m: 1_048_576)
    assert [d.mount for d in found] == ["/Volumes/FLIR SSD"]
    assert "/Volumes/Gone" in caplog.text


def test_a_drive_whose_allocation_unit_is_unreadable_is_skipped():
    parts = [dr.Partition("/dev/disk4s1", "/Volumes/FLIR SSD", "exfat", "rw,local")]

    def alloc(mount):
        raise OSError("statvfs failed")

    assert dr.list_external_drives("darwin", parts=parts, usage=_usage, alloc=alloc) == []


def test_alloc_unit_raises_instead_of_guessing(monkeypatch):
    def boom(path):
        raise OSError(2, "gone", path)

    monkeypatch.setattr(dr.os, "statvfs", boom, raising=False)
    monkeypatch.setattr(dr.sys, "platform", "darwin")
    with pytest.raises(OSError):
        dr.alloc_unit("/Volumes/Gone")


def test_fs_type_of_follows_symlinks(tmp_path):
    vol = tmp_path / "vol"
    vol.mkdir()
    link = tmp_path / "link"
    link.symlink_to(vol)
    parts = [dr.Partition("d0", "/", "apfs", "rw"),
             dr.Partition("d1", os.path.realpath(vol), "exfat", "rw")]
    assert dr.fs_type_of(str(link / "HEATR-data" / "run1"), parts=parts) == "exfat"


@pytest.mark.skipif(sys.platform == "win32", reason="Mac mount paths; realpath rewrites them to a drive letter on Windows")
def test_fs_type_of_ignores_case_on_macos_and_windows():
    parts = _mac_parts()
    assert dr.fs_type_of("/volumes/flir ssd/x", parts=parts, platform="darwin") == "exfat"
    assert dr.fs_type_of("/volumes/flir ssd/x", parts=parts, platform="linux") == "apfs"


def test_macos_network_and_hidden_mounts_are_not_drives():
    smb = dr.Partition("//matt@nas/share", "/Volumes/share", "smbfs", "rw,nodev,nosuid")
    tm = dr.Partition("/dev/disk6s2", "/Volumes/.timemachine/abc", "apfs", "rw,local")
    assert not dr.is_external(smb, "darwin")
    assert not dr.is_external(tm, "darwin")


def test_windows_remote_letter_is_not_a_drive(monkeypatch):
    """Shape-only: not verified on a real Windows machine."""
    monkeypatch.setenv("SystemDrive", "C:")
    z = dr.Partition("Z:\\", "Z:\\", "NTFS", "rw,remote")
    assert not dr.is_external(z, "win32")


def test_cygwin_reads_the_allocation_unit_from_statvfs(monkeypatch):
    class St:
        f_frsize, f_bsize = 131072, 131072

    monkeypatch.setattr(dr.sys, "platform", "cygwin")
    monkeypatch.setattr(dr.os, "statvfs", lambda path: St(), raising=False)
    assert dr.alloc_unit("/cygdrive/e") == 131072


def test_injection_parameters_are_keyword_only():
    import inspect
    for fn, names in ((dr.list_external_drives, ("parts", "usage", "alloc")),
                      (dr.fs_type_of, ("parts", "platform"))):
        params = inspect.signature(fn).parameters
        for n in names:
            assert params[n].kind is inspect.Parameter.KEYWORD_ONLY, (fn.__name__, n)


def test_windows_drive_label_comes_from_the_volume_not_the_letter(monkeypatch):
    """Shape-only: GetVolumeInformationW is not exercised on this machine."""
    monkeypatch.setenv("SystemDrive", "C:")
    monkeypatch.setattr(dr, "_windows_volume_label", lambda mount: "FLIR SSD")
    e = dr.Partition("E:\\", "E:\\", "exFAT", "rw,fixed")
    found = dr.list_external_drives("win32", parts=[e], usage=_usage, alloc=lambda m: 1_048_576)
    assert [d.label for d in found] == ["FLIR SSD"]
    monkeypatch.setattr(dr, "_windows_volume_label", lambda mount: "")
    found = dr.list_external_drives("win32", parts=[e], usage=_usage, alloc=lambda m: 1_048_576)
    assert [d.label for d in found] == ["E:"]
