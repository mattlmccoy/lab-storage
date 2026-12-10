"""Every byte survives a copy and hashes the same on every OS. On Windows os.open() is text mode
unless O_BINARY is set: LF became CRLF on write and a read stopped at 0x1A, so every copied zarr chunk
and PNG failed its hash check (FLIR offload, 2026-12-10)."""
import hashlib
from pathlib import Path

from lab_storage import hashing, transfer

AWKWARD = bytes(range(256)) * 64 + b"\n\r\n\x1a\x1a\nend"


def test_a_copy_keeps_every_byte_and_its_hash(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "z").mkdir(parents=True)
    (src / "z" / "0.0.0").write_bytes(AWKWARD)
    (src / "preview.png").write_bytes(b"\x89PNG\r\n\x1a\n" + AWKWARD)
    res = transfer.copy_tree(src, dst)
    assert not res.errors, res.errors
    for rel in ("z/0.0.0", "preview.png"):
        assert (dst / rel).read_bytes() == (src / rel).read_bytes()


def test_hash_file_reads_past_a_ctrl_z(tmp_path: Path) -> None:
    p = tmp_path / "f"
    p.write_bytes(AWKWARD)
    assert hashing.hash_file(p, nocache=True)[0] == hashlib.sha256(AWKWARD).hexdigest()
