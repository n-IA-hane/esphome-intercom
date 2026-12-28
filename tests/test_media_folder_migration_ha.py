"""Move existing PBX media into HA's native local source before opening the archive."""

import os
from pathlib import Path
import threading

import pytest
from homeassistant.components import media_source
from homeassistant.setup import async_setup_component

from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.media_archive import MediaArchive
from custom_components.voip_stack.ha.runtime import storage_paths as paths
from custom_components.voip_stack.ha.runtime.media_references import audio_reference

from .test_ha_integration_runtime import _prepare_integration_dependencies

pytestmark = pytest.mark.ha


def _file(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


@pytest.mark.parametrize("key", ["local", "office"])
async def test_setup_merges_metadata_recordings_and_user_media(hass, tmp_path, key, monkeypatch):
    base = tmp_path / "media"
    hass.config.media_dirs = {key: str(base)}
    legacy, current = base / "voip_stack", base / "VoIP_Stack"
    old = MediaArchive(legacy, hass.async_add_executor_job)
    await old.load()
    try:
        for kind in ("voicemail", "recording"):
            writer = await old.begin("desk", account_name="Desk", caller="Reception", kind=kind)
            assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
            await writer.finish()
        message, = old.list("desk")
        recording, = old.list("desk", kind="recording")
        await old.store_transcription(message["id"], "desk", {
            "status": "complete", "language": "en", "text": "Delivery"})
        audio = old.segment_path(message["id"], "desk")
        wav = old.segment_path(recording["id"], "desk")
        assert audio.parent == current / "Desk" and wav.parent == legacy / "Desk"
        identities = (audio.stat().st_ino, wav.stat().st_ino)
    finally:
        await old.close()
    _file(legacy / "Announcements/bell.wav", b"old bell")
    _file(current / "Announcements/greeting.wav", b"new greeting")
    _file(legacy / "Music on Hold/wait.wav", b"hold")
    _file(legacy / "debug/call.wav", b"capture")
    _file(legacy / ".notes", b"personal")
    loop_thread = threading.get_ident()
    threads = []
    migrate = paths._migrate_media

    def trace(base):
        threads.append(threading.get_ident())
        return migrate(base)

    monkeypatch.setattr(paths, "_migrate_media", trace)
    assert await async_setup_component(hass, "media_source", {})
    _prepare_integration_dependencies(hass)
    assert await async_setup_component(hass, "voip_stack", {})
    assert len(threads) == 1 and threads[0] != loop_thread
    assert paths.archive_path(hass) == current and not paths.legacy_media_pending(hass)
    assert not legacy.exists()
    assert (current / "Announcements/greeting.wav").read_bytes() == b"new greeting"
    assert (current / "Music on Hold/wait.wav").read_bytes() == b"hold"
    assert (paths.debug_capture_path(hass) / "call.wav").read_bytes() == b"capture"
    assert (current / ".notes").read_bytes() == b"personal"
    source = f"media-source://media_source/{key}"
    assert [node.title for node in (await media_source.async_browse_media(hass, source)).children] == ["VoIP_Stack"]
    moved = audio_reference(hass, source + "/voip_stack/Announcements/bell.wav")
    resolved = await media_source.async_resolve_media(hass, moved, None)
    assert resolved.path == current / "Announcements/bell.wav" and resolved.path.read_bytes() == b"old bell"
    await paths.async_migrate_media(hass)
    reopened = MediaArchive(paths.archive_path(hass), hass.async_add_executor_job)
    await reopened.load()
    try:
        assert reopened.message(message["id"], "desk")["transcription"]["text"] == "Delivery"
        assert reopened.counts("desk") == (1, 0)
        assert reopened.list("desk", kind="recording") == [recording]
        assert (reopened.segment_path(message["id"], "desk").stat().st_ino,
                reopened.segment_path(recording["id"], "desk").stat().st_ino) == identities
    finally:
        await reopened.close()


async def test_unused_root_stays_empty_and_existing_legacy_directory_moves_once(hass, tmp_path):
    media = tmp_path / "local"
    other = tmp_path / "other"
    hass.config.media_dirs = {"other": str(other), "local": str(media)}
    ignored = _file(other / "voip_stack/debug/other.wav", b"other")
    await paths.async_migrate_media(hass)
    assert not media.exists()
    _file(media / "voip_stack/debug/local.wav", b"local")
    await paths.async_migrate_media(hass)
    assert not (media / "voip_stack").exists()
    assert (media / "VoIP_Stack/debug/local.wav").read_bytes() == b"local"
    assert ignored.read_bytes() == b"other"


async def test_conflict_keeps_both_files_and_original_references_until_retry(hass, tmp_path, caplog):
    hass.config.media_dirs = {"local": str(tmp_path)}
    legacy, current = tmp_path / "voip_stack", tmp_path / "VoIP_Stack"
    original = _file(legacy / "Announcements/bell.wav", b"old")
    conflict = _file(current / "Announcements/bell.wav", b"new")
    capture = _file(legacy / "debug/call.wav", b"capture")
    _prepare_integration_dependencies(hass)
    assert await async_setup_component(hass, "voip_stack", {})
    assert paths.legacy_media_pending(hass) and paths.archive_path(hass) == legacy
    assert "Cannot finish moving voip_stack into VoIP_Stack" in caplog.text
    assert original.read_bytes() == b"old" and conflict.read_bytes() == b"new"
    assert capture.is_file() and not (current / "debug").exists()
    saved = "media-source://media_source/local/voip_stack/Announcements/bell.wav"
    assert audio_reference(hass, saved) == saved
    conflict.rename(conflict.with_name("another.wav"))
    await paths.async_migrate_media(hass)
    assert not paths.legacy_media_pending(hass) and paths.archive_path(hass) == current
    assert conflict.read_bytes() == b"old" and conflict.with_name("another.wav").read_bytes() == b"new"
    assert not legacy.exists()


@pytest.mark.parametrize("name", ["voip_stack", "VoIP_Stack"])
async def test_case_insensitive_directory_is_renamed_in_place(hass, tmp_path, name, monkeypatch):
    hass.config.media_dirs = {"local": str(tmp_path)}
    folder = tmp_path / name
    original = _file(folder / "Announcements/existing.wav", b"keep")
    info = paths._info
    # On a case-insensitive volume both lookups return the one directory inode.
    monkeypatch.setattr(paths, "_info", lambda path: info(folder) if path.parent == tmp_path else info(path))
    await paths.async_migrate_media(hass)
    assert [p.name for p in tmp_path.iterdir()] == ["VoIP_Stack"]
    assert (paths.archive_path(hass) / original.relative_to(folder)).read_bytes() == b"keep"


async def test_linked_account_keeps_the_legacy_journal_local(hass, tmp_path):
    base, remote = tmp_path / "media", tmp_path / "remote"
    hass.config.media_dirs = {"local": str(base)}
    legacy, current = base / "voip_stack", base / "VoIP_Stack"
    name = "Desk/Reception-2026-03-26_10-21-19"
    _file(legacy / f"{name}.pending.json", b"journal")
    _file(legacy / f"{name}-000.wav", b"segment")
    _file(remote / "message.opus", b"mail")
    current.mkdir()
    (current / "Desk").symlink_to(remote, target_is_directory=True)
    (current / "Unrelated").symlink_to(tmp_path / "offline", target_is_directory=True)
    await paths.async_migrate_media(hass)
    assert not paths.legacy_media_pending(hass) and not legacy.exists()
    assert (current / "Desk").is_symlink() and (current / "Unrelated").is_symlink()
    assert (current / ".archive" / f"{name}.pending.json").read_bytes() == b"journal"
    assert (current / ".archive" / f"{name}-000.wav").read_bytes() == b"segment"
    assert [file.name for file in remote.iterdir()] == ["message.opus"]


@pytest.mark.parametrize("link", [
    "voip_stack", "VoIP_Stack", "voip_stack/user", "VoIP_Stack/debug", "VoIP_Stack/Announcements",
])
async def test_migration_never_traverses_a_link(hass, tmp_path, link):
    base, outside = tmp_path / "media", tmp_path / "outside"
    hass.config.media_dirs = {"local": str(base)}
    sentinel = _file(outside / "keep.wav", b"keep")
    if link != "voip_stack":
        _file(base / "voip_stack/debug/call.wav", b"legacy")
        _file(base / "voip_stack/Announcements/bell.wav", b"user")
    target = base / link
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(outside, target_is_directory=True)
    await paths.async_migrate_media(hass)
    assert paths.legacy_media_pending(hass) and target.is_symlink()
    assert list(outside.iterdir()) == [sentinel] and sentinel.read_bytes() == b"keep"
    if "/" not in link:
        assert paths.archive_path(hass) is None


async def test_exclusive_publication_handles_races_and_partial_moves(hass, tmp_path, monkeypatch):
    legacy, current = tmp_path / "voip_stack", tmp_path / "VoIP_Stack"
    hass.config.media_dirs = {"local": str(tmp_path)}
    done = _file(legacy / "old.wav", b"old")
    current.mkdir()
    os.link(done, current / "old.wav")
    late = _file(legacy / "late.wav", b"new")
    link = os.link

    def interrupt(source, target, **kwargs):
        if source == late:
            target.write_bytes(b"other")
        return link(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", interrupt)
        await paths.async_migrate_media(hass)
    assert paths.legacy_media_pending(hass)
    assert late.read_bytes() == b"new" and (current / "late.wav").read_bytes() == b"other"
    (current / "late.wav").rename(current / "other.wav")
    await paths.async_migrate_media(hass)
    assert not legacy.exists() and not paths.legacy_media_pending(hass)
    assert (current / "old.wav").read_bytes() == b"old"
    assert (current / "late.wav").read_bytes() == b"new"


@pytest.mark.parametrize("fail_at", ["publish", "retire"])
async def test_failure_retains_one_complete_writable_archive(hass, tmp_path, monkeypatch, fail_at):
    legacy, current = tmp_path / "voip_stack", tmp_path / "VoIP_Stack"
    hass.config.media_dirs = {"local": str(tmp_path)}
    files = ("a.json", "b.json", "Announcements/wait.wav")
    for name in files:
        _file(legacy / name, name.encode())
    current.mkdir()
    link, unlink = os.link, Path.unlink
    count = 0

    def interrupt(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise PermissionError("Read-only media")
        return (link if fail_at == "publish" else unlink)(*args, **kwargs)

    with monkeypatch.context() as patch:
        if fail_at == "publish":
            patch.setattr(os, "link", interrupt)
        else:
            patch.setattr(Path, "unlink", interrupt)
        await paths.async_migrate_media(hass)
    root = paths.archive_path(hass)
    assert root == (legacy if fail_at == "publish" else current)
    assert all((root / name).read_bytes() == name.encode() for name in files)
    if fail_at == "publish":
        assert not list(current.iterdir())
    ref = audio_reference(hass, "media-source://media_source/local/voip_stack/Announcements/wait.wav")
    assert ref == f"media-source://media_source/local/{root.name}/Announcements/wait.wav"
    await paths.async_migrate_media(hass)
    assert not paths.legacy_media_pending(hass) and not legacy.exists()
    assert all((current / name).read_bytes() == name.encode() for name in files)
