"""The block manifest behind /blocks/check and /files/manifest.

Two bugs made delta uploads re-send whole files:

* get_file_metadata's cache holds metadata without `blocks`, and both
  endpoints read through it, so a file read in the last five minutes (its own
  upload reads it) reported every block as missing.
* finalize hashed the blocks before truncating a file that shrank, and sized
  them from the encrypted on-disk size instead of the plaintext size.
"""
import hashlib
import os
from contextlib import contextmanager
from unittest.mock import MagicMock

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app import database as _db  # noqa: E402
_db.get_pool = lambda: MagicMock()
_db.init_db = lambda: None

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import config, crud
from app import utils as utils_module
from app.dependencies import get_current_user
from app.main import app
from app.routers import files as files_router
from app.services.version_manager import version_manager

app.dependency_overrides[get_current_user] = lambda: {"id": 1, "email": "t@x"}
client = TestClient(app)

KEY = b"k" * 32


def encrypt_like_client(plain: bytes) -> bytes:
    """NEOSYNC layout the clients write: per block, magic + IV + AES-CBC/PKCS7."""
    bs = config.get_block_size(len(plain))
    out = b""
    for i in range(0, len(plain), bs):
        chunk = plain[i:i + bs]
        iv = os.urandom(16)
        padder = padding.PKCS7(128).padder()
        padded = padder.update(chunk) + padder.finalize()
        enc = Cipher(algorithms.AES(KEY), modes.CBC(iv)).encryptor()
        out += b"NEOSYNC" + iv + enc.update(padded) + enc.finalize()
    return out


def client_block_hashes(plain_len: int, enc: bytes) -> list:
    step = config.get_encrypted_block_size(plain_len)
    return [hashlib.sha256(enc[i:i + step]).hexdigest() for i in range(0, len(enc), step)]


# --- cache hit must still carry the manifest --------------------------------

BLOCKS = ["a" * 64, "b" * 64, "c" * 64]


@pytest.fixture
def db_row(monkeypatch):
    crud.file_metadata_cache.clear()
    row = {"hash": "h", "size": 3 * 262144, "updated_at": 1, "device_name": "Deck", "blocks": BLOCKS}
    conn = MagicMock()
    conn.cursor.return_value.fetchone.side_effect = lambda: dict(row)

    @contextmanager
    def fake_get_db():
        yield conn

    monkeypatch.setattr(files_router, "get_db", fake_get_db)
    # Prime the cache the way upload_fragment / finalize do.
    crud.get_file_metadata(conn, 1, "ps2/card.ps2")
    yield
    crud.file_metadata_cache.clear()


def test_blocks_check_after_a_cache_hit_reports_only_changed_blocks(db_row):
    resp = client.post("/api/v1/blocks/check", json={
        "path": "ps2/card.ps2", "blocks": [BLOCKS[0], "x" * 64, BLOCKS[2]]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["missing"] == [1]


def test_manifest_after_a_cache_hit_is_not_empty(db_row):
    resp = client.get("/api/v1/files/manifest", params={"path": "ps2/card.ps2"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["blocks"] == BLOCKS


# --- finalize computes the manifest of the file as it ends up ---------------

@contextmanager
def _fake_get_db():
    yield MagicMock()


def _finalize(tmp_path, monkeypatch, old_plain: bytes, new_plain: bytes):
    monkeypatch.setattr(files_router, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(utils_module, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(version_manager, "storage_root", str(tmp_path))
    rel = "ps2/Mcd001.ps2"
    blob = tmp_path / "1" / rel
    blob.parent.mkdir(parents=True)
    blob.write_bytes(encrypt_like_client(old_plain))
    new_enc = encrypt_like_client(new_plain)
    with open(blob, "r+b") as f:  # upload_fragment overwrites without truncating
        f.write(new_enc)

    recorded = {}
    monkeypatch.setattr(files_router, "get_db", _fake_get_db)
    monkeypatch.setattr(files_router.crud, "get_file_metadata",
                        lambda c, u, p: {"size": len(old_plain), "device_name": "x"})
    monkeypatch.setattr(files_router.crud, "upsert_file_metadata",
                        lambda conn, uid, path, hash, size, updated_at, device_name, blocks:
                        recorded.setdefault("blocks", blocks))

    resp = client.post("/api/v1/upload/finalize", json={
        "path": rel, "hash": "h", "size": len(new_plain), "updated_at": 2, "device_name": "Nova"})
    assert resp.status_code == 200, resp.text
    return recorded["blocks"], client_block_hashes(len(new_plain), new_enc)


def test_manifest_of_a_shrunk_file_has_no_stale_tail(tmp_path, monkeypatch):
    blocks, expected = _finalize(tmp_path, monkeypatch, b"O" * (3 * 262144 + 500), b"N" * (262144 + 100))
    assert blocks == expected


def test_manifest_of_a_file_that_dropped_below_the_large_block_threshold(tmp_path, monkeypatch):
    old = b"O" * (config.BLOCK_THRESHOLD + 5 * 1024 * 1024)
    new = b"N" * (config.BLOCK_THRESHOLD - 4 * 1024 * 1024)
    blocks, expected = _finalize(tmp_path, monkeypatch, old, new)
    assert blocks == expected


def test_manifest_uses_plaintext_size_just_under_the_threshold(tmp_path, monkeypatch):
    # Under 10 MB as plaintext, over it once encrypted: the client splits it in
    # 256 KB blocks, so the server must too.
    plain = b"P" * (config.BLOCK_THRESHOLD - 100)
    assert config.get_encrypted_file_size(len(plain)) > config.BLOCK_THRESHOLD
    blocks, expected = _finalize(tmp_path, monkeypatch, plain, plain)
    assert blocks == expected
