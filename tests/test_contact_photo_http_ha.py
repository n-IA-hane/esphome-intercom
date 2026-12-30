"""The token-protected photo view phones fetch contact photos from."""

import io
from types import SimpleNamespace

import pytest
from homeassistant.components.http import KEY_HASS
from homeassistant.config_entries import ConfigEntryState
from PIL import Image

from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber

from .test_automation_originate_ha import lab as lab
from .test_contact_book_directory_ha import book_lab as book_lab

pytestmark = pytest.mark.ha


def png(color="red"):
    out = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(out, format="PNG")
    return out.getvalue()


@pytest.fixture
async def photo_lab(hass, book_lab, tmp_path):
    from custom_components.voip_stack.ha.contacts.photos import PhotoStore

    hass.config.config_dir = str(tmp_path)
    book_lab.entry.mock_state(hass, ConfigEntryState.LOADED)
    book_lab.photos = PhotoStore(hass, book_lab.entry.entry_id)
    book_lab.runtime.contact_photos = book_lab.photos
    book_lab.pid = await book_lab.photos.async_store(png())
    book_lab.store.upsert_manual([Contact(
        id="alice", source_id=MANUAL_SOURCE, name="Alice Example", photo=book_lab.pid,
        numbers=(ContactNumber(raw="+15550100", preferred=True),))])
    book_lab.token = book_lab.store.photo_token(book_lab.pid)
    return book_lab


async def get(hass, token, name):
    from custom_components.voip_stack.ha.contacts.photo_http import ContactPhotoView

    return await ContactPhotoView().get(SimpleNamespace(app={KEY_HASS: hass}), token, name)


async def test_photo_view_serves_referenced_photo(hass, photo_lab):
    from custom_components.voip_stack.ha.contacts.photo_http import ContactPhotoView, photo_path

    assert ContactPhotoView.requires_auth is False
    assert photo_path(photo_lab.token, photo_lab.pid) == (
        f"/api/voip_stack/contact_photo/{photo_lab.token}/{photo_lab.pid}.jpg")
    response = await get(hass, photo_lab.token, f"{photo_lab.pid}.jpg")
    assert response.status == 200 and response.content_type == "image/jpeg"
    assert "immutable" in response.headers["Cache-Control"]
    assert "private" in response.headers["Cache-Control"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert Image.open(io.BytesIO(response.body)).size == (256, 256)


async def test_photo_view_404s(hass, photo_lab):
    from custom_components.voip_stack.ha.contacts.photos import PhotoStore

    other_pid = await photo_lab.photos.async_store(png("blue"))  # stored, but no contact uses it
    foreign = PhotoStore(hass, "another-entry")
    foreign_pid = await foreign.async_store(png("lime"))
    bad = [
        ("x" * 43, f"{photo_lab.pid}.jpg"),
        (photo_lab.token, f"{other_pid}.jpg"),
        (photo_lab.token, f"{foreign_pid}.jpg"),
        (photo_lab.token, f"{'0' * 40}.jpg"),
        (photo_lab.token, photo_lab.pid),
        (photo_lab.token, f"{photo_lab.pid}.png"),
        (photo_lab.token, "../../secrets.yaml"),
    ]
    responses = [await get(hass, token, name) for token, name in bad]
    assert [r.status for r in responses] == [404] * len(bad)
    assert len({r.body for r in responses}) == 1

    photo_lab.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    assert (await get(hass, photo_lab.token, f"{photo_lab.pid}.jpg")).status == 404


async def test_phone_photo_url_uses_advertise_host(hass, photo_lab):
    from homeassistant.components.http import ApiConfig

    from custom_components.voip_stack.ha.contacts.photo_http import phone_photo_url

    runtime = photo_lab.runtime
    runtime.transport_config["advertise_host"] = "192.0.2.10"
    hass.config.api = ApiConfig("192.0.2.10", "0.0.0.0", 8123, False)
    assert phone_photo_url(hass, runtime, photo_lab.pid) == (
        f"http://192.0.2.10:8123/api/voip_stack/contact_photo/{photo_lab.token}/{photo_lab.pid}.jpg")
    hass.config.api = ApiConfig("192.0.2.10", "0.0.0.0", 443, True)
    runtime.transport_config["advertise_host"] = "fd00::10"
    assert phone_photo_url(hass, runtime, photo_lab.pid).startswith("https://[fd00::10]/api/")  # yarl drops the default port
    assert phone_photo_url(hass, runtime, "") == ""
    runtime.transport_config["advertise_host"] = ""
    runtime.directory.advertise_host = ""
    assert phone_photo_url(hass, runtime, photo_lab.pid) == ""
    hass.config.api = None
    runtime.transport_config["advertise_host"] = "192.0.2.10"
    assert phone_photo_url(hass, runtime, photo_lab.pid) == ""


async def test_photo_cleanup_prunes_after_a_store_change(hass, photo_lab, monkeypatch):
    from custom_components.voip_stack.ha.contacts import photo_http

    pruned = []

    async def prune(referenced, *, min_age=3600):
        pruned.append(set(referenced))
        return 0

    monkeypatch.setattr(photo_lab.photos, "async_prune", prune)
    unsubscribe = photo_http.async_attach_photo_cleanup(hass, photo_lab.entry, photo_lab.runtime)
    await hass.async_block_till_done()
    assert pruned == [{photo_lab.pid}]  # once at start
    photo_lab.store.remove_manual(["alice"])
    photo_lab.store.upsert_manual([])
    await hass.async_block_till_done()
    assert len(pruned) == 1  # debounced, not on every change
    await photo_http.async_run_photo_cleanup_now(photo_lab.runtime)
    assert pruned[-1] == set()
    unsubscribe()


async def test_entry_removal_deletes_photos(hass, tmp_path):
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.voip_stack import async_remove_entry
    from custom_components.voip_stack.ha.contacts.photos import PhotoStore

    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(domain="voip_stack", entry_id="entry-id", data={})
    photos = PhotoStore(hass, entry.entry_id)
    await photos.async_store(png())
    assert photos.root.is_dir()
    await async_remove_entry(hass, entry)
    assert not photos.root.exists()


async def test_photo_link_cannot_be_reused_for_another_stored_contact(hass, photo_lab):
    lab = photo_lab
    other = await lab.photos.async_store(png("blue"))
    lab.store.upsert_manual([Contact(
        id="bob", source_id=MANUAL_SOURCE, name="Bob Example", photo=other,
        numbers=(ContactNumber(raw="+15550101", preferred=True),))])
    assert (await get(hass, lab.token, f"{other}.jpg")).status == 404
    assert (await get(hass, lab.token, f"{lab.pid}.jpg")).status == 200


async def test_phone_png_uses_the_registered_route_and_only_the_existing_jpeg(hass, photo_lab, monkeypatch):
    import threading

    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request
    from homeassistant.components.http import ApiConfig
    from yarl import URL

    from custom_components.voip_stack.ha.contacts.photo_http import ContactPhotoView, phone_photo_url

    lab = photo_lab
    app = web.Application()
    app[KEY_HASS] = hass
    ContactPhotoView().register(hass, app, app.router)

    async def fetch(url):
        path = URL(url).path
        match = await app.router.resolve(make_mocked_request("GET", path, app=app))
        return await match.handler(make_mocked_request("GET", path, app=app, match_info=match))

    hass.config.api = ApiConfig("192.0.2.10", "0.0.0.0", 8123, False)
    lab.runtime.transport_config["advertise_host"] = "192.0.2.10"
    original = await lab.photos.async_read(lab.pid)
    calls = []
    read = lab.photos._read
    event_thread = threading.get_ident()

    def observe(pid):
        assert threading.get_ident() != event_thread
        calls.append(pid)
        return read(pid)

    monkeypatch.setattr(lab.photos, "_read", observe)
    url = phone_photo_url(hass, lab.runtime, lab.pid, png=True)
    assert url == f"http://192.0.2.10:8123/api/vsip/{lab.token}/{lab.pid}.png"
    assert not calls
    assert (await fetch(phone_photo_url(hass, lab.runtime, lab.pid))).body == original
    response = await fetch(url)
    assert calls == [lab.pid, lab.pid]
    assert response.status == 200 and response.content_type == "image/png"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"] == "private, max-age=31536000, immutable"
    # IHDR sample depth, color type, compression, filtering and interlace method.
    assert response.body[24:29] == bytes((8, 6, 0, 0, 0))
    with Image.open(io.BytesIO(response.body)) as image, Image.open(io.BytesIO(original)) as jpeg:
        assert image.mode == "RGBA" and image.size == (96, 96)
        assert image.tobytes() == jpeg.resize((96, 96), Image.Resampling.LANCZOS).convert("RGBA").tobytes()
    assert [path.name for path in lab.photos.root.iterdir()] == [lab.pid + ".jpg"]
    assert await lab.photos.async_read(lab.pid) == original

    hass.config.api = ApiConfig("192.168.100.100", "0.0.0.0", 65535, True)
    lab.runtime.transport_config["advertise_host"] = "192.168.100.100"
    assert len(phone_photo_url(hass, lab.runtime, lab.pid, png=True).encode("ascii")) <= 127
    assert not phone_photo_url(hass, lab.runtime, "../invalid", png=True)


async def test_png_only_accepts_current_entry_capability_and_rechecks_after_conversion(hass, photo_lab, monkeypatch):
    from custom_components.voip_stack.ha.contacts.photo_http import ContactPhotoView

    lab = photo_lab
    view = ContactPhotoView()
    request = SimpleNamespace(app={KEY_HASS: hass})
    name = lab.pid + ".png"
    unused = await lab.photos.async_store(png("blue"))
    other = await lab.photos.async_store(png("pink"))
    lab.store.upsert_manual([Contact(
        id="bob", source_id=MANUAL_SOURCE, name="Bob", photo=other,
        numbers=(ContactNumber(raw="+15550101", preferred=True),))])
    invalid = [
        (lab.store.photo_token(other), name),
        (lab.store.photo_token(unused), unused + ".png"),
        (lab.token, other + ".png"),
        (lab.token, "../" + name),
        (lab.token, lab.pid + ".jpg"),
        (lab.token, lab.pid + ".PNG"),
        (lab.token, lab.pid),
        (lab.token, name + ".png"),
        ("", name),
    ]
    convert = lab.photos.async_read_phone_png
    conversions = []

    async def revoke_during_read(pid):
        conversions.append(pid)
        data = await convert(pid)
        lab.store.remove_manual(["alice"])
        return data

    monkeypatch.setattr(lab.photos, "async_read_phone_png", revoke_during_read)
    for token, icon in invalid:
        denied = await view.get(request, token, icon=icon)
        assert denied.status == 404 and denied.headers["Cache-Control"] == "no-store"
    assert not conversions
    assert (await view.get(request, lab.token, icon=name)).status == 404
    assert conversions == [lab.pid]
    lab.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    assert (await view.get(request, lab.store.photo_token(other), icon=other + ".png")).status == 404
    assert conversions == [lab.pid]


async def test_phone_png_requires_the_original_content_addressed_photo(hass, photo_lab):
    from custom_components.voip_stack.ha.contacts.photo_http import ContactPhotoView

    lab = photo_lab
    request = SimpleNamespace(app={KEY_HASS: hass})
    path = lab.photos.root / (lab.pid + ".jpg")
    assert (await ContactPhotoView().get(request, lab.token, icon=lab.pid + ".png")).status == 200
    # A different valid JPEG must never be delivered under an old capability.
    other = await lab.photos.async_store(png("blue"))
    path.write_bytes(await lab.photos.async_read(other))
    assert (await ContactPhotoView().get(request, lab.token, icon=lab.pid + ".png")).status == 404
    path.unlink()
    assert (await ContactPhotoView().get(request, lab.token, icon=lab.pid + ".png")).status == 404


async def test_phone_png_reuses_conversion_only_for_the_same_active_photo(hass, photo_lab, monkeypatch):
    import asyncio
    from dataclasses import replace
    from unittest.mock import Mock

    from custom_components.voip_stack.ha.contacts.photo_http import ContactPhotoView

    lab = photo_lab
    view = ContactPhotoView()
    request = SimpleNamespace(app={KEY_HASS: hass})
    encode = Mock(wraps=lab.photos._encode_phone_png)
    monkeypatch.setattr(lab.photos, "_encode_phone_png", encode)

    async def fetch(pid, token):
        return await view.get(request, token, icon=pid + ".png")

    first, second = await asyncio.gather(fetch(lab.pid, lab.token), fetch(lab.pid, lab.token))
    again = await fetch(lab.pid, lab.token)
    assert first.status == second.status == again.status == 200
    assert first.body == second.body == again.body
    assert encode.call_count == 1
    assert (await fetch(lab.pid, "invalid")).status == 404

    new = await lab.photos.async_store(png("blue"))
    lab.store.upsert_manual([replace(lab.store.manual_contact("alice"), photo=new)])
    assert (await fetch(lab.pid, lab.token)).status == 404
    assert (await fetch(new, lab.token)).status == 404
    updated = await fetch(new, lab.store.photo_token(new))
    assert updated.status == 200 and updated.body != first.body
    assert encode.call_count == 2
    (lab.photos.root / (new + ".jpg")).unlink()
    assert (await fetch(new, lab.store.photo_token(new))).status == 404
    assert encode.call_count == 2


async def test_phone_png_cache_evicts_the_least_recently_used_photo(photo_lab, monkeypatch):
    from unittest.mock import Mock

    from custom_components.voip_stack.ha.contacts import photos

    store = photo_lab.photos
    monkeypatch.setattr(photos, "_PHONE_PNG_CACHE_SIZE", 2)
    encode = Mock(wraps=store._encode_phone_png)
    monkeypatch.setattr(store, "_encode_phone_png", encode)
    red = photo_lab.pid
    blue, green = await store.async_store_many([png("blue"), png("green")])
    for pid in (red, blue, red, green, red):
        assert await store.async_read_phone_png(pid)
    assert encode.call_count == 3
    assert await store.async_read_phone_png(blue)
    assert encode.call_count == 4


@pytest.mark.parametrize("value,allowed", [
    ("https://pbx.example/avatars/me.jpg", True),
    ("https://pbx.example/other/me.jpg", False),
    ("https://pbx.example.invalid/avatars/me.jpg", False),
    ("https://pbx.example@other.invalid/avatars/me.jpg", False),
    ("https://pbx.example/avatars/../other", False),
    ("http://pbx.example/avatars/me.jpg", False),
    ("file:///avatars/me.jpg", False),
])
async def test_caller_icon_requires_an_allowed_origin_and_path(hass, value, allowed):
    from custom_components.voip_stack.ha.directory.call_photo import icon_url_allowed

    hass.config.allowlist_external_urls.add("https://pbx.example/avatars/")
    assert icon_url_allowed(hass, value) is allowed


@pytest.mark.parametrize("case", ["valid", "redirect", "invalid", "large", "timeout"])
async def test_caller_icon_fetch_is_bounded_and_normalizes_the_response(hass, monkeypatch, case):
    from unittest.mock import MagicMock
    from custom_components.voip_stack.ha.directory import call_photo

    async def chunks(size):
        if case == "timeout":
            raise TimeoutError
        if case == "large":
            for _ in range(65):
                yield bytes(size)
        yield b"bad" if case == "invalid" else png()

    client = MagicMock()
    result = client.get.return_value.__aenter__.return_value
    result.status = 302 if case == "redirect" else 200
    result.content_length = None
    result.content.iter_chunked = chunks
    monkeypatch.setattr(call_photo, "async_create_clientsession", lambda *a, **kw: client)
    data = await call_photo._fetch(hass, "https://pbx.example/avatars/me.jpg")
    assert client.get.call_args.kwargs["allow_redirects"] is False
    client.detach.assert_called_once_with()
    if case == "valid":
        assert data == await hass.async_add_executor_job(call_photo.normalize_photo, png())
    else:
        assert data is None
