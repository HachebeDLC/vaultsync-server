"""RomM credentials sent on finalize (x-romm-url / x-romm-api-key).

* A new URL with the same API key was never saved: only the key was compared.
* get_current_user caches the user row for five minutes and the RomM
  endpoints read the credentials from it, so after a change they kept using
  the old RomM, starting with the sync the same finalize triggers.
"""
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock

from app import database as _db  # noqa: E402
_db.get_pool = lambda: MagicMock()
_db.init_db = lambda: None

from fastapi.testclient import TestClient  # noqa: E402

from app import dependencies
from app import utils as utils_module
from app.dependencies import get_current_user
from app.main import app
from app.routers import files as files_router
from app.services.version_manager import version_manager

OLD_URL = "http://192.168.1.10:8080"
NEW_URL = "http://192.168.1.20:8080"
USER = {"id": 1, "email": "t@x", "romm_url": OLD_URL, "romm_api_key": "k"}

app.dependency_overrides[get_current_user] = lambda: dict(USER)
client = TestClient(app)


def test_new_url_with_same_key_is_saved_and_used_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(files_router, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(utils_module, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(version_manager, "storage_root", str(tmp_path))
    rel = "gba/game.srm"
    blob = tmp_path / "1" / rel
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"save")

    conn = MagicMock()
    conn.cursor.return_value.fetchone.return_value = {"romm_url": OLD_URL, "romm_api_key": "k"}

    @contextmanager
    def fake_get_db():
        yield conn

    monkeypatch.setattr(files_router, "get_db", fake_get_db)
    monkeypatch.setattr(files_router.crud, "get_file_metadata", lambda c, u, p: None)
    monkeypatch.setattr(files_router.crud, "upsert_file_metadata", lambda *a, **k: None)
    saved = []
    monkeypatch.setattr(files_router.crud, "update_user_romm_creds",
                        lambda c, uid, url, key: saved.append((url, key)))
    romm = MagicMock()
    romm.fetch_entire_library = AsyncMock(return_value=[])
    monkeypatch.setattr(files_router, "get_romm_client", lambda *a: romm)
    monkeypatch.setattr(files_router.crud, "sync_user_romm_library", lambda *a: None)
    synced_with = []

    async def fake_romm_sync(body, background_tasks, current_user):
        synced_with.append(current_user["romm_url"])

    monkeypatch.setattr(files_router, "romm_sync", fake_romm_sync)
    dependencies.user_cache["1"] = dict(USER)

    resp = client.post(
        "/api/v1/upload/finalize",
        json={"path": rel, "hash": "h", "size": 4, "updated_at": 1, "device_name": "Deck"},
        headers={"x-romm-url": NEW_URL, "x-romm-api-key": "k", "x-vaultsync-romm-key": "a2V5"},
    )

    assert resp.status_code == 200, resp.text
    assert saved == [(NEW_URL, "k")]
    assert "1" not in dependencies.user_cache, "cached user row must be dropped"
    assert synced_with == [NEW_URL], "the sync this finalize triggers must use the new RomM"
