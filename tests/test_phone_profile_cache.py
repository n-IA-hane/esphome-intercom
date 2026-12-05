"""Verified content-addressed assets are immutable and safe across readers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import stat
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import zipfile


from custom_components.voip_stack.ha.runtime import phone_profile_catalog as catalog


def test_parallel_private_writes_publish_without_shared_temporary_file(tmp_path, monkeypatch):
    target = tmp_path / "digest.zip"
    barrier = threading.Barrier(2)
    original = Path.replace

    def replace(source, destination):
        if destination == target:
            barrier.wait(timeout=3)
        return original(source, destination)

    monkeypatch.setattr(Path, "replace", replace)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(catalog._private_write, target, b"verified fixture") for _ in range(2)]
        for job in jobs:
            job.result(timeout=4)
    assert target.read_bytes() == b"verified fixture"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(tmp_path.iterdir()) == [target]


def prepared_bundle():
    profile = {"schema_version": 1, "id": "fanvil/fixture", "capabilities": {},
               "outputs": [{"path": "{mac}.cfg", "format": "cfg", "template": "templates/main.jinja2"}]}
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, value in {"profile.json": json.dumps(profile), "LICENSES/MPL-1.1.txt": "fixture",
                            "NOTICE": "fixture", "templates/main.jinja2": "fixture"}.items():
            archive.writestr(name, value)
    raw = buffer.getvalue()
    digest = sha256(raw).hexdigest()
    manifest = {"schema_version": 1, "profiles": [{"id": profile["id"], "status": "software_validated",
        "capabilities": {}, "bundle": {"path": "bundles/fixture.zip", "sha256": digest, "size": len(raw)}}]}
    manifest["catalog_revision"] = sha256(json.dumps(manifest, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    return profile, raw, digest, manifest


async def test_valid_cached_profile_never_fetches_or_rewrites_assets(tmp_path, monkeypatch):
    async def executor(function, *args):
        return await asyncio.to_thread(function, *args)

    hass = SimpleNamespace(config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
                           async_add_executor_job=executor)
    owner = catalog.PhoneProfileCatalog(hass)
    profile, raw, digest, manifest = prepared_bundle()
    pin = "a" * 40
    owner.root.mkdir(parents=True)
    (owner.root / (pin + ".json")).write_text(json.dumps(manifest))
    (owner.root / "bundles").mkdir()
    (owner.root / "bundles" / (digest + ".zip")).write_bytes(raw)
    write = Mock(wraps=catalog._private_write)
    monkeypatch.setattr(catalog, "_private_write", write)
    owner._fetch = AsyncMock(side_effect=AssertionError("Valid cache must not fetch"))
    assert (await owner.async_profile(profile["id"], commit=pin))[0] == profile
    owner._fetch.assert_not_awaited()
    write.assert_not_called()


async def test_clearing_profiles_retires_an_inflight_bundle_before_discarding_its_cache(tmp_path, monkeypatch):
    async def executor(function, *args):
        return function(*args)

    hass = SimpleNamespace(config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
                           async_add_executor_job=executor)
    owner = catalog.PhoneProfileCatalog(hass)
    profile, raw, _, manifest = prepared_bundle()
    owner.root.mkdir(parents=True)
    (owner.root / "current.json").write_text(json.dumps({"commit": "a" * 40, "manifest": manifest}))
    entered, finish = asyncio.Event(), asyncio.Event()

    async def fetch(url, limit):
        entered.set()
        await finish.wait()
        return raw

    monkeypatch.setattr(owner, "_fetch", fetch)
    load = asyncio.create_task(owner.async_profile(profile["id"]))
    await asyncio.wait_for(entered.wait(), 2)
    clear = asyncio.create_task(owner.async_clear())
    try:
        await asyncio.sleep(0)
    finally:
        finish.set()
        selected, _ = await load
        await clear
    assert selected == profile
    assert not owner.root.exists()
    assert owner.commit == "" and owner.manifest is None


async def test_cancelled_profile_write_cannot_recreate_cleared_assets(tmp_path, monkeypatch):
    loop = asyncio.get_running_loop()
    started, written, release = asyncio.Event(), asyncio.Event(), threading.Event()

    def write(path, data):
        loop.call_soon_threadsafe(started.set)
        if not release.wait(2):
            raise TimeoutError("The test did not release the bundle write")
        original_write(path, data)
        loop.call_soon_threadsafe(written.set)

    async def executor(function, *args):
        return await asyncio.to_thread(function, *args)

    hass = SimpleNamespace(config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
                           async_add_executor_job=executor)
    owner = catalog.PhoneProfileCatalog(hass)
    profile, raw, _, manifest = prepared_bundle()
    owner.root.mkdir(parents=True)
    (owner.root / "current.json").write_text(json.dumps({"commit": "a" * 40, "manifest": manifest}))
    original_write = catalog._private_write
    monkeypatch.setattr(catalog, "_private_write", write)
    monkeypatch.setattr(owner, "_fetch", AsyncMock(return_value=raw))
    load = asyncio.create_task(owner.async_profile(profile["id"]))
    await asyncio.wait_for(started.wait(), 2)
    try:
        load.cancel()
        clear = asyncio.create_task(owner.async_clear())
        await asyncio.sleep(.02)
        assert not clear.done()
    finally:
        release.set()
        result, = await asyncio.gather(load, return_exceptions=True)
        await clear
    await asyncio.wait_for(written.wait(), 2)
    assert isinstance(result, asyncio.CancelledError)
    assert not owner.root.exists()
