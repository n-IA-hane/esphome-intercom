# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Opt-in, pinned and hash-verified phone profile assets, absent from HACS."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import shutil
import tempfile
import zipfile

from ...core.task_cleanup import run_cleanup
from ...core.utilities.profile_path import safe_profile_path

CATALOG_REPOSITORY = "n-IA-hane/voip-stack-phone-profiles"
CATALOG_SCHEMA = 1
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_BUNDLE_BYTES = 8 * 1024 * 1024


def catalog_channel():
    from .version import INTEGRATION_VERSION
    return "dev" if "dev" in INTEGRATION_VERSION else "main"


def validate_catalog(data):
    if not isinstance(data, dict) or data.get("schema_version") != CATALOG_SCHEMA:
        raise ValueError("phone_catalog_schema_unsupported")
    profiles = data.get("profiles")
    if not isinstance(profiles, list) or len(profiles) > 3000:
        raise ValueError("invalid_phone_catalog")
    declared_revision = data.get("catalog_revision", "")
    calculated = hashlib.sha256(json.dumps({key: value for key, value in data.items()
        if key != "catalog_revision"}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    if declared_revision != calculated:
        raise ValueError("phone_catalog_revision_mismatch")
    identities = set()
    for profile in profiles:
        identity = str(profile.get("id") or "")
        if (not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", identity) or identity in identities
                or "catalog_origin" in profile or "catalog_revision" in profile):
            raise ValueError("invalid_phone_profile_id")
        identities.add(identity)
        if profile.get("status") not in {"imported", "software_validated", "protocol_verified", "hardware_qualified"}:
            raise ValueError("invalid_phone_profile_status")
        bundle = profile.get("bundle")
        if bundle is not None:
            safe_profile_path(bundle["path"])
            if (not re.fullmatch(r"[0-9a-f]{64}", str(bundle.get("sha256")))
                    or not 0 < int(bundle.get("size", 0)) <= MAX_BUNDLE_BYTES):
                raise ValueError("invalid_phone_profile_bundle")
    return data


def decode_profile_bundle(raw, metadata, *, local=False):
    expected = metadata["bundle"]
    if len(raw) != expected["size"] or hashlib.sha256(raw).hexdigest() != expected["sha256"]:
        raise ValueError("phone_profile_digest_mismatch")
    files = {}
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        if len(archive.infolist()) > 256 or sum(item.file_size for item in archive.infolist()) > MAX_BUNDLE_BYTES:
            raise ValueError("phone_profile_bundle_too_large")
        for item in archive.infolist():
            name = safe_profile_path(item.filename)
            if item.is_dir():
                continue
            if ((item.external_attr >> 16) & 0o170000) == 0o120000 or name in files:
                raise ValueError("invalid_phone_profile_member")
            value = archive.read(item)
            if b"PRIVATE KEY-----" in value:
                raise ValueError("unsafe_phone_profile_asset")
            files[name] = value
    license_path = "LICENSE" if local else "LICENSES/MPL-1.1.txt"
    if "profile.json" not in files or not files.get(license_path) or not files.get("NOTICE"):
        raise ValueError("phone_profile_notices_missing")
    profile = json.loads(files["profile.json"])
    if profile.get("schema_version") != CATALOG_SCHEMA or profile.get("id") != metadata["id"]:
        raise ValueError("phone_profile_identity_mismatch")
    # Capabilities originate from the catalog; model bundles cannot widen them.
    if profile.get("capabilities") != metadata.get("capabilities"):
        raise ValueError("phone_profile_capabilities_mismatch")
    templates = {name: value.decode("utf-8") for name, value in files.items()
                 if name.startswith("templates/") and name.endswith(".jinja2")}
    if not templates:
        raise ValueError("phone_profile_templates_missing")
    for output in profile.get("outputs", []):
        safe_profile_path(output["path"].replace("{mac}", "000000000000"))
        if output.get("template") not in templates or output.get("format") not in {"xml", "cfg"}:
            raise ValueError("invalid_phone_profile_output")
    return profile, templates


@dataclass(slots=True)
class LocalProfileSource:
    """Data from one installed integration. The loader never receives phone data."""

    load: Callable[[], tuple[dict, dict[str, bytes]]]
    options: dict = field(default_factory=dict)
    presentation: dict[str, frozenset[str]] = field(default_factory=dict)
    revision: str = field(default="", init=False)
    profiles: dict = field(default_factory=dict, init=False)

    def decode(self):
        manifest, assets = self.load()
        validate_catalog(manifest)
        if sum(len(asset) for asset in assets.values()) > MAX_BUNDLE_BYTES:
            raise ValueError("phone_profile_bundle_too_large")
        profiles = {}
        for item in manifest["profiles"]:
            if item["status"] == "imported":
                continue
            raw = assets[item["bundle"]["path"]]
            profile, templates = decode_profile_bundle(raw, item, local=True)
            if (not item.get("model") or item.get("vendor") != item["id"].partition("/")[0]
                    or any(profile.get(key) != item.get(key) for key in ("vendor", "model", "outputs"))
                    or not profile.get("outputs")):
                raise ValueError("phone_profile_identity_mismatch")
            profiles[item["id"]] = (item, profile, templates)
        return manifest["catalog_revision"], profiles


def profile_selector(phone):
    """Never look up a missing private revision in another catalog."""
    if origin := phone.get("catalog_origin"):
        return {"origin": origin, "revision": phone.get("catalog_revision", "")}
    return {"commit": phone.get("catalog_commit", "")}


def _private_write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class PhoneProfileCatalog:
    """No instance, I/O or background task exists until the feature is enabled."""

    def __init__(self, hass):
        self.hass = hass
        self.root = Path(hass.config.path(".storage", "voip_stack", "phone_profiles"))
        self.commit = ""
        self.manifest = None
        self._lock = asyncio.Lock()
        self.sources: dict[str, LocalProfileSource] = {}

    async def _local(self, origin):
        source = self.sources.get(origin)
        if source is None:
            raise ValueError("phone_profile_not_ready")
        if not source.revision:
            try:
                revision, profiles = await self.hass.async_add_executor_job(source.decode)
            except Exception as err:
                raise ValueError("phone_profile_not_ready") from err
            if self.sources.get(origin) is not source:
                raise ValueError("phone_profile_not_ready")
            source.revision, source.profiles = revision, profiles
        return source

    def current_source(self, phone):
        source = self.sources.get(phone.get("catalog_origin"))
        if (source is not None and source.revision and source.revision == phone.get("catalog_revision")
                and phone["profile_id"] in source.profiles):
            return source
        return None

    async def _write_asset(self, path: Path, raw: bytes) -> None:
        # A cancelled HA waiter cannot stop an executor thread's atomic rename.
        # Keep the cache lock until the completed write can also be cleared.
        await run_cleanup(lambda: self.hass.async_add_executor_job(_private_write, path, raw),
                          name="voip-profile-cache-write")

    async def _fetch(self, url, limit):
        from homeassistant.helpers.aiohttp_client import async_get_clientsession
        session = async_get_clientsession(self.hass)
        async with asyncio.timeout(25):
            async with session.get(url) as response:
                response.raise_for_status()
                chunks, size = [], 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > limit:
                        raise ValueError("phone_catalog_download_too_large")
                    chunks.append(chunk)
        return b"".join(chunks)

    async def async_manifest(self, *, refresh=False, commit=""):
        async with self._lock:
            if not self.sources:
                return await self._read_manifest(refresh=refresh, commit=commit)
            # Keep the upstream manifest, its commit and cache byte-for-byte
            # independent of installed catalogs. Only the picker sees the union.
            from aiohttp import ClientError
            try:
                public = await self._read_manifest(refresh=refresh, commit=commit)
            except (ClientError, OSError):
                if commit or refresh:
                    raise
                public = {"profiles": []}
            rows = list(public["profiles"])
            taken = {item["id"] for item in rows}
            for origin in tuple(self.sources):
                try:
                    source = await self._local(origin)
                except ValueError:
                    continue
                for identity, (item, _, _) in source.profiles.items():
                    if identity not in taken:
                        rows.append({**item, "catalog_origin": origin, "catalog_revision": source.revision})
                        taken.add(identity)
            if not rows:
                raise ValueError("phone_catalog_unavailable")
            return {"profiles": rows}

    async def _read_manifest(self, *, refresh, commit):
        if commit and not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("invalid_phone_catalog_revision")
        current_path = self.root / "current.json"
        if not commit and not refresh:
            try:
                raw = await self.hass.async_add_executor_job(current_path.read_bytes)
                cached = json.loads(raw)
                if not re.fullmatch(r"[0-9a-f]{40}", str(cached["commit"])):
                    raise ValueError("invalid_phone_catalog_revision")
                self.manifest = validate_catalog(cached["manifest"])
                self.commit = cached["commit"]
                return self.manifest
            except (OSError, ValueError, KeyError, TypeError):
                pass
        selected = commit
        if not selected:
            ref = json.loads(await self._fetch(
                f"https://api.github.com/repos/{CATALOG_REPOSITORY}/git/ref/heads/{catalog_channel()}",
                MAX_MANIFEST_BYTES))
            selected = str(ref.get("object", {}).get("sha") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", selected):
            raise ValueError("invalid_phone_catalog_revision")
        cached_path = self.root / (selected + ".json")
        fetched = False
        try:
            raw = await self.hass.async_add_executor_job(cached_path.read_bytes)
        except OSError:
            raw = await self._fetch(
                f"https://raw.githubusercontent.com/{CATALOG_REPOSITORY}/{selected}/manifest.json",
                MAX_MANIFEST_BYTES)
            fetched = True
        manifest = validate_catalog(json.loads(raw))
        if fetched:
            await self._write_asset(cached_path, raw)
        if not commit or not self.commit:
            self.commit, self.manifest = selected, manifest
        if not commit:
            current = json.dumps({"commit": selected, "manifest": manifest}, sort_keys=True).encode()
            await self._write_asset(current_path, current)
        return manifest

    async def async_profile(self, identity, *, commit="", origin="", revision=""):
        if origin:
            # Already loaded provider data is independent of the public disk
            # cache. An unload revokes it synchronously on the HA event loop.
            source = self.sources.get(origin)
            if source is None or not source.revision:
                async with self._lock:
                    source = await self._local(origin)
            if commit or revision != source.revision or identity not in source.profiles:
                raise ValueError("phone_profile_not_ready")
            _, profile, templates = source.profiles[identity]
            return deepcopy({**profile, "profile_options": source.options}), dict(templates)
        if revision:
            raise ValueError("phone_profile_not_ready")
        async with self._lock:
            manifest = await self._read_manifest(refresh=False, commit=commit)
            metadata = next((item for item in manifest["profiles"] if item["id"] == identity), None)
            if metadata is None or metadata.get("status") == "imported" or not metadata.get("bundle"):
                raise ValueError("phone_profile_not_ready")
            selected = commit or self.commit
            bundle = metadata["bundle"]
            path = self.root / "bundles" / (bundle["sha256"] + ".zip")
            fetched = False
            try:
                raw = await self.hass.async_add_executor_job(path.read_bytes)
            except OSError:
                raw = await self._fetch(
                    f"https://raw.githubusercontent.com/{CATALOG_REPOSITORY}/{selected}/{safe_profile_path(bundle['path'])}",
                    MAX_BUNDLE_BYTES)
                fetched = True
            decoded = await self.hass.async_add_executor_job(decode_profile_bundle, raw, metadata)
            if fetched:
                await self._write_asset(path, raw)
            return decoded

    async def async_clear(self):
        def clear():
            if self.root.is_symlink():
                raise ValueError("invalid_phone_catalog_cache")
            if self.root.exists():
                shutil.rmtree(self.root)
        async def clear_cache() -> None:
            await self.hass.async_add_executor_job(clear)
            self.commit, self.manifest = "", None
            for source in self.sources.values():
                source.revision, source.profiles = "", {}

        async with self._lock:
            await run_cleanup(clear_cache, name="voip-profile-cache-clear")
