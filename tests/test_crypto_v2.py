"""Block format 2 on the server: storage, verification and when it switches on.

See app/services/block_crypto.py and app/services/crypto_format.py.
"""
import asyncio
import os
from contextlib import contextmanager
from unittest.mock import MagicMock

from app import database as _db  # noqa: E402
_db.get_pool = lambda: MagicMock()
_db.init_db = lambda: None

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import dependencies, utils as utils_module  # noqa: E402
from app.config import get_block_size, get_encrypted_file_size  # noqa: E402
from app.dependencies import get_current_user  # noqa: E402
from app.main import app  # noqa: E402
from app.routers import files as files_router  # noqa: E402
from app.services import block_crypto as bc  # noqa: E402
from app.services import crypto_format as cf  # noqa: E402
from app.services.reassembly_service import reassembly_service  # noqa: E402
from app.services.version_manager import version_manager  # noqa: E402

KEY = bytes(range(32))
USER = {"id": 1, "email": "t@x"}
client = TestClient(app)


@pytest.fixture(autouse=True)
def _user():
    previous = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = lambda: USER
    yield
    if previous is None:
        app.dependency_overrides.pop(get_current_user, None)
    else:
        app.dependency_overrides[get_current_user] = previous


@contextmanager
def _fake_get_db():
    yield MagicMock()


def encrypt_file(data: bytes, fmt: int) -> bytes:
    bs = get_block_size(len(data))
    out = b""
    for index, start in enumerate(range(0, len(data), bs)):
        block = data[start:start + bs]
        out += bc.encrypt_block_v2(block, KEY, index) if fmt == 2 else bc.encrypt_block_v1(block, KEY)
    return out


def _storage(tmp_path, monkeypatch):
    monkeypatch.setattr(files_router, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(utils_module, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(version_manager, "storage_root", str(tmp_path))
    monkeypatch.setattr(files_router, "get_db", _fake_get_db)


def _write_blob(tmp_path, rel, data):
    path = os.path.join(str(tmp_path), "1", rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


# --- sizes -----------------------------------------------------------------

@pytest.mark.parametrize("size", [1, 100, 262144, 262145, 600000, 10 * 1024 * 1024 + 7])
def test_v2_encrypted_size_is_exact(size):
    data = os.urandom(size)
    assert len(encrypt_file(data, 2)) == get_encrypted_file_size(size, 2)


# --- reassembly (RomM push) ------------------------------------------------

@pytest.mark.parametrize("fmt", [1, 2])
def test_reassembly_reads_both_formats(tmp_path, fmt):
    data = os.urandom(600000)
    src = tmp_path / "blob"
    src.write_bytes(encrypt_file(data, fmt))
    out = tmp_path / "out"
    reassembly_service.reassemble_file(str(src), str(out), KEY, len(data))
    assert out.read_bytes() == data


def test_reassembly_refuses_reordered_v2_blocks(tmp_path):
    data = os.urandom(600000)
    blob = encrypt_file(data, 2)
    ebs = 262144 + bc.OVERHEAD_V2
    swapped = blob[ebs:2 * ebs] + blob[:ebs] + blob[2 * ebs:]
    src = tmp_path / "blob"
    src.write_bytes(swapped)
    with pytest.raises(Exception):
        reassembly_service.reassemble_file(str(src), str(tmp_path / "out"), KEY, len(data))


# --- hashes and downloads --------------------------------------------------

def test_manifest_hashes_v2_blocks(tmp_path):
    data = os.urandom(600000)
    blob = encrypt_file(data, 2)
    path = tmp_path / "blob"
    path.write_bytes(blob)
    _, blocks = asyncio.run(utils_module.calculate_file_hash_and_blocks(str(path), len(data)))
    ebs = 262144 + bc.OVERHEAD_V2
    import hashlib
    assert blocks == [hashlib.sha256(blob[i:i + ebs]).hexdigest() for i in range(0, len(blob), ebs)]


@pytest.mark.parametrize("fmt", [1, 2])
def test_download_reports_format(tmp_path, monkeypatch, fmt):
    _storage(tmp_path, monkeypatch)
    _write_blob(tmp_path, "gba/game.srm", encrypt_file(os.urandom(1000), fmt))
    resp = client.post("/api/v1/download", json={"filename": "gba/game.srm"})
    assert resp.status_code == 200
    assert resp.headers["x-vaultsync-encrypted"] == "true"
    assert resp.headers["x-vaultsync-format"] == str(fmt)


def test_block_download_uses_v2_block_size(tmp_path, monkeypatch):
    _storage(tmp_path, monkeypatch)
    data = os.urandom(600000)
    blob = encrypt_file(data, 2)
    _write_blob(tmp_path, "ps2/card.ps2", blob)
    monkeypatch.setattr(files_router.crud, "get_file_metadata", lambda c, u, p: {"size": len(data)})
    resp = client.post("/api/v1/blocks/download", json={"path": "ps2/card.ps2", "indices": [1]})
    ebs = 262144 + bc.OVERHEAD_V2
    assert resp.headers["x-vaultsync-format"] == "2"
    assert resp.content == blob[ebs:2 * ebs]
    assert bc.decrypt_block(resp.content, KEY, 1) == data[262144:524288]


def test_block_check_reports_every_block_when_formats_differ(tmp_path, monkeypatch):
    _storage(tmp_path, monkeypatch)
    _write_blob(tmp_path, "gba/game.srm", encrypt_file(os.urandom(600000), 1))
    monkeypatch.setattr(files_router.crud, "get_file_metadata_with_blocks",
                        lambda c, u, p: {"blocks": ["a", "b", "c"]})
    same = client.post("/api/v1/blocks/check", json={"path": "gba/game.srm", "blocks": ["a", "x", "c"]})
    assert same.json() == {"missing": [1]}
    other = client.post("/api/v1/blocks/check", json={"path": "gba/game.srm", "blocks": ["a", "x", "c"], "format": 2})
    assert other.json() == {"missing": [0, 1, 2]}


# --- finalize --------------------------------------------------------------

def _finalize(rel, size):
    return client.post("/api/v1/upload/finalize", json={
        "path": rel, "hash": "h", "size": size, "updated_at": 2000, "device_name": "Deck",
    })


@pytest.mark.parametrize("fmt", [1, 2])
def test_finalize_accepts_a_whole_blob(tmp_path, monkeypatch, fmt):
    _storage(tmp_path, monkeypatch)
    data = os.urandom(600000)
    _write_blob(tmp_path, "gba/game.srm", encrypt_file(data, fmt))
    monkeypatch.setattr(files_router.crud, "get_file_metadata", lambda c, u, p: None)
    upserts = []
    monkeypatch.setattr(files_router.crud, "upsert_file_metadata", lambda *a: upserts.append(a))
    assert _finalize("gba/game.srm", len(data)).status_code == 200
    assert len(upserts) == 1


def test_finalize_truncates_a_shrunk_v2_blob(tmp_path, monkeypatch):
    _storage(tmp_path, monkeypatch)
    old, new = os.urandom(600000), os.urandom(300000)
    # The new, shorter file was written over the old one in place.
    blob = bytearray(encrypt_file(old, 2))
    new_blob = encrypt_file(new, 2)
    blob[:len(new_blob)] = new_blob
    path = _write_blob(tmp_path, "gba/game.srm", bytes(blob))
    monkeypatch.setattr(files_router.crud, "get_file_metadata", lambda c, u, p: None)
    monkeypatch.setattr(files_router.crud, "upsert_file_metadata", lambda *a: None)
    assert _finalize("gba/game.srm", len(new)).status_code == 200
    assert open(path, "rb").read() == new_blob


def test_finalize_refuses_mixed_formats_and_restores(tmp_path, monkeypatch):
    _storage(tmp_path, monkeypatch)
    rel = "gba/game.srm"
    data = os.urandom(600000)
    good = encrypt_file(data, 1)
    path = _write_blob(tmp_path, rel, good)
    version_manager.create_version(1, rel, "OldDevice")

    # A format-2 block patched at index 1 of the format-1 blob.
    blob = bytearray(good)
    v2 = bc.encrypt_block_v2(data[262144:524288], KEY, 1)
    offset = 262144 + 39
    blob[offset:offset + len(v2)] = v2
    with open(path, "wb") as f:
        f.write(bytes(blob))

    meta = {"hash": "old", "size": len(data), "updated_at": 1, "device_name": "OldDevice"}
    monkeypatch.setattr(files_router.crud, "get_file_metadata", lambda c, u, p: meta)
    upserts = []
    monkeypatch.setattr(files_router.crud, "upsert_file_metadata", lambda *a: upserts.append(a))

    resp = _finalize(rel, len(data))
    assert resp.status_code == 409, resp.text
    assert upserts == []
    assert open(path, "rb").read() == good


def test_finalize_refuses_a_new_blob_with_a_missing_block(tmp_path, monkeypatch):
    _storage(tmp_path, monkeypatch)
    data = os.urandom(600000)
    blob = encrypt_file(data, 2)
    path = _write_blob(tmp_path, "gba/new.srm", blob[:262144 + bc.OVERHEAD_V2])
    monkeypatch.setattr(files_router.crud, "get_file_metadata", lambda c, u, p: None)
    monkeypatch.setattr(files_router.crud, "upsert_file_metadata", lambda *a: pytest.fail("must not store"))
    assert _finalize("gba/new.srm", len(data)).status_code == 409
    assert not os.path.exists(path)


# --- when format 2 switches on ----------------------------------------------

DAY = 24 * 60 * 60 * 1000


def test_write_format_waits_for_the_grace_period(monkeypatch):
    monkeypatch.delenv("CRYPTO_V2", raising=False)
    monkeypatch.setenv("CRYPTO_V2_GRACE_DAYS", "14")
    seen = 1_000_000_000_000
    user = {"legacy_client_seen_at": seen}
    assert cf.write_format_for(user, now=seen + 13 * DAY) == 1
    assert cf.write_format_for(user, now=seen + 14 * DAY) == 2
    assert cf.write_format_for({"legacy_client_seen_at": None}, now=seen) == 2


def test_write_format_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("CRYPTO_V2", "off")
    assert cf.write_format_for({"legacy_client_seen_at": None}) == 1
    assert cf.v2_from({}) is None


def test_crypto_endpoint(monkeypatch):
    monkeypatch.delenv("CRYPTO_V2", raising=False)
    monkeypatch.setenv("CRYPTO_V2_GRACE_DAYS", "14")
    seen = cf.now_ms() - DAY
    app.dependency_overrides[get_current_user] = lambda: {"id": 1, "legacy_client_seen_at": seen}
    body = client.get("/api/v1/crypto").json()
    assert body == {"read_formats": [1, 2], "write_format": 1,
                    "legacy_client_seen_at": seen, "v2_from": seen + 14 * DAY}


def test_capability_header():
    assert cf.client_reads_v2({"x-vaultsync-crypto": "1,2"})
    assert cf.client_reads_v2({"x-vaultsync-crypto": " 2 "})
    assert not cf.client_reads_v2({"x-vaultsync-crypto": "1"})
    assert not cf.client_reads_v2({})


class _Req:
    def __init__(self, headers):
        self.headers = headers


def test_a_legacy_request_is_recorded_at_most_hourly(monkeypatch):
    writes = []
    monkeypatch.setattr(dependencies, "get_db", _fake_get_db)
    monkeypatch.setattr(dependencies.crud, "set_legacy_client_seen", lambda c, uid, when: writes.append(when))
    now = cf.now_ms()
    user = {"id": 1, "legacy_client_seen_at": now - 2 * 60 * 60 * 1000}

    asyncio.run(dependencies._note_client(_Req({}), user))
    assert len(writes) == 1 and user["legacy_client_seen_at"] == writes[0]
    asyncio.run(dependencies._note_client(_Req({}), user))
    assert len(writes) == 1  # within the hour: no second write

    user["legacy_client_seen_at"] = 0
    asyncio.run(dependencies._note_client(_Req({"x-vaultsync-crypto": "1,2"}), user))
    assert len(writes) == 1 and user["legacy_client_seen_at"] == 0
