"""`/versions/restore` must only restore a version of the requested file.

`version_id` used to be joined to the version directory unchecked. An absolute
value (os.path.join drops the directory) or one with ".." let any signed-in
user copy an arbitrary server file, e.g. /proc/self/environ holding
VAULTSYNC_SECRET, into their own storage and fetch it with /download.
"""
import os
from contextlib import contextmanager
from unittest.mock import MagicMock

from app import database as _db  # noqa: E402
_db.get_pool = lambda: MagicMock()
_db.init_db = lambda: None

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.dependencies import get_current_user
from app.main import app
from app import utils as utils_module
from app.routers import files as files_router
from app.services.version_manager import version_manager

app.dependency_overrides[get_current_user] = lambda: {"id": 1, "email": "t@x"}
client = TestClient(app)

REL = "gba/pokemon.srm"


@contextmanager
def _fake_get_db():
    yield MagicMock()


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(files_router, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(utils_module, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(version_manager, "storage_root", str(tmp_path))
    monkeypatch.setattr(files_router, "get_db", _fake_get_db)
    monkeypatch.setattr(files_router.crud, "get_file_metadata", lambda c, u, p: None)
    target = tmp_path / "1" / REL
    target.parent.mkdir(parents=True)
    target.write_bytes(b"current save")
    return tmp_path


def _restore(version_id):
    return client.post("/api/v1/versions/restore", json={"path": REL, "version_id": version_id})


@pytest.mark.parametrize("version_id", [
    "/etc/hostname",
    "/proc/self/environ",
    "../../2/gba/pokemon.srm",
    "gba_pokemon.srm.~1~x~/../../../2/gba/pokemon.srm",
    "..",
    "",
])
def test_restore_rejects_ids_outside_the_version_dir(storage, version_id):
    # Another user's file, reachable with ".." if the id were joined as-is.
    other = storage / "2" / REL
    other.parent.mkdir(parents=True)
    other.write_bytes(b"other user's save")

    resp = _restore(version_id)

    assert resp.status_code == 404, resp.text
    assert (storage / "1" / REL).read_bytes() == b"current save"


def test_restore_rejects_a_version_of_another_file(storage):
    other_file = storage / "1" / "gba" / "zelda.srm"
    other_file.write_bytes(b"zelda")
    version_manager.create_version(1, "gba/zelda.srm", "Deck")
    zelda_version = version_manager.list_versions(1, "gba/zelda.srm")[0]["version_id"]

    resp = _restore(zelda_version)

    assert resp.status_code == 404, resp.text
    assert (storage / "1" / REL).read_bytes() == b"current save"


def test_restore_accepts_a_real_version(storage):
    version_manager.create_version(1, REL, "Deck")
    version_id = version_manager.list_versions(1, REL)[0]["version_id"]
    (storage / "1" / REL).write_bytes(b"newer save")

    resp = _restore(version_id)

    assert resp.status_code == 200, resp.text
    assert (storage / "1" / REL).read_bytes() == b"current save"
