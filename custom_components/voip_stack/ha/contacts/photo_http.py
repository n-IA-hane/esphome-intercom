# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Contact photos over HTTP, for phones and the Contacts panel.

Phones cannot log in to Home Assistant, so the view needs no HA login. A URL
carries a capability that works only for that photo.
The directory, the admin panel and SIP caller icons share this image store.
Every refusal is the same 404, so a guess learns nothing.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any

from aiohttp import web
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from yarl import URL

from .. import DOMAIN
from ...pbx.contacts.model import valid_photo_id

_LOGGER = logging.getLogger(__name__)

PHOTO_URL_PREFIX = "/api/voip_stack/contact_photo"
# Preserve the full capability and content ID within a 127-byte IPv4 phone URL.
_PHONE_PNG_PREFIX = "/api/vsip"
# Prune unreferenced photo files this long after the last contact change.
CLEANUP_DELAY = 60.0
_HEADERS = {"X-Content-Type-Options": "nosniff"}


def photo_path(token: str, pid: str) -> str:
    """The server-relative URL of one photo."""
    return f"{PHOTO_URL_PREFIX}/{token}/{pid}.jpg"


def phone_photo_url(hass: HomeAssistant, runtime: Any, pid: str, *, png: bool = False) -> str:
    """The absolute URL a phone fetches a photo from, or ``""`` when it cannot be built.

    The host is the one phones already reach Home Assistant at for SIP; the port
    and scheme are Home Assistant's own HTTP server's.
    """
    api = hass.config.api
    store = getattr(runtime, "contacts", None)
    if not valid_photo_id(pid) or api is None or store is None:
        return ""
    host = (getattr(runtime, "transport_config", None) or {}).get("advertise_host") or getattr(
        getattr(runtime, "directory", None), "advertise_host", "")
    if not host:
        return ""
    token = store.photo_token(pid)
    path = f"{_PHONE_PNG_PREFIX}/{token}/{pid}.png" if png else photo_path(token, pid)
    url = URL.build(scheme="https" if api.use_ssl else "http", host=str(host), port=int(api.port),
                    path=path, encoded=False)
    return str(url)


def offered_photo(hass, viewer_endpoint: str, reference: tuple[str, str], *, caller=None) -> str:
    """Resolve the existing caller match against the answering account's current directory."""
    from ..configuration.destination_visibility import viewer_id
    from ..configuration.entry import config_entry
    from .runtime import current_book

    entry = config_entry(hass)
    viewer = viewer_id(entry, viewer_endpoint)
    if not viewer or (caller and (caller.key != reference or not caller.current(entry.runtime_data.directory))):
        return ""
    source, identity = reference
    if source == "sip_account":
        store = entry.runtime_data.contacts
        contact = store.contact_for_account(entry.entry_id, identity)
        viewers = store.destination_viewers(identity)
        if (contact and contact.enabled and not contact.has_directory_target()
                and store.destination_visibility(identity) != "hidden" and (not viewers or viewer in viewers)):
            return contact.photo
        return ""
    book = current_book(entry)
    if book is None:
        return ""
    keys = (reference, ("imported", identity)) if source == "manual" else (reference,)
    for _, row in book.listed_contacts(viewer, keys):
        return row.photo
    if source == "manual" and book.linked_listing(identity) is not None:
        # A TEL absorbed by a SIP line no longer publishes a separate card.
        # Both that line and the original contact must be visible to this viewer.
        visible = (r.linked_contact_id for r in entry.runtime_data.directory.listed_destinations(viewer)
                   if r.addressing.managed_account and r.linked_contact_id == identity)
        return next((row.photo for row in book.line_contacts(viewer, visible)), "")
    return ""


def person_photo_url(hass: HomeAssistant, endpoint_id: str, *, png: bool = False) -> str:
    """Return a ready SIP caller icon without file I/O or a directory lookup."""
    if not isinstance(endpoint_id, str) or not endpoint_id:
        return ""
    loaded = [entry for entry in hass.config_entries.async_entries(DOMAIN)
              if entry.state is ConfigEntryState.LOADED]
    if len(loaded) != 1:
        return ""
    runtime = getattr(loaded[0], "runtime_data", None)
    photos = getattr(runtime, "contact_photos", None)
    sources = getattr(photos, "sources", None)
    if sources is None or not (pid := sources.sip_person_photo(endpoint_id)):
        return ""
    try:
        return phone_photo_url(hass, runtime, pid, png=png)
    except (TypeError, ValueError):
        return ""


def _not_found() -> web.Response:
    return web.Response(status=404, headers={**_HEADERS, "Cache-Control": "no-store"})


def _runtime_for_token(hass: HomeAssistant, token: str, pid: str) -> Any | None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime = getattr(entry, "runtime_data", None)
        if (entry.state is ConfigEntryState.LOADED
                and getattr(runtime, "contacts", None) is not None
                and getattr(runtime, "contact_photos", None) is not None
                and runtime.contacts.matches_photo_token(token, pid)):
            return runtime
    return None


class ContactPhotoView(HomeAssistantView):
    url = PHOTO_URL_PREFIX + "/{token}/{name}"
    extra_urls = [_PHONE_PNG_PREFIX + "/{token}/{icon}"]
    name = "api:voip_stack:contact_photo"
    requires_auth = False

    async def get(self, request, token: str, name: str = "", icon: str = "") -> web.Response:
        hass = request.app[KEY_HASS]
        filename, suffix = (icon, ".png") if icon else (name, ".jpg")
        pid = filename.removesuffix(suffix) if filename.endswith(suffix) else ""
        if not valid_photo_id(pid):
            return _not_found()
        runtime = _runtime_for_token(hass, token, pid)
        # SIP images are available only for their own live call generation.
        if runtime is not None and (image := runtime.contact_photos.call_photos.get(pid)):
            data = await image.read(hass, runtime, pid, bool(icon))
            if not data or _runtime_for_token(hass, token, pid) is not runtime:
                return _not_found()
            return web.Response(body=data, content_type="image/png" if icon else "image/jpeg",
                                headers={**_HEADERS, "Cache-Control": "private, no-store"})
        # Only a photo a contact of this entry uses: never a leftover or another entry's file.
        if runtime is None or pid not in runtime.contacts.photo_ids():
            return _not_found()
        photos = runtime.contact_photos
        data = await (photos.async_read_phone_png(pid) if icon else photos.async_read(pid))
        if (data is None or _runtime_for_token(hass, token, pid) is not runtime
                or pid not in runtime.contacts.photo_ids()):
            return _not_found()
        return web.Response(body=data, content_type="image/png" if icon else "image/jpeg", headers={
            **_HEADERS, "Cache-Control": "private, max-age=31536000, immutable"})


async def async_run_photo_cleanup_now(runtime: Any) -> None:
    """Delete the photo files no contact of this entry references any more."""
    store, photos = getattr(runtime, "contacts", None), getattr(runtime, "contact_photos", None)
    if store is None or photos is None:
        return
    try:
        removed = await photos.async_prune(store.photo_ids())
    except OSError:
        _LOGGER.warning("Could not remove unused contact photos")
        return
    if removed:
        _LOGGER.debug("Removed %d unused contact photo(s)", removed)


@callback
def async_attach_photo_cleanup(hass: HomeAssistant, entry, runtime: Any) -> Callable[[], None]:
    """Debounce changes, then revisit any young orphan after its grace period."""
    pending: Callable[[], None] | None = None
    active = True
    photos = runtime.contact_photos

    async def prune() -> None:
        nonlocal pending
        await async_run_photo_cleanup_now(runtime)
        if active and pending is None and photos.next_cleanup is not None:
            pending = async_call_later(hass, max(CLEANUP_DELAY, photos.next_cleanup + 1), run)

    @callback
    def run(_now=None) -> None:
        nonlocal pending
        pending = None
        entry.async_create_background_task(hass, prune(), "voip_stack contact photo cleanup")

    @callback
    def changed() -> None:
        nonlocal pending
        if pending is not None:
            pending()
        pending = async_call_later(hass, CLEANUP_DELAY, run)

    unsubscribe_store = runtime.contacts.subscribe(changed)
    photos.on_write = changed
    run()

    @callback
    def unsubscribe() -> None:
        nonlocal pending, active
        active = False
        photos.on_write = None
        unsubscribe_store()
        if pending is not None:
            pending()
            pending = None

    return unsubscribe
