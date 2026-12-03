"""RomM's file_name in pull_save_from_romm.

It went into the temp file's name and the download URL unchanged. A "/" (or
"..") made mkstemp target a directory that does not exist, failing the pull,
and changed the URL path.
"""
import os
import tempfile
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.romm_client import RomMClient


@pytest.mark.parametrize("file_name, url_tail, suffix", [
    ("saves/../../evil.srm", "saves%2F..%2F..%2Fevil.srm", "_evil.srm"),
    ("Zelda: A Link.srm", "Zelda%3A%20A%20Link.srm", "_Zelda__A_Link.srm"),
    ("plain.sav", "plain.sav", "_plain.sav"),
])
async def test_pull_handles_any_romm_file_name(file_name, url_tail, suffix):
    client = RomMClient("http://192.168.1.10:8080", "key")
    client.ensure_device_registered = AsyncMock(return_value=None)

    list_resp = MagicMock(status_code=200)
    list_resp.json = lambda: [{"id": 7, "file_name": file_name, "updated_at": "2026-04-17"}]
    urls = []

    @asynccontextmanager
    async def stream(method, url, **_kw):
        urls.append(url)
        resp = MagicMock(status_code=200)

        async def aiter_bytes(chunk_size=65536):
            yield b"SAVE"

        resp.aiter_bytes = aiter_bytes
        yield resp

    with patch("app.services.romm_client.httpx.AsyncClient") as mock_cls:
        inst = mock_cls.return_value
        inst.is_closed = False
        inst.get = AsyncMock(return_value=list_resp)
        inst.stream.side_effect = lambda *a, **kw: stream(*a, **kw)
        tmp_path, meta = await client.pull_save_from_romm(1)

    try:
        assert os.path.dirname(tmp_path) == tempfile.gettempdir()
        assert os.path.basename(tmp_path).endswith(suffix)
        assert open(tmp_path, "rb").read() == b"SAVE"
        assert urls[0] == f"http://192.168.1.10:8080/api/saves/7/content/{url_tail}"
        assert meta["file_name"] == file_name
    finally:
        os.remove(tmp_path)
