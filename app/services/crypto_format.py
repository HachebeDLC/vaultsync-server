"""Which block format clients should write: when format 2 switches on by itself.

A client that can read format 2 says so on every request with the header
`x-vaultsync-crypto: 1,2`. A client from before format 2 sends no such header
and cannot read format-2 blobs (it refuses them with an error, it does not
corrupt anything), so format 2 must not be written while one may still sync.

The server keeps, per user, when it last saw a request without the header
(`users.legacy_client_seen_at`, in ms). Clients ask GET /api/v1/crypto which
format to write, and the answer is 2 once no such request has come in for
CRYPTO_V2_GRACE_DAYS (default 14). If an old client turns up again later, the
answer goes back to 1: new uploads are readable by it again, but files already
written in format 2 stay that way until it is updated.

Existing users start with the timestamp set to the moment of the migration,
so the switch happens no sooner than the grace period after this server
version is deployed. CRYPTO_V2=off keeps everyone on format 1.
"""
import os
import time
from typing import Mapping, Optional

CAPABILITY_HEADER = "x-vaultsync-crypto"
# Write at most once an hour per user, not on every request.
LEGACY_NOTE_INTERVAL_MS = 60 * 60 * 1000


def now_ms() -> int:
    return int(time.time() * 1000)


def grace_ms() -> int:
    try:
        days = float(os.environ.get("CRYPTO_V2_GRACE_DAYS", "14"))
    except ValueError:
        days = 14.0
    return int(max(days, 0) * 24 * 60 * 60 * 1000)


def v2_enabled() -> bool:
    return os.environ.get("CRYPTO_V2", "auto").strip().lower() != "off"


def client_reads_v2(headers: Mapping[str, str]) -> bool:
    raw = headers.get(CAPABILITY_HEADER) or ""
    return "2" in {part.strip() for part in raw.split(",")}


def should_note_legacy(user: Mapping, now: int) -> bool:
    seen = user.get("legacy_client_seen_at") or 0
    return now - seen >= LEGACY_NOTE_INTERVAL_MS


def v2_from(user: Mapping) -> Optional[int]:
    """When format 2 switches on for this user (ms), or None if it is off."""
    if not v2_enabled():
        return None
    seen = user.get("legacy_client_seen_at")
    return (seen or 0) + grace_ms()


def write_format_for(user: Mapping, now: Optional[int] = None) -> int:
    start = v2_from(user)
    if start is None:
        return 1
    return 2 if (now if now is not None else now_ms()) >= start else 1
