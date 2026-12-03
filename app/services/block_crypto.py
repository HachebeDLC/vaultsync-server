"""VaultSync block formats, as the clients write them.

Format 1 (`NEOSYNC`): magic(7) + IV(16) + AES-256-CBC/PKCS7 ciphertext.
    IV = MD5(plaintext). No authentication: a flipped or swapped block
    decrypts to garbage (or, by luck, to valid padding) without an error.

Format 2 (`NEOSYN2`): magic(7) + nonce(12) + AES-256-GCM ciphertext + tag(16).
    Exactly 35 bytes larger than the plaintext block, with no padding.
    - Two keys are derived from the 32-byte master key, so the GCM key is
      never used for anything else:
          K_enc   = HMAC-SHA256(master, "vaultsync/v2/enc")
          K_nonce = HMAC-SHA256(master, "vaultsync/v2/nonce")
    - The nonce is convergent, like format 1's IV, so the same block at the
      same position always encrypts to the same bytes and delta sync still
      works: nonce = HMAC-SHA256(K_nonce, index_be64 || plaintext)[:12].
      The index is in it because GCM must never see one nonce with two
      different inputs: the same plaintext at two positions has two AADs.
    - AAD = magic || index_be64, so a block moved to another position (or
      reordered by the server) fails authentication.

Every client (Dart, Kotlin, the Decky bridge) implements the same thing; the
vectors in tests/vectors/block_v2.json pin them to this module.
"""
import hashlib
import hmac
from typing import Optional

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC_V1 = b"NEOSYNC"
MAGIC_V2 = b"NEOSYN2"
FORMAT_PLAIN = 0
FORMAT_V1 = 1
FORMAT_V2 = 2
SUPPORTED_FORMATS = (FORMAT_V1, FORMAT_V2)

NONCE_SIZE = 12
TAG_SIZE = 16
OVERHEAD_V2 = len(MAGIC_V2) + NONCE_SIZE + TAG_SIZE  # 35


def format_of(head: bytes) -> int:
    """Block format from the first bytes of a blob or block."""
    if head[:7] == MAGIC_V2:
        return FORMAT_V2
    if head[:7] == MAGIC_V1:
        return FORMAT_V1
    return FORMAT_PLAIN


def derive_v2_keys(master_key: bytes) -> tuple[bytes, bytes]:
    key = master_key[:32]
    enc = hmac.new(key, b"vaultsync/v2/enc", hashlib.sha256).digest()
    nonce = hmac.new(key, b"vaultsync/v2/nonce", hashlib.sha256).digest()
    return enc, nonce


def _index_bytes(index: int) -> bytes:
    return int(index).to_bytes(8, "big")


def encrypt_block_v2(plaintext: bytes, master_key: bytes, index: int) -> bytes:
    k_enc, k_nonce = derive_v2_keys(master_key)
    idx = _index_bytes(index)
    nonce = hmac.new(k_nonce, idx + plaintext, hashlib.sha256).digest()[:NONCE_SIZE]
    return MAGIC_V2 + nonce + AESGCM(k_enc).encrypt(nonce, plaintext, MAGIC_V2 + idx)


def decrypt_block_v2(block: bytes, master_key: bytes, index: int) -> bytes:
    if len(block) < OVERHEAD_V2 or block[:7] != MAGIC_V2:
        raise ValueError("Not a format 2 block")
    k_enc, _ = derive_v2_keys(master_key)
    nonce = block[7:7 + NONCE_SIZE]
    # Raises cryptography.exceptions.InvalidTag on any change to the block,
    # its position, or the key.
    return AESGCM(k_enc).decrypt(nonce, block[7 + NONCE_SIZE:], MAGIC_V2 + _index_bytes(index))


def encrypt_block_v1(plaintext: bytes, master_key: bytes) -> bytes:
    iv = hashlib.md5(plaintext).digest()
    padder = padding.PKCS7(128).padder()
    data = padder.update(plaintext) + padder.finalize()
    enc = Cipher(algorithms.AES(master_key[:32]), modes.CBC(iv), backend=default_backend()).encryptor()
    return MAGIC_V1 + iv + enc.update(data) + enc.finalize()


def decrypt_block_v1(block: bytes, master_key: bytes) -> bytes:
    if len(block) < 7 + 16 + 16 or block[:7] != MAGIC_V1:
        raise ValueError("Not a format 1 block")
    iv = block[7:23]
    dec = Cipher(algorithms.AES(master_key[:32]), modes.CBC(iv), backend=default_backend()).decryptor()
    padded = dec.update(block[23:]) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def decrypt_block(block: bytes, master_key: bytes, index: int, fmt: Optional[int] = None) -> bytes:
    fmt = fmt if fmt is not None else format_of(block)
    if fmt == FORMAT_V2:
        return decrypt_block_v2(block, master_key, index)
    if fmt == FORMAT_V1:
        return decrypt_block_v1(block, master_key)
    raise ValueError("Block has no VaultSync header")
