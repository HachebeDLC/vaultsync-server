"""Concurrent /romm/sync calls for saves with the same file name.

Reassembly runs outside romm_push_lock and used to write every save to
temp_reassembly/<user>/<basename>. Two saves called system.sav (or data0.bin)
overwrote each other's plaintext, so one game's save could be pushed under
another game's RomM entry, and the first task to finish deleted the file the
other was still using. Each task now gets its own directory, keeping the
basename RomM stores the upload under.
"""
import base64
import os
from contextlib import contextmanager
from unittest.mock import MagicMock

from app import database as _db  # noqa: E402
_db.get_pool = lambda: MagicMock()
_db.init_db = lambda: None

from fastapi.testclient import TestClient  # noqa: E402

from app import utils as utils_module
from app.dependencies import get_current_user
from app.main import app
from app.routers import files as files_router

app.dependency_overrides[get_current_user] = lambda: {"id": 1, "email": "t@x"}
client = TestClient(app)

KEY = base64.urlsafe_b64encode(b"k" * 32).decode()


@contextmanager
def _fake_get_db():
    yield MagicMock()


def test_same_basename_syncs_use_separate_paths_and_clean_up(tmp_path, monkeypatch):
    monkeypatch.setattr(files_router, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(utils_module, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(files_router, "get_db", _fake_get_db)
    monkeypatch.setattr(files_router.crud, "get_file_metadata", lambda c, u, p: {"size": 10, "device_name": "x"})

    paths = ["switch/0100000000010000/system.sav", "switch/0100000000020000/system.sav"]
    for rel in paths:
        blob = tmp_path / "1" / rel
        blob.parent.mkdir(parents=True)
        blob.write_bytes(b"x")

    outputs = []

    def fake_reassemble(src, output_path, key, size):
        outputs.append(output_path)
        with open(output_path, "wb") as f:
            f.write(src.encode())
        raise RuntimeError("stop before RomM")  # keep the test offline

    monkeypatch.setattr(files_router.reassembly_service, "reassemble_file", fake_reassemble)

    for rel in paths:
        resp = client.post("/api/v1/romm/sync", json={"path": rel, "key": KEY})
        assert resp.status_code == 200, resp.text

    assert len(outputs) == 2
    assert outputs[0] != outputs[1]
    assert all(os.path.basename(p) == "system.sav" for p in outputs)
    assert not any(os.path.exists(os.path.dirname(p)) for p in outputs), "task dirs must be removed"
