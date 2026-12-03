"""Password reset by e-mail, wrapped master key and key transfer.

The database is replaced by an in-memory fake of the crud functions these
routes use; see services/account_keys.py for the design.
"""
import os
import time
from contextlib import contextmanager
from unittest.mock import MagicMock

from app import database as _db  # noqa: E402
_db.get_pool = lambda: MagicMock()
_db.init_db = lambda: None

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.dependencies import get_current_user  # noqa: E402
from app.limiter import limiter  # noqa: E402
from app.main import app  # noqa: E402
from app.routers import account as account_router  # noqa: E402
from app.routers import auth as auth_router  # noqa: E402
from app.services import account_keys as ak  # noqa: E402
from app.services import mailer  # noqa: E402

client = TestClient(app)


class FakeDb:
    def __init__(self):
        self.users = {}
        self.resets = {}
        self.transfers = {}
        self.deleted_files_for = []
        self._next_reset = 1

    def add_user(self, uid, email, password="old-password", **extra):
        self.users[uid] = {
            "id": uid, "email": email, "salt": "abcd",
            "password_hash": auth_router.pwd_context.hash(password),
            "wrapped_key": None, "recovery_wrapped_key": None, "key_reset_at": None,
            **extra,
        }
        return self.users[uid]

    # crud API ------------------------------------------------------------
    def get_user_by_email(self, conn, email):
        return next((dict(u) for u in self.users.values() if u["email"] == email), None)

    def get_user_by_id(self, conn, uid):
        u = self.users.get(uid)
        return dict(u) if u else None

    def set_wrapped_key(self, conn, uid, value):
        self.users[uid]["wrapped_key"] = value

    def set_recovery_wrapped_key(self, conn, uid, value):
        self.users[uid]["recovery_wrapped_key"] = value

    def reset_password(self, conn, uid, password_hash, when):
        self.users[uid].update(password_hash=password_hash, wrapped_key=None, key_reset_at=when)

    def clear_key_reset(self, conn, uid):
        self.users[uid].update(wrapped_key=None, recovery_wrapped_key=None, key_reset_at=None)

    def delete_all_user_files(self, conn, uid):
        self.deleted_files_for.append(uid)

    def create_password_reset(self, conn, uid, code_hash, expires_at):
        self.resets = {k: v for k, v in self.resets.items() if v["user_id"] != uid}
        rid = self._next_reset
        self._next_reset += 1
        self.resets[rid] = {"id": rid, "user_id": uid, "code_hash": code_hash,
                            "expires_at": expires_at, "attempts": 0, "used": False}

    def get_password_reset(self, conn, uid):
        live = [r for r in self.resets.values() if r["user_id"] == uid and not r["used"]]
        return dict(live[-1]) if live else None

    def count_password_reset_attempt(self, conn, rid):
        self.resets[rid]["attempts"] += 1

    def use_password_reset(self, conn, rid):
        self.resets[rid]["used"] = True

    def create_key_transfer(self, conn, tid, uid, device_name, public_key, created_at, expires_at):
        self.transfers = {k: v for k, v in self.transfers.items() if v["user_id"] != uid}
        self.transfers[tid] = {"id": tid, "user_id": uid, "device_name": device_name,
                               "requester_public_key": public_key, "responder_public_key": None,
                               "payload": None, "created_at": created_at, "expires_at": expires_at}

    def get_key_transfer(self, conn, uid, tid=None):
        now = int(time.time())
        for t in self.transfers.values():
            if t["user_id"] == uid and t["expires_at"] > now and (tid is None or t["id"] == tid):
                return dict(t)
        return None

    def answer_key_transfer(self, conn, uid, tid, public_key, payload):
        t = self.transfers.get(tid)
        if not t or t["user_id"] != uid or t["payload"] is not None or t["expires_at"] <= time.time():
            return False
        t.update(responder_public_key=public_key, payload=payload)
        return True

    def delete_key_transfer(self, conn, uid, tid):
        if self.transfers.get(tid, {}).get("user_id") == uid:
            del self.transfers[tid]


@contextmanager
def _fake_get_db():
    yield MagicMock()


@pytest.fixture
def db(monkeypatch, tmp_path):
    fake = FakeDb()
    for module in (account_router, auth_router):
        monkeypatch.setattr(module, "get_db", _fake_get_db)
        for name in dir(fake):
            if not name.startswith("_") and hasattr(module.crud, name):
                monkeypatch.setattr(module.crud, name, getattr(fake, name))
    monkeypatch.setattr(auth_router, "create_tokens", lambda uid: ("access", "refresh"))
    monkeypatch.setattr(account_router, "STORAGE_DIR", str(tmp_path))
    limiter.reset()
    yield fake
    limiter.reset()


@pytest.fixture
def mails(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "is_configured", lambda: True)
    monkeypatch.setattr(mailer, "send_mail_logged", lambda to, subject, body: sent.append((to, subject, body)))
    return sent


@pytest.fixture
def as_user(db):
    previous = app.dependency_overrides.get(get_current_user)

    def _login(user):
        app.dependency_overrides[get_current_user] = lambda: user
    yield _login
    if previous is None:
        app.dependency_overrides.pop(get_current_user, None)
    else:
        app.dependency_overrides[get_current_user] = previous


def _code_from(mail_body: str) -> str:
    for line in mail_body.splitlines():
        if line.startswith("Your code: "):
            return line.split(": ", 1)[1]
    raise AssertionError("no code in mail")


NEW_CLIENT = {"x-vaultsync-crypto": "1,2,kw"}


# --- key status --------------------------------------------------------------

def test_key_status():
    assert ak.key_status({}) == "derived"
    assert ak.key_status({"wrapped_key": "w"}) == "wrapped"
    assert ak.key_status({"key_reset_at": 5}) == "missing"
    assert ak.key_status({"key_reset_at": 5, "wrapped_key": "w"}) == "wrapped"


def test_capability_header():
    assert ak.client_wraps_keys({"x-vaultsync-crypto": "1,2,kw"})
    assert not ak.client_wraps_keys({"x-vaultsync-crypto": "1,2"})
    assert not ak.client_wraps_keys({})


def test_reset_codes_are_typeable_and_normalised():
    code = ak.new_reset_code()
    assert len(code) == ak.RESET_CODE_LENGTH
    assert not set(code) & set("01OIL")
    h = ak.hash_reset_code(code)
    assert ak.reset_code_matches(f" {code[:4].lower()}-{code[4:]} ", h)
    assert not ak.reset_code_matches("AAAAAAAA", h)


# --- login ---------------------------------------------------------------------

def test_login_reports_key_fields(db):
    db.add_user(1, "a@x.com", wrapped_key="W", recovery_wrapped_key="R")
    r = client.post("/login", json={"email": "a@x.com", "password": "old-password"}, headers=NEW_CLIENT)
    assert r.status_code == 200
    user = r.json()["user"]
    assert user["key_status"] == "wrapped"
    assert user["wrapped_key"] == "W"
    assert user["has_recovery_code"] is True
    assert "recovery_wrapped_key" not in user  # only to a logged-in GET /key


def test_old_app_still_logs_in_without_a_reset(db):
    db.add_user(1, "a@x.com")
    r = client.post("/login", json={"email": "a@x.com", "password": "old-password"})
    assert r.status_code == 200
    assert r.json()["user"]["key_status"] == "derived"


def test_old_app_is_refused_after_a_reset(db):
    db.add_user(1, "a@x.com", key_reset_at=123)
    r = client.post("/login", json={"email": "a@x.com", "password": "old-password"},
                    headers={"x-vaultsync-crypto": "1,2"})
    assert r.status_code == 426
    r = client.post("/login", json={"email": "a@x.com", "password": "old-password"}, headers=NEW_CLIENT)
    assert r.status_code == 200
    assert r.json()["user"]["key_status"] == "missing"


def test_wrong_password_is_still_401_for_reset_accounts(db):
    db.add_user(1, "a@x.com", key_reset_at=123)
    r = client.post("/login", json={"email": "a@x.com", "password": "nope"})
    assert r.status_code == 401


# --- forgot / reset ------------------------------------------------------------

def test_forgot_needs_smtp(db, monkeypatch):
    monkeypatch.setattr(mailer, "is_configured", lambda: False)
    r = client.post("/api/v1/auth/password/forgot", json={"email": "a@x.com"})
    assert r.status_code == 503


def test_forgot_answers_the_same_for_unknown_emails(db, mails):
    db.add_user(1, "a@x.com")
    known = client.post("/api/v1/auth/password/forgot", json={"email": "a@x.com"})
    unknown = client.post("/api/v1/auth/password/forgot", json={"email": "b@x.com"})
    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json()
    assert [m[0] for m in mails] == ["a@x.com"]


def test_reset_flow(db, mails):
    db.add_user(1, "a@x.com", wrapped_key="OLDWRAP")
    client.post("/api/v1/auth/password/forgot", json={"email": "a@x.com"})
    code = _code_from(mails[0][2])
    stored = next(iter(db.resets.values()))
    assert code not in stored["code_hash"]  # only a hash is kept

    r = client.post("/api/v1/auth/password/reset",
                    json={"email": "a@x.com", "code": code.lower(), "new_password": "new-password"})
    assert r.status_code == 200
    user = db.users[1]
    assert user["wrapped_key"] is None  # wrapped with the old password
    assert user["key_reset_at"]
    assert auth_router.pwd_context.verify("new-password", user["password_hash"])
    assert mails[-1][1] == "VaultSync password changed"

    # One use only.
    r = client.post("/api/v1/auth/password/reset",
                    json={"email": "a@x.com", "code": code, "new_password": "again"})
    assert r.status_code == 400

    r = client.post("/login", json={"email": "a@x.com", "password": "new-password"}, headers=NEW_CLIENT)
    assert r.json()["user"]["key_status"] == "missing"


def test_reset_gives_up_after_five_wrong_codes(db, mails):
    db.add_user(1, "a@x.com")
    client.post("/api/v1/auth/password/forgot", json={"email": "a@x.com"})
    code = _code_from(mails[0][2])
    wrong = "22222222" if code != "22222222" else "33333333"
    for _ in range(ak.RESET_CODE_MAX_ATTEMPTS):
        r = client.post("/api/v1/auth/password/reset",
                        json={"email": "a@x.com", "code": wrong, "new_password": "x"})
        assert r.status_code == 400
    limiter.reset()
    r = client.post("/api/v1/auth/password/reset",
                    json={"email": "a@x.com", "code": code, "new_password": "x"})
    assert r.status_code == 400  # right code, but too late


def test_reset_rejects_expired_codes(db, mails):
    db.add_user(1, "a@x.com")
    client.post("/api/v1/auth/password/forgot", json={"email": "a@x.com"})
    code = _code_from(mails[0][2])
    next(iter(db.resets.values()))["expires_at"] = int(time.time()) - 1
    r = client.post("/api/v1/auth/password/reset",
                    json={"email": "a@x.com", "code": code, "new_password": "x"})
    assert r.status_code == 400


def test_a_new_code_replaces_the_old_one(db, mails):
    db.add_user(1, "a@x.com")
    client.post("/api/v1/auth/password/forgot", json={"email": "a@x.com"})
    first = _code_from(mails[0][2])
    client.post("/api/v1/auth/password/forgot", json={"email": "a@x.com"})
    second = _code_from(mails[1][2])
    if first != second:
        r = client.post("/api/v1/auth/password/reset",
                        json={"email": "a@x.com", "code": first, "new_password": "x"})
        assert r.status_code == 400
    r = client.post("/api/v1/auth/password/reset",
                    json={"email": "a@x.com", "code": second, "new_password": "x"})
    assert r.status_code == 200


def test_reset_for_unknown_email_is_the_same_error(db):
    r = client.post("/api/v1/auth/password/reset",
                    json={"email": "nobody@x.com", "code": "ABCDEFGH", "new_password": "x"})
    assert r.status_code == 400
    assert r.json()["detail"] == "Invalid or expired code"


# --- wrapped key ---------------------------------------------------------------

def test_put_and_get_key(db, as_user):
    user = db.add_user(1, "a@x.com", key_reset_at=5)
    as_user(user)
    r = client.put("/api/v1/auth/key", json={"wrapped_key": "W2", "recovery_wrapped_key": "R2"})
    assert r.status_code == 200
    assert r.json()["key_status"] == "wrapped"
    r = client.get("/api/v1/auth/key")
    assert r.json()["recovery_wrapped_key"] == "R2"
    assert r.json()["has_recovery_code"] is True

    # Fields left out are kept; "" removes the recovery code.
    client.put("/api/v1/auth/key", json={"recovery_wrapped_key": ""})
    assert db.users[1]["wrapped_key"] == "W2"
    assert db.users[1]["recovery_wrapped_key"] is None


def test_put_key_rejects_junk(db, as_user):
    as_user(db.add_user(1, "a@x.com"))
    assert client.put("/api/v1/auth/key", json={"wrapped_key": "x" * 600}).status_code == 400
    assert client.put("/api/v1/auth/key", json={"wrapped_key": ""}).status_code == 400


def test_reset_vault_only_when_the_key_is_missing(db, as_user, tmp_path):
    user = db.add_user(1, "a@x.com", wrapped_key="W")
    as_user(user)
    assert client.post("/api/v1/auth/key/reset-vault").status_code == 409

    db.users[1].update(wrapped_key=None, key_reset_at=5, recovery_wrapped_key="R")
    os.makedirs(tmp_path / "1" / "saves")
    (tmp_path / "1" / "saves" / "a.sav").write_bytes(b"x")
    (tmp_path / "2").mkdir()
    r = client.post("/api/v1/auth/key/reset-vault")
    assert r.status_code == 200
    assert r.json()["key_status"] == "derived"
    assert db.deleted_files_for == [1]
    assert not (tmp_path / "1").exists()
    assert (tmp_path / "2").exists()
    assert db.users[1]["recovery_wrapped_key"] is None


# --- key transfer --------------------------------------------------------------

def test_key_transfer_relay(db, as_user):
    user = db.add_user(1, "a@x.com")
    as_user(user)
    r = client.post("/api/v1/auth/key-transfer", json={"public_key": "PUBN", "device_name": "Deck"})
    assert r.status_code == 200
    tid = r.json()["id"]
    assert r.json()["answered"] is False

    pending = client.get("/api/v1/auth/key-transfer").json()
    assert pending["id"] == tid and pending["public_key"] == "PUBN" and pending["device_name"] == "Deck"

    r = client.post(f"/api/v1/auth/key-transfer/{tid}/answer", json={"public_key": "PUBO", "payload": "CT"})
    assert r.status_code == 200
    # Answered once only.
    r = client.post(f"/api/v1/auth/key-transfer/{tid}/answer", json={"public_key": "X", "payload": "Y"})
    assert r.status_code == 409
    # No longer offered to devices that have the key.
    assert client.get("/api/v1/auth/key-transfer").status_code == 404

    got = client.get(f"/api/v1/auth/key-transfer/{tid}").json()
    assert got["answered"] and got["responder_public_key"] == "PUBO" and got["payload"] == "CT"

    client.delete(f"/api/v1/auth/key-transfer/{tid}")
    assert client.get(f"/api/v1/auth/key-transfer/{tid}").status_code == 404


def test_key_transfer_is_per_user(db, as_user):
    as_user(db.add_user(1, "a@x.com"))
    tid = client.post("/api/v1/auth/key-transfer", json={"public_key": "PUBN"}).json()["id"]
    as_user(db.add_user(2, "b@x.com"))
    assert client.get("/api/v1/auth/key-transfer").status_code == 404
    assert client.get(f"/api/v1/auth/key-transfer/{tid}").status_code == 404
    r = client.post(f"/api/v1/auth/key-transfer/{tid}/answer", json={"public_key": "P", "payload": "C"})
    assert r.status_code == 409


def test_key_transfer_expires(db, as_user):
    as_user(db.add_user(1, "a@x.com"))
    tid = client.post("/api/v1/auth/key-transfer", json={"public_key": "PUBN"}).json()["id"]
    db.transfers[tid]["expires_at"] = int(time.time()) - 1
    assert client.get("/api/v1/auth/key-transfer").status_code == 404
    r = client.post(f"/api/v1/auth/key-transfer/{tid}/answer", json={"public_key": "P", "payload": "C"})
    assert r.status_code == 409


def test_old_recovery_routes_are_gone():
    assert client.post("/api/v1/auth/recovery/payload", json={"email": "a@x.com"}).status_code == 404
