import time
import logging
from psycopg2.extras import RealDictCursor, Json
from cachetools import TTLCache

from threading import Lock

logger = logging.getLogger("VaultSync")
file_metadata_cache = TTLCache(maxsize=10000, ttl=300)
_cache_lock = Lock()

def get_user_by_email(conn, email: str):
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    cursor.execute("SELECT * FROM users WHERE email = %s", (email,))
    return cursor.fetchone()

def create_user(conn, email: str, password_hash: str, username: str, salt: str):
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO users (email, password_hash, username, salt, created_at) VALUES (%s, %s, %s, %s, %s) RETURNING id", 
        (email, password_hash, username, salt, int(time.time()))
    )
    return cursor.fetchone()[0]

def set_legacy_client_seen(conn, user_id: int, when_ms: int):
    """A client without block-format-2 support synced at `when_ms`."""
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE users SET legacy_client_seen_at = GREATEST(COALESCE(legacy_client_seen_at, 0), %s) WHERE id = %s",
        (when_ms, user_id),
    )

def update_user_recovery(conn, user_id: int, recovery_payload: str, recovery_salt: str):
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE users SET recovery_payload = %s, recovery_salt = %s WHERE id = %s", 
        (recovery_payload, recovery_salt, user_id)
    )

def get_recovery_info(conn, email: str):
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    cursor.execute(
        "SELECT recovery_payload, recovery_salt FROM users WHERE email = %s", 
        (email,)
    )
    return cursor.fetchone()

def list_user_files(conn, user_id: int, prefix: str = None, limit: int = 200, after: str = None):
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    params = [user_id]
    conditions = ["user_id = %s"]

    if prefix:
        # Match on a path *segment*, not on raw characters. `path ILIKE 'wii%'`
        # also returns the whole `wiiu/` namespace, so the Wii system was handed
        # a Cemu backup, wrote it into Dolphin's folder as `title/wiiu/...` and
        # failed the download on a size that belonged to a different row.
        # `_` and `%` are LIKE wildcards and do occur in real save paths
        # (e.g. `Total_converted.ps2`), so escape them too.
        base = prefix.rstrip("/")
        escaped = base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append("(path = %s OR path ILIKE %s)")
        params.extend([base, f"{escaped}/%"])

    if after:
        conditions.append("path > %s")
        params.append(after)

    query = (
        f"SELECT path, hash, size, updated_at, device_name FROM files"
        f" WHERE {' AND '.join(conditions)}"
        f" ORDER BY path LIMIT %s"
    )
    params.append(limit + 1)  # fetch one extra to determine if there's a next page
    cursor.execute(query, params)
    rows = cursor.fetchall()
    
    next_cursor = None
    if len(rows) > limit:
        next_cursor = rows[limit - 1]['path']
        rows = rows[:limit]
        
    return rows, next_cursor

def get_file_metadata(conn, user_id: int, path: str):
    """Hash, size, updated_at and device_name for a file, or None.

    A cache hit carries no `blocks`: the cache holds metadata without the
    block manifest to save memory. Callers that need the manifest must use
    get_file_metadata_with_blocks().
    """
    cache_key = f"{user_id}:{path}"
    with _cache_lock:
        if cache_key in file_metadata_cache:
            return dict(file_metadata_cache[cache_key])

    return get_file_metadata_with_blocks(conn, user_id, path)

def get_file_metadata_with_blocks(conn, user_id: int, path: str):
    """Like get_file_metadata, but always read from the DB so `blocks` is present.

    Reading through the cache handed /blocks/check and /files/manifest an empty
    manifest for any file read in the last five minutes (the upload of that
    same file reads it), so every block was reported missing and delta uploads
    of files over 1 MB re-sent the whole file.
    """
    cache_key = f"{user_id}:{path}"
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    cursor.execute(
        "SELECT hash, size, updated_at, device_name, blocks FROM files WHERE user_id = %s AND path = %s",
        (user_id, path)
    )
    result = cursor.fetchone()
    if result:
        # Cache a copy WITHOUT blocks
        metadata_only = dict(result)
        metadata_only.pop('blocks', None)
        with _cache_lock:
            file_metadata_cache[cache_key] = metadata_only
    return result

def upsert_file_metadata(conn, user_id: int, path: str, hash: str, size: int, updated_at: int, device_name: str, blocks: list):
    with _cache_lock:
        file_metadata_cache.pop(f"{user_id}:{path}", None)
    cursor = conn.cursor()
    cursor.execute(
        '''INSERT INTO files (user_id, path, hash, size, updated_at, device_name, blocks)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT(user_id, path) DO UPDATE SET
           hash=EXCLUDED.hash, size=EXCLUDED.size, updated_at=EXCLUDED.updated_at,
           device_name=EXCLUDED.device_name, blocks=EXCLUDED.blocks''',
        (user_id, path, hash, size, updated_at, device_name, Json(blocks))
    )

def update_file_sync(conn, user_id: int, path: str, hash: str, size: int, updated_at: int, blocks: list):
    with _cache_lock:
        file_metadata_cache.pop(f"{user_id}:{path}", None)
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE files SET hash=%s, size=%s, updated_at=%s, blocks=%s WHERE user_id=%s AND path=%s",
        (hash, size, updated_at, Json(blocks), user_id, path)
    )

def update_file_romm_id(conn, user_id: int, path: str, romm_id: int):
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE files SET romm_id = %s WHERE user_id = %s AND path = %s",
        (romm_id, user_id, path)
    )

def set_file_romm_pushed_at(conn, user_id: int, path: str, pushed_at: int):
    """RomM's own updated_at for the save this server just pushed (epoch ms)."""
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE files SET romm_pushed_at = %s WHERE user_id = %s AND path = %s",
        (pushed_at, user_id, path)
    )

def get_files_with_romm_id(conn, user_id: int = None):
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    if user_id is not None:
        cursor.execute("SELECT user_id, path, romm_id, updated_at, romm_pushed_at FROM files WHERE romm_id IS NOT NULL AND user_id = %s", (user_id,))
    else:
        cursor.execute("SELECT user_id, path, romm_id, updated_at, romm_pushed_at FROM files WHERE romm_id IS NOT NULL")
    return cursor.fetchall()

def delete_file_metadata(conn, user_id: int, path: str):
    with _cache_lock:
        file_metadata_cache.pop(f"{user_id}:{path}", None)
    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM files WHERE user_id = %s AND path = %s", 
        (user_id, path)
    )

def create_refresh_token(conn, user_id: int, token: str, expires_at: int):
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO refresh_tokens (user_id, token, expires_at, created_at) VALUES (%s, %s, %s, %s)",
        (user_id, token, expires_at, int(time.time()))
    )

def get_refresh_token(conn, token: str):
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    cursor.execute(
        "SELECT * FROM refresh_tokens WHERE token = %s AND revoked = FALSE",
        (token,)
    )
    return cursor.fetchone()

def revoke_refresh_token(conn, token: str):
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE refresh_tokens SET revoked = TRUE WHERE token = %s",
        (token,)
    )

def revoke_all_user_refresh_tokens(conn, user_id: int):
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE refresh_tokens SET revoked = TRUE WHERE user_id = %s",
        (user_id,)
    )

def update_user_romm_creds(conn, user_id: int, romm_url: str, romm_api_key: str):
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE users SET romm_url = %s, romm_api_key = %s WHERE id = %s",
        (romm_url, romm_api_key, user_id)
    )

def get_user_romm_device(conn, user_id: int):
    """Returns (device_id, client_version) tuple, or (None, None) if unregistered."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT romm_device_id, romm_device_client_version FROM users WHERE id = %s",
        (user_id,)
    )
    row = cursor.fetchone()
    if not row:
        return (None, None)
    if isinstance(row, dict):
        return (row.get("romm_device_id"), row.get("romm_device_client_version"))
    return (row[0], row[1])

def set_user_romm_device(conn, user_id: int, device_id: str, client_version: str):
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE users SET romm_device_id = %s, romm_device_client_version = %s WHERE id = %s",
        (device_id, client_version, user_id)
    )

def sync_user_romm_library(conn, user_id: int, games_list: list):
    """Replaces the user's cached RomM library with a fresh list."""
    cursor = conn.cursor()
    cursor.execute("DELETE FROM romm_games WHERE user_id = %s", (user_id,))
    
    if not games_list:
        return
        
    from psycopg2.extras import execute_values
    query = """
        INSERT INTO romm_games (user_id, romm_id, name, fs_name, platform_slug)
        VALUES %s
    """
    
    # We use a set to avoid duplicate (user_id, romm_id) pairs if RomM API returns dupes
    seen_ids = set()
    data = []
    
    for g in games_list:
        romm_id = g.get('id')
        if not romm_id or romm_id in seen_ids:
            continue
            
        seen_ids.add(romm_id)
        name = g.get('name', '')
        fs_name = g.get('fs_name', '')
        platform = g.get('platform', {})
        platform_slug = platform.get('slug', '') if platform else ''
        
        data.append((user_id, romm_id, name, fs_name, platform_slug))
        
    execute_values(cursor, query, data)

def find_romm_game_for_user(conn, user_id: int, target_id: str, target_name: str, platform_slug: str = None):
    """Searches the RomM library for a match."""
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    
    query = "SELECT romm_id, name, platform_slug FROM romm_games WHERE user_id = %s AND (name ILIKE %s OR fs_name ILIKE %s)"

    def _cross_platform_warn(res, reason):
        if platform_slug and res.get('platform_slug') and res['platform_slug'] != platform_slug:
            logger.warning(
                f"RomM match crossed platform for user {user_id}: "
                f"{reason} matched '{res['name']}' on {res['platform_slug']} "
                f"(expected {platform_slug})"
            )

    # 1. Exact ID Match (for Switch, GC, PSP)
    if target_id:
        params = [user_id, f'%{target_id}%', f'%{target_id}%']

        if platform_slug:
            cursor.execute(query + " AND platform_slug = %s LIMIT 1", tuple(params + [platform_slug]))
            res = cursor.fetchone()
            if res: return res['romm_id']

        cursor.execute(query + " LIMIT 1", tuple(params))
        res = cursor.fetchone()
        if res:
            _cross_platform_warn(res, f"id={target_id}")
            return res['romm_id']

    # 2. Fuzzy Name Match
    if target_name:
        clean_target = target_name.lower().strip()
        params = [user_id, f'%{clean_target}%', f'%{clean_target}%']

        if platform_slug:
            cursor.execute(query + " AND platform_slug = %s LIMIT 1", tuple(params + [platform_slug]))
            res = cursor.fetchone()
            if res: return res['romm_id']

        # Fallback: search across all platforms if platform-specific failed or wasn't provided
        # (Handles cases like GBA games being played on a GameCube emulator)
        cursor.execute(query + " LIMIT 1", tuple(params))
        res = cursor.fetchone()
        if res:
            _cross_platform_warn(res, f"name='{clean_target}'")
            return res['romm_id']

    return None
