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
