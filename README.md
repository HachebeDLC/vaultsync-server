# VaultSync Server

RAM-safe, bit-perfect backend for the VaultSync synchronization platform.

## Features
- **FastAPI Core:** High-performance async Python backend.
- **Zero-Copy Patching:** Uses `f.seek()` for direct binary block updates, keeping memory usage near-constant.
- **PostgreSQL Meta-Sync:** Reliable file tracking and block manifest management.
- **Streaming Restoration:** Native `FileResponse` support for high-speed save downloads.
- **Cloudflare Compatible:** Plain HTTP on one port, ready to sit behind a reverse proxy or Cloudflare Tunnel.

## Setup
VaultSync is designed to run in Docker for maximum reliability.

```bash
cp .env.example .env   # fill in VAULTSYNC_SECRET, DB_PASS, POSTGRES_PASSWORD
mkdir -p assets && cp -n app/assets/master_title_db.json assets/   # host copy the weekly job updates
docker compose up --build -d
```

The server listens on port 8000 inside the container, and `docker-compose.yaml`
publishes it on host port **5436** (`http://<host>:5436`). That is the address
to enter in the app, or to point a reverse proxy at. Change the `5436:8000`
mapping to use another host port.

`assets/master_title_db.json` is bind-mounted over the copy in the image so the
weekly Ofelia job (`app/update_master_db.py`) can refresh it. It must exist
before the first `up`: if it is missing, Docker creates a directory at that path
instead. The running server loads title DBs at startup, so restart the
`vaultsync` service to pick up a refreshed file.

## Security
VaultSync is a Zero-Knowledge system. The server stores hardware-encrypted fragments (`AES-256-CBC`) and has no access to your local Master Key.

**Exception:** if the optional RomM integration is enabled, the server temporarily
decrypts saves in order to push them to RomM. The app shows a disclosure dialog
before letting users enable it.

### RomM URLs set by clients
Clients can send their own RomM URL (`x-romm-url`), and the server then calls it
on its own. The server refuses URLs that are not http/https, carry credentials,
or resolve to its own host (loopback), link-local addresses (cloud metadata),
or unspecified, multicast or reserved ranges, and it checks every request
again, redirects included. LAN and public addresses are accepted, since RomM
usually runs on the same network.

Set `ROMM_ALLOWED_HOSTS` (comma-separated) to accept only the listed hosts,
whatever they resolve to. That is also how to allow a RomM on `localhost`, and
the only protection against DNS rebinding. The host of `ROMM_URL` is always
allowed.

### Block formats and the switch to authenticated encryption
Clients encrypt every block before it leaves the device. Format 1 (`NEOSYNC`,
AES-256-CBC) has no integrity check; format 2 (`NEOSYN2`, AES-256-GCM, with the
block's position authenticated) detects any change to a block, a block moved
to another position, and a wrong key. Both keep the convergent IV/nonce that
delta sync relies on. See `app/services/block_crypto.py`.

The server reads both, and tells clients which one to write
(`GET /api/v1/crypto`). Clients that read format 2 send `x-vaultsync-crypto: 1,2`
on every request; a request without it means an older client is still in use,
and format 2 is only written once no such request has come in for
`CRYPTO_V2_GRACE_DAYS` (default 14) for that user. For existing users that
period starts when this version is deployed. Each file moves to format 2 at
its next upload (a full upload, once); older versions stay readable. An old
client that turns up afterwards switches the user back to format 1 for new
uploads and fails, with an error, on files already in format 2 until it is
updated. `CRYPTO_V2=off` keeps everyone on format 1.

Every finalize also checks that the blob is complete and in one format, and
refuses it (restoring the previous version) otherwise.

### Forgotten passwords and the master key
Saves are encrypted with a master key the server never sees. The server keeps
only copies of it that the clients encrypted (wrapped) with a key derived from
the password, and optionally with a recovery code the user wrote down.

A forgotten password is reset with a code sent by e-mail
(`POST /api/v1/auth/password/forgot`, then `/password/reset`). That gives the
account back but not the key, so after signing in with the new password the
app gets the key:
- from another device that is still signed in: the new device shows a code,
  the user types it on the other one, and the key is sent encrypted to the new
  device (the server only relays it and never sees the code);
- or from the recovery code, if one was set up;
- or, if neither is possible, by emptying the account and starting over.

A reset does not sign other devices out, because they are needed for the
transfer. Older apps derive the key from the password, which is wrong after a
reset, so the server refuses their login on accounts that were reset (HTTP
426, "update the app"). Accounts that never reset keep working with them.

E-mail needs SMTP settings (see `.env.example`); without them the forgot
endpoint answers 503 and only the other ways remain.

### Rate limiting behind a reverse proxy
Login, register, and password reset endpoints are rate-limited with `slowapi`, keyed on
the client IP (`get_remote_address`). If you run VaultSync behind a reverse proxy
or Cloudflare, the server sees the proxy's IP for every request, so **all clients
share one rate-limit bucket**. Configure your proxy to forward the real client IP
and enforce per-client limits at the proxy layer (e.g. nginx `limit_req`,
Cloudflare rate-limiting rules), or run uvicorn with `--proxy-headers` and a
trusted `--forwarded-allow-ips` so `X-Forwarded-For` is honored.

## Tests
Unit and offline-integration tests live in `tests/`:

```bash
python -m pytest          # uses pytest.ini (testpaths=tests, asyncio auto)
./run_romm_pull_tests.sh  # just the RomM pull layers
```

`tests/test_api_endpoints.py`, `tests/test_refresh_tokens.py` and
`tests/test_sse_broadcast.py` expect a **running server** (see `TEST_BASE_URL`);
`tests/test_db_schema.py` expects a reachable Postgres. CI
(`.github/workflows/server-tests.yml`) runs everything except the
live-server tests, with Postgres and Redis as services.

## Verification
Use the archived `attic/verify_sync.py` script to verify bit-perfect integrity from your PC:
```bash
python3 attic/verify_sync.py <BASE_URL> <EMAIL> <PASSWORD> <REMOTE_PATH>
```

One-off diagnostic and migration scripts live in [`attic/`](attic/README.md).
