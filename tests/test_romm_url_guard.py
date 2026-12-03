"""Where the server may send RomM requests (app/services/romm_url_guard.py).

Any signed-in client sets its RomM URL through the x-romm-url header, and the
server then calls it on its own. Without a check, that reached the server
itself, cloud metadata, or whatever a redirect pointed at.
"""
from contextlib import contextmanager
from unittest.mock import MagicMock

from app import database as _db  # noqa: E402
_db.get_pool = lambda: MagicMock()
_db.init_db = lambda: None

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import utils as utils_module
from app.dependencies import get_current_user
from app.main import app
from app.routers import files as files_router
from app.services import romm_url_guard as guard
from app.services.romm_client import RomMClient
from app.services.version_manager import version_manager


@pytest.fixture(autouse=True)
def no_config(monkeypatch):
    monkeypatch.delenv("ROMM_ALLOWED_HOSTS", raising=False)
    monkeypatch.setattr(guard, "ROMM_URL", "")


# --- address and syntax rules -----------------------------------------------

@pytest.mark.parametrize("addr", [
    "127.0.0.1", "127.8.8.8", "::1", "169.254.169.254", "fe80::1", "0.0.0.0", "::",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254", "224.0.0.1", "240.0.0.1",
])
def test_blocked_addresses(addr):
    with pytest.raises(guard.RommUrlRejected):
        guard.check_addresses("romm.example", [addr])


@pytest.mark.parametrize("addr", ["192.168.1.10", "10.0.0.5", "172.17.0.3", "fd00::5", "93.184.216.34"])
def test_lan_and_public_addresses_are_allowed(addr):
    guard.check_addresses("romm.example", [addr])


def test_one_blocked_address_among_several_rejects_the_host():
    with pytest.raises(guard.RommUrlRejected):
        guard.check_addresses("romm.example", ["192.168.1.10", "127.0.0.1"])


@pytest.mark.parametrize("url", [
    "ftp://romm.example/", "file:///etc/passwd", "gopher://romm.example/",
    "http://user:pw@romm.example/", "http:///nohost", "romm.example", "",
])
def test_bad_url_forms(url):
    with pytest.raises(guard.RommUrlRejected):
        guard.check_url_syntax(url)


def test_check_url_resolves_ip_literals():
    guard.check_url("http://192.168.1.10:8080")
    with pytest.raises(guard.RommUrlRejected):
        guard.check_url("http://127.0.0.1:8080")


def test_allowlist_is_strict_and_overrides_address_rules(monkeypatch):
    monkeypatch.setenv("ROMM_ALLOWED_HOSTS", "localhost, romm.lan")
    guard.check_url("http://localhost:8080")          # listed: allowed although loopback
    guard.check_addresses("romm.lan", ["127.0.0.1"])
    with pytest.raises(guard.RommUrlRejected):
        guard.check_addresses("other.lan", ["192.168.1.10"])  # not listed


def test_server_romm_url_host_is_trusted(monkeypatch):
    monkeypatch.setattr(guard, "ROMM_URL", "http://localhost:3000")
    guard.check_url("http://localhost:3000/api")


# --- every request the RomM client sends, redirects included ----------------

def _client_with(handler):
    client = RomMClient("http://192.168.1.10:8080", "key")
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        event_hooks={"request": [guard.guard_request]},
    )
    return client


async def test_romm_client_installs_the_guard():
    client = RomMClient("http://192.168.1.10:8080", "key")
    http = await client._get_client()
    try:
        assert guard.guard_request in http.event_hooks["request"]
    finally:
        await client.close()


async def test_request_to_loopback_is_refused_before_it_is_sent():
    sent = []
    client = _client_with(lambda req: sent.append(req) or httpx.Response(200))
    http = await client._get_client()
    with pytest.raises(httpx.ConnectError):
        await http.get("http://127.0.0.1:8000/")
    assert sent == []
    await client.close()


async def test_redirect_to_metadata_is_refused():
    sent = []

    def handler(req):
        sent.append(str(req.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    client = _client_with(handler)
    http = await client._get_client()
    with pytest.raises(guard.RommUrlRejected):
        await http.get("http://192.168.1.10:8080/api/saves/1/content/x", follow_redirects=True)
    assert sent == ["http://192.168.1.10:8080/api/saves/1/content/x"]
    await client.close()


# --- finalize does not store a refused URL ----------------------------------

app.dependency_overrides[get_current_user] = lambda: {"id": 1, "email": "t@x"}
http_client = TestClient(app)


@contextmanager
def _fake_get_db():
    yield MagicMock()


@pytest.mark.parametrize("romm_url, stored", [
    ("http://127.0.0.1:8080", False),
    ("http://169.254.169.254", False),
    ("file:///etc/passwd", False),
    ("http://192.168.1.10:8080", True),
])
def test_finalize_stores_only_acceptable_romm_urls(tmp_path, monkeypatch, romm_url, stored):
    monkeypatch.setattr(files_router, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(utils_module, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(version_manager, "storage_root", str(tmp_path))
    rel = "gba/game.srm"
    blob = tmp_path / "1" / rel
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"save")

    monkeypatch.setattr(files_router, "get_db", _fake_get_db)
    monkeypatch.setattr(files_router.crud, "get_file_metadata", lambda c, u, p: None)
    monkeypatch.setattr(files_router.crud, "upsert_file_metadata", lambda *a, **k: None)
    saved = []
    monkeypatch.setattr(files_router.crud, "update_user_romm_creds", lambda conn, uid, url, key: saved.append(url))
    monkeypatch.setattr(files_router, "get_romm_client", lambda *a: MagicMock())

    resp = http_client.post(
        "/api/v1/upload/finalize",
        json={"path": rel, "hash": "h", "size": 4, "updated_at": 1, "device_name": "Deck"},
        headers={"x-romm-url": romm_url, "x-romm-api-key": "k"},
    )

    assert resp.status_code == 200, resp.text
    assert saved == ([romm_url] if stored else [])
