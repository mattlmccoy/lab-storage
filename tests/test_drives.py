import json
from pathlib import Path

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


def test_fs_type_of_uses_the_longest_mount_prefix():
    parts = _mac_parts()
    assert dr.fs_type_of("/Volumes/FLIR SSD/HEATR-data/outputs_eqs", parts=parts) == "exfat"
    assert dr.fs_type_of("/Users/mattmccoy/lab-storage", parts=parts) == "apfs"
    assert dr.fs_type_of("/Volumes/FLIR SSDX/x", parts=parts) == "apfs"   # prefix must end at a separator


def test_windows_rule_ported_not_captured(monkeypatch):
    """Shape-only: ported from FLIR/Vention, NOT verified on a real Windows machine."""
    monkeypatch.setenv("SystemDrive", "C:")
    e = dr.Partition("E:\\", "E:\\", "exFAT", "rw,fixed")
    c = dr.Partition("C:\\", "C:\\", "NTFS", "rw,fixed")
    cd = dr.Partition("D:\\", "D:\\", "", "cdrom")
    assert dr.is_external(e, "win32") and not dr.is_external(c, "win32")
    assert not dr.is_external(cd, "win32")
