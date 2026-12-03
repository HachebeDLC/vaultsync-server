import os
import hashlib
import aiofiles
from typing import List, Optional
from .config import STORAGE_DIR, get_encrypted_block_size, get_block_size, get_encrypted_file_size
from .services.block_crypto import format_of, MAGIC_V1, MAGIC_V2

def blob_format(file_path: str) -> int:
    """Block format of a stored blob: 0 plaintext, 1 NEOSYNC (CBC), 2 NEOSYN2 (GCM)."""
    try:
        with open(file_path, "rb") as f:
            return format_of(f.read(7))
    except FileNotFoundError:
        return 0


async def calculate_file_hash_and_blocks(file_path: str, plaintext_size: Optional[int] = None) -> tuple[str, List[str]]:
    """Single-pass: calculates the full SHA-256 hash and block hashes.

    The block size follows the *plaintext* size, as the clients pick it. Pass
    `plaintext_size` for an encrypted file: its on-disk size is larger, and a
    save just under BLOCK_THRESHOLD in plaintext is over it once encrypted, so
    sizing blocks from the disk split it in 1 MB blocks while the client uses
    256 KB ones and no block hash ever matched.
    """
    full_sha256 = hashlib.sha256()
    block_hashes = []
    if not os.path.exists(file_path):
        return "", []
    
    file_size = plaintext_size if plaintext_size is not None else os.path.getsize(file_path)
    
    # Encrypted (format 1 or 2, by the magic at offset 0) or plaintext.
    fmt = blob_format(file_path)
    chunk_size = get_encrypted_block_size(file_size, fmt) if fmt else get_block_size(file_size)
    
    async with aiofiles.open(file_path, "rb") as file:
        while True:
            chunk = await file.read(chunk_size)
            if not chunk:
                break
            full_sha256.update(chunk)
            block_hashes.append(hashlib.sha256(chunk).hexdigest())
    first_digest = full_sha256.digest()
    return hashlib.sha256(first_digest).hexdigest(), block_hashes

def find_bad_block(file_path: str, plaintext_size: int, fmt: int) -> Optional[str]:
    """Checks that a finalized encrypted blob is whole and in one format.

    Every block must start with the magic of `fmt` (the format block 0 is in)
    and the blob must be exactly as long as `plaintext_size` implies. Returns
    None when it is, else what is wrong.

    Blocks are written in place, at offsets the client computes from its own
    block format, so a delta upload of format-2 blocks into a format-1 blob (or
    the other way round) would leave a blob that no client can read. Nothing
    should produce one (/blocks/check reports every block as missing when the
    formats differ), but the finalize is the last point where the server can
    still refuse it and put the previous version back.
    """
    if fmt not in (1, 2) or plaintext_size <= 0:
        return None
    magic = MAGIC_V2 if fmt == 2 else MAGIC_V1
    expected = get_encrypted_file_size(plaintext_size, fmt)
    actual = os.path.getsize(file_path)
    if actual != expected:
        return f"blob is {actual} bytes, expected {expected} for format {fmt}"
    enc_block = get_encrypted_block_size(plaintext_size, fmt)
    with open(file_path, "rb") as f:
        for index, offset in enumerate(range(0, expected, enc_block)):
            f.seek(offset)
            if f.read(7) != magic:
                return f"block {index} is not a format {fmt} block"
    return None


def is_safe_path(user_id: int, path: str) -> bool:
    """
    Prevents directory traversal attacks by verifying the path is within the user's root directory.
    Uses realpath() instead of abspath() to resolve symlinks before comparison.
    """
    user_root = os.path.realpath(os.path.join(STORAGE_DIR, str(user_id)))
    requested_path = os.path.realpath(os.path.join(user_root, path.lstrip("/\\")))
    return os.path.commonpath([user_root, requested_path]) == user_root
