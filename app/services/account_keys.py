"""How a user's master key is kept, and how it survives a forgotten password.

The server never sees the master key K. What it stores:

- `users.wrapped_key`: K encrypted (AES-GCM) by the client with a key derived
  from the password, so a new device can log in and unwrap it.
- `users.recovery_wrapped_key` (optional): K encrypted with a key derived from
  a random recovery code the user wrote down. Only handed to a logged-in user.
- `users.key_reset_at`: set when the password was reset by e-mail.

Before wrapping existed, K was PBKDF2(password, salt). Accounts that have
never reset their password still have K == PBKDF2(password, salt), so old
clients keep working for them. After a reset that is no longer true: the new
password does not lead to K, and the old wrapped key is useless (it was
wrapped with the old password), so the server drops it. The user's other
devices still hold K and can hand it over (key transfer), or the recovery
code unwraps it.

key_status, as login returns it:
    "wrapped"  -> unwrap `wrapped_key` with the password.
    "derived"  -> K = PBKDF2(password, salt); the client should upload a
                  wrapped copy.
    "missing"  -> the password was reset and no device has re-wrapped K yet:
                  get it from another device or the recovery code.

An old client does not know any of this: after a reset it would derive the
wrong key and encrypt new saves with it. Login refuses such clients for
accounts with key_reset_at set; they recognise themselves by the
`kw` (key wrapping) entry in the x-vaultsync-crypto header.
"""
import hashlib
import hmac
import secrets
import time
from typing import Mapping

from .crypto_format import CAPABILITY_HEADER

KEY_WRAP_CAPABILITY = "kw"

RESET_CODE_TTL_S = 15 * 60
RESET_CODE_MAX_ATTEMPTS = 5
# No 0/O/1/I/L: the code is read from an e-mail and typed by hand.
_RESET_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
RESET_CODE_LENGTH = 8

TRANSFER_TTL_S = 10 * 60

# Wrapped keys are short base64 strings; anything much longer is not one.
MAX_WRAPPED_KEY_LEN = 512
MAX_PUBLIC_KEY_LEN = 256
MAX_TRANSFER_PAYLOAD_LEN = 512


def client_wraps_keys(headers: Mapping[str, str]) -> bool:
    raw = headers.get(CAPABILITY_HEADER) or ""
    return KEY_WRAP_CAPABILITY in {part.strip() for part in raw.split(",")}


def key_status(user: Mapping) -> str:
    if user.get("wrapped_key"):
        return "wrapped"
    if user.get("key_reset_at"):
        return "missing"
    return "derived"


def key_fields(user: Mapping) -> dict:
    """The key part of the login/register response's `user` object."""
    return {
        "key_status": key_status(user),
        "wrapped_key": user.get("wrapped_key"),
        "has_recovery_code": bool(user.get("recovery_wrapped_key")),
    }


def new_reset_code() -> str:
    return "".join(secrets.choice(_RESET_ALPHABET) for _ in range(RESET_CODE_LENGTH))


def normalize_reset_code(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch.isalnum())


def hash_reset_code(code: str) -> str:
    return hashlib.sha256(normalize_reset_code(code).encode()).hexdigest()


def reset_code_matches(code: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_reset_code(code), stored_hash or "")


def now_s() -> int:
    return int(time.time())
