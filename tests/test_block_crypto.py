import base64
import hashlib
import json
import os

import pytest
from cryptography.exceptions import InvalidTag

from app.services import block_crypto as bc

VECTORS = json.load(open(os.path.join(os.path.dirname(__file__), "vectors", "block_v2.json")))
KEY = base64.urlsafe_b64decode(VECTORS["master_key_base64url"])


def pt(n):
    return bytes((i * 7 + 3) & 0xFF for i in range(n))


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: f"{c['plaintext_len']}@{c['index']}")
def test_vectors(case):
    block = bc.encrypt_block_v2(pt(case["plaintext_len"]), KEY, case["index"])
    assert len(block) == case["block_len"] == case["plaintext_len"] + bc.OVERHEAD_V2
    assert hashlib.sha256(block).hexdigest() == case["block_sha256"]
    if "block_hex" in case:
        assert block.hex() == case["block_hex"]
    assert bc.decrypt_block(block, KEY, case["index"]) == pt(case["plaintext_len"])


def test_derived_keys_match_vectors():
    enc, nonce = bc.derive_v2_keys(KEY)
    assert enc.hex() == VECTORS["enc_key_hex"]
    assert nonce.hex() == VECTORS["nonce_key_hex"]


def test_convergent_per_position():
    data = os.urandom(5000)
    assert bc.encrypt_block_v2(data, KEY, 4) == bc.encrypt_block_v2(data, KEY, 4)
    # Same plaintext at another position: another nonce, never a reused one.
    assert bc.encrypt_block_v2(data, KEY, 4)[7:19] != bc.encrypt_block_v2(data, KEY, 5)[7:19]


def test_tampering_is_detected():
    block = bytearray(bc.encrypt_block_v2(b"save data" * 100, KEY, 0))
    block[50] ^= 1
    with pytest.raises(InvalidTag):
        bc.decrypt_block(bytes(block), KEY, 0)


def test_moved_block_is_detected():
    block = bc.encrypt_block_v2(b"block three", KEY, 3)
    with pytest.raises(InvalidTag):
        bc.decrypt_block(block, KEY, 2)


def test_wrong_key_is_detected():
    block = bc.encrypt_block_v2(b"x" * 64, KEY, 0)
    with pytest.raises(InvalidTag):
        bc.decrypt_block(block, bytes(32), 0)


def test_v1_still_decrypts():
    data = os.urandom(1000)
    block = bc.encrypt_block_v1(data, KEY)
    assert bc.format_of(block) == bc.FORMAT_V1
    assert bc.decrypt_block(block, KEY, 9) == data


def test_format_of():
    assert bc.format_of(b"NEOSYN2xxxx") == bc.FORMAT_V2
    assert bc.format_of(b"NEOSYNCxxxx") == bc.FORMAT_V1
    assert bc.format_of(b"PK\x03\x04") == bc.FORMAT_PLAIN
