import os
import logging
import asyncio
import re
import aiofiles
import hashlib
import shutil
import tempfile
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Request, Response, BackgroundTasks, Header
from fastapi.responses import FileResponse, StreamingResponse

from ..config import STORAGE_DIR, get_block_size, get_encrypted_block_size, get_encrypted_file_size, romm_emulator_for
from ..services.event_notifier import event_notifier
from ..database import get_db
from ..models import FileRequest, RestoreRequest, BlockCheckRequest, BlockDownloadRequest, FinalizeRequest, RomMSyncRequest, RomMPullRequest
from ..dependencies import get_current_user, invalidate_cached_user


from ..services.reassembly_service import reassembly_service
from ..services.romm_client import (
    romm_client,
    get_romm_client,
    RommNotFound,
    RommUpstreamError,
    RommUnavailable,
)
from ..services.romm_url_guard import check_url, RommUrlRejected
from ..services.title_db_service import title_db
from ..services.auto_sync_romm import latest_romm_save_ms
from ..utils import is_safe_path, calculate_file_hash_and_blocks, blob_format, find_bad_block
from ..services.version_manager import version_manager
from .. import crud

logger = logging.getLogger("VaultSync")
router = APIRouter(prefix="/api/v1")

# Global lock for RomM API rate limiting (one push at a time to avoid flooding).
romm_push_lock = asyncio.Lock()

# Tracks fire-and-forget tasks to prevent GC from collecting them mid-flight.
_background_fire_tasks: set[asyncio.Task] = set()

def _fire_and_forget(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_fire_tasks.add(task)
    task.add_done_callback(_background_fire_tasks.discard)
    return task

# Per-file upload locks keyed by (user_id, path).
# Prevents two concurrent finalize_upload calls for the same file from
# racing on truncate → upsert → complete_upload.
_upload_locks: dict[tuple, asyncio.Lock] = {}
_upload_locks_mutex = asyncio.Lock()

async def _get_upload_lock(user_id: int, path: str) -> asyncio.Lock:
    key = (user_id, path)
    async with _upload_locks_mutex:
        if key not in _upload_locks:
            _upload_locks[key] = asyncio.Lock()
        return _upload_locks[key]

async def _release_upload_lock(user_id: int, path: str) -> None:
    key = (user_id, path)
    async with _upload_locks_mutex:
        lock = _upload_locks.get(key)
        if lock and not lock.locked():
            _upload_locks.pop(key, None)

@router.get("/files")
def list_files(prefix: Optional[str] = None, limit: int = 200, after: Optional[str] = None, current_user = Depends(get_current_user)):
    """
    Returns a paginated list of files synced by the current user, optionally filtered by path prefix.
    Pass the returned next_cursor as the 'after' param to fetch the next page.
    """
    limit = min(limit, 1000)
    with get_db() as conn:
        files, next_cursor = crud.list_user_files(conn, current_user['id'], prefix=prefix, limit=limit, after=after)
        return {"files": files, "next_cursor": next_cursor}

def _format_headers(fmt: int) -> dict:
    """`x-vaultsync-encrypted` for every client, and `x-vaultsync-format` (1 or
    2) for those that read format 2: the block size of the stream depends on it."""
    headers = {"x-vaultsync-encrypted": str(bool(fmt)).lower()}
    if fmt:
        headers["x-vaultsync-format"] = str(fmt)
    return headers

@router.post("/download")
def download_file(body: FileRequest, current_user = Depends(get_current_user)):
    """
    Downloads a full file from the server.
    """
    if not is_safe_path(current_user['id'], body.filename):
        raise HTTPException(status_code=403)
        
    safe_path = os.path.abspath(os.path.join(STORAGE_DIR, str(current_user['id']), body.filename.lstrip("/\\")))
    if not os.path.exists(safe_path):
        raise HTTPException(status_code=404)
        
    fmt = blob_format(safe_path)
    return FileResponse(
        safe_path, 
        media_type="application/octet-stream",
        headers=_format_headers(fmt),
    )

@router.get("/files/manifest")
def get_file_manifest(path: str, current_user = Depends(get_current_user)):
    """
    Returns the block manifest (list of SHA-256 hashes) for a specific file.
    """
    if not is_safe_path(current_user['id'], path):
        raise HTTPException(status_code=403)
    with get_db() as conn:
        metadata = crud.get_file_metadata_with_blocks(conn, current_user['id'], path)
        if not metadata:
            raise HTTPException(status_code=404)
        return {"path": path, "blocks": metadata.get('blocks') or []}

@router.post("/blocks/check")
async def check_blocks(body: BlockCheckRequest, current_user = Depends(get_current_user)):
    """
    Given a list of block hashes, returns the indices that are missing or different on the server.
    """
    user_id = current_user['id']

    def _get_metadata():
        with get_db() as conn:
            return crud.get_file_metadata_with_blocks(conn, user_id, body.path)

    metadata = await asyncio.to_thread(_get_metadata)
    if not metadata:
        return {"missing": list(range(len(body.blocks)))}

    # Hashes of one format never describe blocks of the other, and patching
    # blocks of one format into a blob of the other leaves it unreadable: a
    # client switching formats has to upload every block.
    if is_safe_path(user_id, body.path):
        safe_path = os.path.abspath(os.path.join(STORAGE_DIR, str(user_id), body.path.lstrip("/\\")))
        stored_fmt = await asyncio.to_thread(blob_format, safe_path)
        if stored_fmt and stored_fmt != body.format:
            return {"missing": list(range(len(body.blocks)))}

    server_blocks = metadata.get('blocks') or []
    missing = [i for i, h in enumerate(body.blocks) if i >= len(server_blocks) or server_blocks[i] != h]
    return {"missing": missing}

@router.post("/blocks/download")
async def download_blocks(body: BlockDownloadRequest, current_user = Depends(get_current_user)):
    """
    Downloads specific encrypted blocks for a file.
    Used for resuming or delta-downloading.
    """
    if not is_safe_path(current_user['id'], body.path):
        raise HTTPException(status_code=403)
        
    safe_path = os.path.abspath(os.path.join(STORAGE_DIR, str(current_user['id']), body.path.lstrip("/\\")))
    if not os.path.exists(safe_path):
        raise HTTPException(status_code=404)

    def _get_file_size():
        with get_db() as conn:
            m = crud.get_file_metadata(conn, current_user['id'], body.path)
            return m['size'] if m else os.path.getsize(safe_path)

    file_size = await asyncio.to_thread(_get_file_size)
    
    # Block size follows the blob's format
    fmt = blob_format(safe_path)
    enc_block_size = get_encrypted_block_size(file_size, fmt) if fmt else get_block_size(file_size)

    async def iter_blocks():
        if not body.indices:
            return

        # Group contiguous indices
        sorted_indices = sorted(body.indices)
        groups = []
        if not sorted_indices: return
        
        current_group = [sorted_indices[0]]

        for i in range(1, len(sorted_indices)):
            if sorted_indices[i] == current_group[-1] + 1:
                current_group.append(sorted_indices[i])
            else:
                groups.append(current_group)
                current_group = [sorted_indices[i]]
        if current_group:
            groups.append(current_group)

        async with aiofiles.open(safe_path, "rb") as f:
            for group in groups:
                start_offset = group[0] * enc_block_size
                read_size = len(group) * enc_block_size
                
                await f.seek(start_offset)
                
                # Stream the merged group in chunks to avoid blowing up memory if the group is huge
                bytes_left = read_size
                chunk_size = 1024 * 1024 * 4  # 4MB max per yield
                while bytes_left > 0:
                    chunk = await f.read(min(chunk_size, bytes_left))
                    if not chunk:
                        break
                    yield chunk
                    bytes_left -= len(chunk)
                    
    return StreamingResponse(
        iter_blocks(), 
        media_type="application/octet-stream",
        headers=_format_headers(fmt),
    )

@router.post("/upload")
async def upload_fragment(request: Request, background_tasks: BackgroundTasks, current_user = Depends(get_current_user)):
    """
    Uploads a file fragment at a specific offset. Used for both full uploads and delta patching.
    Requires 'x-vaultsync-path' and 'x-vaultsync-offset' headers.
    """
    headers = request.headers
    import urllib.parse
    raw_path = headers.get("x-vaultsync-path")
    path = urllib.parse.unquote(raw_path) if raw_path else None
    try:
        offset = int(headers.get("x-vaultsync-offset") or 0)
        if offset < 0:
            raise ValueError("negative offset")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid x-vaultsync-offset header")
    if not path or not is_safe_path(current_user['id'], path):
        raise HTTPException(status_code=403)
        
    user_id = current_user['id']
    safe_path = os.path.abspath(os.path.join(STORAGE_DIR, str(user_id), path.lstrip("/\\")))
    os.makedirs(os.path.dirname(safe_path), exist_ok=True)

    bytes_written = 0
    hasher = hashlib.sha256()

    # Pre-create or open existing file
    if not os.path.exists(safe_path):
        # Using synchronous open for initial creation is fine as it's a one-off
        with open(safe_path, "wb") as f:
            pass
    else:
        # Syncthing-style: snapshot existing file before first fragment overwrites it.
        def _get_meta():
            with get_db() as conn:
                return crud.get_file_metadata(conn, user_id, path)
        existing_meta = await asyncio.to_thread(_get_meta)
        if existing_meta:
            version_manager.begin_upload(user_id, path, existing_meta.get('device_name', 'unknown'))
            
    async with aiofiles.open(safe_path, "r+b") as f:
        await f.seek(offset)
        async for chunk in request.stream():
            await f.write(chunk)
            hasher.update(chunk)
            bytes_written += len(chunk)
            
    return {"message": "Fragment uploaded", "bytes": bytes_written, "sha256": hasher.hexdigest()}

@router.post("/upload/finalize")
async def finalize_upload(request: Request, body: FinalizeRequest, background_tasks: BackgroundTasks, current_user = Depends(get_current_user)):
    """
    Finalizes a file upload. Avoids reading the whole file if smart delta hashing can be used.
    """
    import urllib.parse
    body.path = urllib.parse.unquote(body.path)
    
    user_id = current_user['id']
    if not is_safe_path(user_id, body.path):
        raise HTTPException(status_code=403)
        
    safe_path = os.path.abspath(os.path.join(STORAGE_DIR, str(user_id), body.path.lstrip("/\\")))
    if not os.path.exists(safe_path):
        raise HTTPException(status_code=404)

    actual_hash = body.hash

    file_lock = await _get_upload_lock(user_id, body.path)
    try:
        async with file_lock:
            # --- Guard: never let an empty upload silently erase existing content ---
            # A finalize claiming size 0 (or backed by a literally-0-byte on-disk
            # fragment) over a path that already has non-empty metadata matches
            # the suspected production failure: a client whose SAF scan reports 0
            # bytes for a file that has content (production holds 18 zero-byte
            # saves with no prior versions). New files with no prior metadata are
            # NOT blocked here — legitimately empty saves exist and must still be
            # accepted the first time.
            def _get_existing_meta():
                with get_db() as conn:
                    return crud.get_file_metadata(conn, user_id, body.path)
            existing_meta = await asyncio.to_thread(_get_existing_meta)
            existing_size = (existing_meta.get('size') or 0) if existing_meta else 0
            is_incoming_empty = (body.size == 0) or (os.path.getsize(safe_path) == 0)

            if existing_meta and existing_size > 0 and is_incoming_empty:
                logger.warning(
                    f"⚠️ FINALIZE: Refusing empty upload for {body.path} "
                    f"(existing size={existing_size} bytes, incoming size={body.size}) — "
                    f"refusing to replace it with an empty file"
                )

                # upload_fragment() opens the blob "r+b" (no truncate-on-open) and
                # only overwrites the byte ranges it actually receives, so a
                # genuinely-empty stream leaves the existing blob untouched — EXCEPT
                # the client always encrypts at least one block even for a 0-byte
                # plaintext (see UploadManager.processUploadBlocks's `if (fileSize ==
                # 0L) 1 else ...`), so an empty upload still writes one block's worth
                # of ciphertext at offset 0. That can already have clobbered the start
                # of the real blob by the time we get here. version_manager.begin_upload
                # snapshots the pre-upload file before the first fragment write, so
                # restore that snapshot now to undo any partial damage.
                def _restore_snapshot():
                    versions = version_manager.list_versions(user_id, body.path)
                    if not versions:
                        return None
                    newest = versions[0]['version_id']
                    version_manager.restore_version(user_id, body.path, newest)
                    return newest
                restored = await asyncio.to_thread(_restore_snapshot)
                if restored:
                    logger.warning(f"⚠️ FINALIZE: Restored {body.path} from snapshot {restored} to undo any partial overwrite")

                # Clear the upload-in-progress marker so the next real overwrite of
                # this file still produces a fresh snapshot.
                version_manager.complete_upload(user_id, body.path)
                raise HTTPException(
                    status_code=409,
                    detail=f"Refusing to replace existing {existing_size}-byte file with an empty upload",
                )
            # -------------------------------------------------------------------------

            size = body.size or os.path.getsize(safe_path)

            # --- CRITICAL FIX: TRUNCATE PHYSICAL FILE ---
            # Prevents "ghost data" if the file has shrunk. The size must be
            # exact: PKCS7 pads the last block by 1-16 bytes, not always 16.
            fmt = blob_format(safe_path)
            expected_enc_size = get_encrypted_file_size(size, fmt) if fmt else size

            real_fs_size = os.path.getsize(safe_path)
            if real_fs_size > expected_enc_size:
                logger.info(f"✂️ TRUNCATING: {body.path} from {real_fs_size} to {expected_enc_size}")
                with open(safe_path, "a") as f:
                    f.truncate(expected_enc_size)
            # --------------------------------------------

            # --- Refuse a blob that mixes formats or misses blocks ---
            problem = await asyncio.to_thread(find_bad_block, safe_path, size, fmt)
            if problem:
                logger.error(f"❌ FINALIZE: Refusing {body.path}: {problem}")

                def _undo():
                    versions = version_manager.list_versions(user_id, body.path) if existing_meta else []
                    if versions:
                        version_manager.restore_version(user_id, body.path, versions[0]['version_id'])
                        return versions[0]['version_id']
                    if not existing_meta and os.path.exists(safe_path):
                        os.remove(safe_path)
                    return None
                restored = await asyncio.to_thread(_undo)
                if restored:
                    logger.warning(f"⚠️ FINALIZE: Restored {body.path} from snapshot {restored}")
                version_manager.complete_upload(user_id, body.path)
                raise HTTPException(status_code=409, detail=f"Upload rejected: {problem}")
            # ---------------------------------------------------------

            # Always recalculate block hashes from the file on disk; reusing the previous
            # manifest would corrupt delta-sync if uploaded over a metadata cache miss.
            # Only after the truncate above: hashed before it, a file that shrank
            # kept its stale tail in the manifest (a wrong last block, extra
            # blocks, and the old file's block size once it dropped below 10 MB).
            _, block_hashes = await calculate_file_hash_and_blocks(safe_path, size)

            def _upsert():
                with get_db() as conn:
                    crud.upsert_file_metadata(
                        conn, user_id, body.path, actual_hash,
                        size, body.updated_at,
                        body.device_name, block_hashes
                    )
                    conn.commit()

            await asyncio.to_thread(_upsert)

            # Clear the upload-in-progress marker so the next overwrite of this file
            # will produce a fresh snapshot.
            version_manager.complete_upload(user_id, body.path)
    finally:
        # Evict the lock entry so _upload_locks doesn't grow unboundedly. In a
        # `finally` so the 409 guard above (and any other early exit) can't leak
        # an entry in _upload_locks forever.
        await _release_upload_lock(user_id, body.path)

    # Extract system_id directly from the path structure
    system_id = body.path.split('/')[0] if '/' in body.path else 'unknown'

    # Broadcast event to all listening clients
    _fire_and_forget(event_notifier.broadcast_to_user(user_id, {
        "path": body.path,
        "system_id": system_id,
        "size": size,
        "updated_at": body.updated_at,
        "hash": actual_hash,
        "origin_device": body.device_name
    }))
    
    # Optional: Trigger RomM sync if key provided in header
    romm_key = request.headers.get("x-vaultsync-romm-key")
    romm_url_header = request.headers.get("x-romm-url")
    romm_api_key_header = request.headers.get("x-romm-api-key")

    if romm_url_header and romm_api_key_header:
        # Update user's RomM credentials in DB
        def _update_creds():
            # The server calls this URL on its own from now on, so refuse one
            # pointing at itself, cloud metadata or another blocked address
            # (see services/romm_url_guard.py). The upload itself still succeeds.
            try:
                check_url(romm_url_header)
            except RommUrlRejected as e:
                logger.warning(f"RomM credentials for user {user_id} not saved: {e}")
                return False
            with get_db() as conn:
                from psycopg2.extras import RealDictCursor
                cursor = conn.cursor(cursor_factory=RealDictCursor)
                cursor.execute("SELECT romm_url, romm_api_key FROM users WHERE id = %s", (user_id,))
                row = cursor.fetchone()
                # Compare the URL too: with the key alone, pointing the app at a
                # new RomM that shares the old key was never saved.
                if (
                    not row
                    or row.get('romm_api_key') != romm_api_key_header
                    or row.get('romm_url') != romm_url_header
                ):
                    crud.update_user_romm_creds(conn, user_id, romm_url_header, romm_api_key_header)
                    conn.commit()
                    return True
                return False

        creds_changed = await asyncio.to_thread(_update_creds)
        if creds_changed:
            logger.info(f"RomM credentials updated for user {user_id}. Queueing full library sync.")
            # get_current_user caches the user row for five minutes, and
            # romm_sync / romm_pull read the RomM credentials from it, so for
            # that long they kept using the old RomM, starting with the sync
            # this same request triggers below.
            await invalidate_cached_user(user_id)
            current_user = {**current_user, 'romm_url': romm_url_header, 'romm_api_key': romm_api_key_header}
            
            async def _pull_library():
                try:
                    client = get_romm_client(romm_url_header, romm_api_key_header)
                    all_games = await client.fetch_entire_library()
                    logger.info(f"RomM Sync: Downloaded {len(all_games)} games for user {user_id}.")
                    
                    def _save_lib():
                        with get_db() as conn:
                            crud.sync_user_romm_library(conn, user_id, all_games)
                            conn.commit()
                            
                    await asyncio.to_thread(_save_lib)
                    logger.info(f"RomM Sync: Successfully populated local library cache for user {user_id}.")
                except Exception as e:
                    logger.error(f"RomM Sync: Failed to pull library for user {user_id}: {str(e)}")
            
            background_tasks.add_task(_pull_library)

    if romm_key:
        logger.info(f"Triggering automatic RomM sync for {body.path}")
        try:
            await romm_sync(RomMSyncRequest(path=body.path, key=romm_key), background_tasks, current_user)
        except Exception as e:
            logger.error(f"Automatic RomM sync failed for {body.path}: {e}")

    return {"message": "Finalized"}




@router.post("/romm/sync")
async def romm_sync(body: RomMSyncRequest, background_tasks: BackgroundTasks, current_user = Depends(get_current_user)):
    """
    Manually triggers a reassembly and RomM push for a file.
    """
    import urllib.parse
    body.path = urllib.parse.unquote(body.path)
    
    user_id = current_user['id']
    if not is_safe_path(user_id, body.path):
        raise HTTPException(status_code=403)
        
    safe_path = os.path.abspath(os.path.join(STORAGE_DIR, str(user_id), body.path.lstrip("/\\")))
    if not os.path.exists(safe_path):
        raise HTTPException(status_code=404)

    def _get_metadata():
        with get_db() as conn:
            return crud.get_file_metadata(conn, user_id, body.path)
            
    metadata = await asyncio.to_thread(_get_metadata)
    if not metadata:
        raise HTTPException(status_code=404)

    # Decode key (assumed base64 from client)
    # Decode key (assumed base64Url from client)
    import base64
    try:
        # Handle missing padding
        key_b64 = body.key
        missing_padding = len(key_b64) % 4
        if missing_padding:
            key_b64 += '=' * (4 - missing_padding)
        raw_key = base64.urlsafe_b64decode(key_b64)
    except Exception as e:
        logger.error(f"Base64 decode failed: {str(e)}")
        raise HTTPException(status_code=400, detail="Invalid key format (base64Url expected)")
        
    raw_key = raw_key[:32]
    if len(raw_key) != 32:
        raise HTTPException(status_code=400, detail="Invalid key length (32 bytes expected for AES-256)")

    # Resolve RomM Client (use user specific if available)
    target_client = romm_client
    if current_user.get('romm_url') and current_user.get('romm_api_key'):
        target_client = get_romm_client(current_user['romm_url'], current_user['romm_api_key'])
        logger.info(f"Using user-specific RomM instance: {current_user['romm_url']}")

    # Run reassembly in background to avoid blocking
    temp_reassembly_dir = os.path.join(STORAGE_DIR, "temp_reassembly", str(user_id))
    os.makedirs(temp_reassembly_dir, exist_ok=True)

    # Each task decrypts into its own directory. Reassembly runs outside
    # romm_push_lock, and many saves share a basename (switch/<id>/system.sav,
    # ps2/<card>/<game>/data0.bin): with one shared output path, a second sync
    # overwrote the first one's plaintext before it was pushed, so one game's
    # save went up under another game's RomM entry, and whichever task finished
    # first deleted the file the other was still using. The basename is kept
    # because RomM stores the upload under it.
    task_dir = tempfile.mkdtemp(dir=temp_reassembly_dir)
    out_name = os.path.basename(body.path)
    output_path = os.path.join(task_dir, out_name)

    async def _do_sync():
        try:
            # 1. Reassemble locally (can be parallel)
            await asyncio.to_thread(
                reassembly_service.reassemble_file, 
                safe_path, output_path, raw_key, metadata['size']
            )
            
            # 2. Sequential execution block for RomM operations
            async with romm_push_lock:
                # A. Safety Bypass for PS2 Memory Card Blobs and System Files
                if body.path.lower().endswith('.ps2') or '_pcsx2_' in body.path:
                    logger.info(f"Skipping RomM push for PS2 system file ({body.path}). Cannot link system files or blobs to single RomM entries.")
                    return

                # B. Local RomM Match
                
                parts = body.path.split("/")
                platform = parts[0].lower()
                
                platform_map = {
                    'switch': 'switch', 'eden': 'switch',
                    'gc': 'gamecube', 'dolphin': 'gamecube', 'wii': 'wii',
                    'psp': 'psp', 'ppsspp': 'psp',
                    'ps2': 'ps2', 'pcsx2': 'ps2', 'aethersx2': 'ps2',
                    'nethersx2': 'ps2', 'aethersx2-turnip': 'ps2',
                    'nethersx2-turnip': 'ps2',
                    'xyz.aethersx2.android': 'ps2', 'xyz.nethersx2.android': 'ps2',
                    'xyz.aethersx2.custom': 'ps2', 'xyz.aethersx2.tturnip': 'ps2',
                    '3ds': '3ds', 'citra': '3ds', 'azahar': '3ds',
                    'gba': 'gba', 'snes': 'snes', 'n64': 'n64', 'nds': 'nds',
                    'gb': 'gb', 'gbc': 'gbc', 'nes': 'nes', 'megadrive': 'megadrive'
                }
                
                romm_platform = platform_map.get(platform)
                target_id = None
                target_name = parts[-1]
                
                # Smart Path Parsing
                filename = parts[-1]
                
                if platform in ('switch', 'eden') and len(parts) >= 3:
                    # switch/01007300020FA000/system.sav -> ID is 01007300020FA000
                    # check if parts[1] is a 16-char hex
                    if len(parts[1]) == 16:
                        target_id = parts[1].upper()
                elif platform in ('psp', 'ppsspp') and len(parts) >= 3 and parts[1].upper() == 'SAVEDATA':
                    target_id = parts[2].upper()
                elif platform == '3ds' and len(parts) >= 3 and parts[1].lower() == 'saves':
                    target_id = parts[2].upper()
                elif platform in ('gc', 'dolphin', 'wii') and len(parts) >= 2:
                    # If it's a native GameCube/Wii save, it's usually at the root or ends in .gci
                    if filename.lower().endswith('.gci'):
                        target_id = filename.split('.')[0].upper()
                    elif len(parts) == 2 and not filename.lower().endswith('.srm'):
                        target_id = filename.split('.')[0].upper()
                elif platform in (
                    'ps2', 'pcsx2', 'aethersx2', 'nethersx2',
                    'aethersx2-turnip', 'nethersx2-turnip',
                    'xyz.aethersx2.android', 'xyz.nethersx2.android',
                    'xyz.aethersx2.custom', 'xyz.aethersx2.tturnip',
                ):
                    if filename.lower().endswith(('.ps2', '.psu')):
                        target_name = os.path.splitext(filename)[0]
                    elif '.ps2/' in body.path.lower():
                        # Folder card file: e.g. ps2/Total.ps2/BASCUS-97399GodOfWar/data0.bin
                        # Search for game ID in the folder name
                        for i, part in enumerate(parts):
                            if part.lower().endswith('.ps2'):
                                if i + 1 < len(parts):
                                    game_folder = parts[i+1]
                                    # Game folder is usually something like BASCUS-97399GodOfWar
                                    # We want SCUS-97399
                                    match = re.search(r'([A-Z]{4}-\d{5})', game_folder.upper())
                                    if match:
                                        target_id = match.group(1)
                                    else:
                                        # Fallback to the folder name if no GameID pattern found
                                        target_name = game_folder
                                break
                elif platform in ('gba', 'snes', 'n64', 'nds', 'gb', 'gbc', 'nes', 'megadrive', 'genesis', 'ps1', 'psx'):
                    # Typically RetroArch stores saves as game_name.srm or game_name.state
                    if filename.lower().endswith('.srm') or filename.lower().endswith('.state') or filename.lower().endswith('.sav'):
                        target_name = os.path.splitext(filename)[0]
                
                # If target_id was accidentally set to a folder name like "GBA", unset it
                if target_id and target_id in ('GBA', 'SNES', 'NES', 'N64', 'NDS', 'SAVES', 'STATES'):
                    target_id = None

                translated_name = None
                if target_id:
                    translated_name = title_db.translate(target_id)

                if translated_name:
                    target_name = translated_name

                clean_target = os.path.splitext(target_name)[0]
                clean_target = re.sub(r'^\d+\.\s*', '', clean_target).lower().strip()

                def _local_match():
                    with get_db() as conn:
                        found_id = crud.find_romm_game_for_user(conn, user_id, target_id, clean_target, romm_platform)
                        if not found_id:
                            cursor = conn.cursor()
                            cursor.execute("SELECT COUNT(*) FROM romm_games WHERE user_id = %s", (user_id,))
                            count = cursor.fetchone()[0]
                            if count == 0:
                                return "NEEDS_SYNC"
                        return found_id
                
                rom_id = await asyncio.to_thread(_local_match)
                
                if rom_id == "NEEDS_SYNC":
                    logger.info(f"RomM Cache is empty for user {user_id}. Fetching full library...")
                    all_games = await target_client.fetch_entire_library()
                    logger.info(f"RomM Sync: Downloaded {len(all_games)} games.")
                    def _save_lib():
                        with get_db() as conn:
                            crud.sync_user_romm_library(conn, user_id, all_games)
                            conn.commit()
                            return crud.find_romm_game_for_user(conn, user_id, target_id, clean_target, romm_platform)
                    rom_id = await asyncio.to_thread(_save_lib)
                    
                if not rom_id:
                    logger.warning(f"Could not find RomM match for {body.path} in local cache. Skipping.")
                    return

                # B. Push raw file to RomM
                emulator = romm_emulator_for(platform)

                device_id = None
                try:
                    with get_db() as conn:
                        device_id = await target_client.ensure_device_registered(conn, user_id)
                except Exception as e:
                    logger.warning(f"RomM device registration skipped: {e}")

                is_state = output_path.lower().endswith(('.state', '.auto', '.manual'))
                if is_state:
                    success = await target_client.upload_state(rom_id, output_path, emulator, device_id=device_id)
                else:
                    success = await target_client.upload_save(
                        rom_id, output_path, emulator,
                        device_id=device_id, overwrite=True,
                    )
                if success:
                    logger.info(f"Successfully synced {body.path} to RomM ID {rom_id}")
                    # RomM's own timestamp for what we just pushed, read back the
                    # way the auto-sync reads it, so the auto-sync can tell our
                    # push apart from a genuinely newer save (no clock skew).
                    pushed_at = None
                    if not is_state:
                        try:
                            pushed_at = await latest_romm_save_ms(target_client, rom_id)
                        except Exception as e:
                            logger.warning(f"Could not read back RomM save time for {body.path}: {e}")
                    def _update_file():
                        with get_db() as conn:
                            crud.update_file_romm_id(conn, user_id, body.path, rom_id)
                            if pushed_at is not None:
                                crud.set_file_romm_pushed_at(conn, user_id, body.path, pushed_at)
                            conn.commit()
                    await asyncio.to_thread(_update_file)
                
                # C. Mandatory cool-down before releasing lock to next task
                await asyncio.sleep(1.5)
            
        except Exception as e:
            logger.error(f"RomM Sync failed for {body.path}: {str(e)}")
        finally:
            shutil.rmtree(task_dir, ignore_errors=True)

    background_tasks.add_task(_do_sync)
    return {"message": "RomM sync task queued"}

@router.delete("/files")
async def delete_file(body: FileRequest, current_user = Depends(get_current_user)):
    """
    Deletes a file and its metadata. A historical version is created before deletion.
    """
    path = body.filename
    if not is_safe_path(current_user['id'], path):
        raise HTTPException(status_code=403)

    user_id = current_user['id']
    safe_path = os.path.abspath(os.path.join(STORAGE_DIR, str(user_id), path.lstrip("/\\")))

    def _delete():
        # Version the file BEFORE removing it — BackgroundTasks would run after
        # the response is sent, by which point os.remove() has already deleted
        # the source file and create_version() would be a silent no-op.
        with get_db() as conn:
            metadata = crud.get_file_metadata(conn, user_id, path)
            if metadata and os.path.exists(safe_path):
                version_manager.create_version(user_id, path, metadata['device_name'])
            crud.delete_file_metadata(conn, user_id, path)
            conn.commit()

        if os.path.exists(safe_path):
            os.remove(safe_path)

    await asyncio.to_thread(_delete)

    return {"message": "Deleted"}

@router.get("/versions")
def list_versions(path: str, current_user = Depends(get_current_user)):
    """
    Lists all available historical versions for a specific file path.
    """
    if not is_safe_path(current_user['id'], path):
        raise HTTPException(status_code=403, detail="Forbidden: Path traversal detected")
    versions = version_manager.list_versions(current_user['id'], path)
    return {"path": path, "versions": versions}

@router.post("/versions/restore")
async def restore_version(body: RestoreRequest, current_user = Depends(get_current_user)):
    """
    Restores a specific version of a file.
    """
    user_id = current_user['id']
    if not is_safe_path(user_id, body.path):
        raise HTTPException(status_code=403)
    
    try:
        await asyncio.to_thread(version_manager.restore_version, user_id, body.path, body.version_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Version not found")
        
    def _get_meta():
        with get_db() as conn:
            return crud.get_file_metadata(conn, user_id, body.path)
    
    meta = await asyncio.to_thread(_get_meta)
    if meta:
        system_id = body.path.split('/')[0] if '/' in body.path else 'unknown'
        _fire_and_forget(event_notifier.broadcast_to_user(user_id, {
            "path": body.path,
            "system_id": system_id,
            "size": meta['size'],
            "updated_at": meta['updated_at'],
            "hash": meta['hash'],
            "origin_device": "VersionRestore"
        }))
        
    return {"message": "Restored"}

@router.get("/conflicts")
def list_conflicts(current_user = Depends(get_current_user)):
    """
    Lists all active sync conflicts for the user.
    """
    # Stub: Conflicts are currently handled via the .sync-conflict- suffix 
    # in the file list. This endpoint can be used for a centralized UI later.
    return {"conflicts": []}

@router.post("/romm/pull")
async def romm_pull(body: RomMPullRequest, current_user = Depends(get_current_user)):
    """
    Pulls a save from RomM and streams the plaintext bytes to the caller.

    The client is responsible for encrypting the bytes with its zero-knowledge key
    and re-uploading via `/upload` + `/upload/finalize`. The server does not write
    to the encrypted vault during a pull — preserving the ZK guarantee.

    RomM metadata is returned in response headers:
      x-romm-save-id, x-romm-rom-id, x-romm-file-name, x-romm-size,
      x-romm-updated-at, x-romm-emulator, x-romm-sha256
    (`x-romm-file-name` is URL-encoded.)
    """
    import urllib.parse
    user_id = current_user['id']

    target_client = romm_client
    if current_user.get('romm_url') and current_user.get('romm_api_key'):
        target_client = get_romm_client(current_user['romm_url'], current_user['romm_api_key'])

    # Resolve device_id in a short-lived DB transaction so the connection is
    # returned to the pool before the potentially long RomM download begins.
    device_id = None
    try:
        with get_db() as conn:
            device_id = await target_client.ensure_device_registered(conn, user_id)
    except Exception as e:
        logger.warning(f"RomM device registration skipped for pull: {e}")

    try:
        tmp_path, meta = await target_client.pull_save_from_romm(body.rom_id, device_id=device_id)
    except RommNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RommUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    except RommUpstreamError as e:
        raise HTTPException(status_code=502, detail=str(e))

    # Hash the temp file up front so we can emit x-romm-sha256 before the body.
    hasher = hashlib.sha256()
    try:
        with open(tmp_path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                hasher.update(chunk)
    except Exception:
        try: os.remove(tmp_path)
        except OSError: pass
        raise
    sha256_hex = hasher.hexdigest()

    async def _stream():
        try:
            async with aiofiles.open(tmp_path, "rb") as f:
                while True:
                    chunk = await f.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try: os.remove(tmp_path)
            except OSError: pass

    headers = {
        "x-romm-save-id": str(meta["save_id"]),
        "x-romm-rom-id": str(meta["romm_id"]),
        "x-romm-file-name": urllib.parse.quote(meta.get("file_name") or ""),
        "x-romm-size": str(meta.get("size") or 0),
        "x-romm-sha256": sha256_hex,
    }
    if meta.get("updated_at"):
        headers["x-romm-updated-at"] = str(meta["updated_at"])
    if meta.get("emulator"):
        headers["x-romm-emulator"] = str(meta["emulator"])

    return StreamingResponse(
        _stream(),
        media_type="application/octet-stream",
        headers=headers,
    )
