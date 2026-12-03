import logging
import asyncio
from fastapi import Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from psycopg2.extras import RealDictCursor
from cachetools import TTLCache
from .config import SECRET_KEY, ALGORITHM
from .database import get_db
from .services.crypto_format import client_reads_v2, now_ms, should_note_legacy
from . import crud

logger = logging.getLogger("VaultSync")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")

# Priority 3: Cache user records to reduce DB pressure
user_cache = TTLCache(maxsize=100, ttl=300)
_user_cache_lock = asyncio.Lock()

async def invalidate_cached_user(user_id) -> None:
    """Drops a user's cached row so the next request reads it from the DB.
    Call after changing a column that request handlers read from current_user."""
    async with _user_cache_lock:
        user_cache.pop(str(user_id), None)

async def _note_client(request: Request, user) -> None:
    """Records a request from a client that cannot read block format 2 (no
    capability header), which holds back format 2 for this user. See
    services/crypto_format.py. Best effort: a DB error must not fail the request."""
    if client_reads_v2(request.headers):
        return
    now = now_ms()
    if not should_note_legacy(user, now):
        return
    user["legacy_client_seen_at"] = now  # the cached row too

    def _write():
        with get_db() as conn:
            crud.set_legacy_client_seen(conn, user["id"], now)
            conn.commit()

    try:
        await asyncio.to_thread(_write)
    except Exception as e:
        logger.warning(f"Could not record a legacy client for user {user.get('id')}: {e}")


async def get_current_user(request: Request, token: str = Depends(oauth2_scheme)):
    """Validates the JWT token and returns the current user from the database."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = payload.get("sub")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token: missing subject")

        # Check cache first
        async with _user_cache_lock:
            cached = user_cache.get(user_id)
        if cached is not None:
            await _note_client(request, cached)
            return cached

        # Use asyncio.to_thread for synchronous DB driver to avoid blocking the event loop
        def fetch_user():
            with get_db() as conn:
                cursor = conn.cursor(cursor_factory=RealDictCursor)
                cursor.execute("SELECT * FROM users WHERE id = %s", (user_id,))
                return cursor.fetchone()

        user = await asyncio.to_thread(fetch_user)

        if user is None:
            raise HTTPException(status_code=401, detail="User not found")

        async with _user_cache_lock:
            user_cache[user_id] = user
        await _note_client(request, user)
        return user
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Auth DB error: {e}")
        raise HTTPException(status_code=503, detail="Authentication service unavailable")
