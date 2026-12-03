"""Device names in version filenames.

The device name is free text from the client and went into the version
filename unchanged: a "/" (e.g. "Deck / OLED") made the copy fail, so that
upload left no version to restore, and a "~" shifted the fields that
list_versions splits on.
"""
import pytest

from app.services.version_manager import version_manager

REL = "gba/game.srm"


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(version_manager, "storage_root", str(tmp_path))
    target = tmp_path / "1" / REL
    target.parent.mkdir(parents=True)
    target.write_bytes(b"save")
    return tmp_path


@pytest.mark.parametrize("device, shown", [
    ("Deck / OLED", "Deck _ OLED"),
    ("A~B", "A_B"),
    ("../../etc", ".._.._etc"),
    ("Pixel 8 Pro", "Pixel 8 Pro"),
    ("Móvil de Ana", "Móvil de Ana"),
    ("", "unknown"),
    (None, "unknown"),
])
def test_any_device_name_still_produces_a_restorable_version(storage, device, shown):
    version_manager.create_version(1, REL, device)

    versions = version_manager.list_versions(1, REL)
    assert len(versions) == 1
    assert versions[0]["device_name"] == shown

    (storage / "1" / REL).write_bytes(b"newer")
    version_manager.restore_version(1, REL, versions[0]["version_id"])
    assert (storage / "1" / REL).read_bytes() == b"save"
