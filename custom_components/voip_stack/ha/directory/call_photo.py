"""Serve trusted SIP icons through a short-lived, call-scoped HA photo URL."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
from io import BytesIO

import aiohttp
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from PIL import Image
from yarl import URL

from ...drivers.sip.calls import current_icon_uri
from ..contacts.photos import normalize_photo

_MAX_BYTES = 1024 * 1024


def icon_url_allowed(hass, uri):
    """Only operator-authorized origins. Never delegate a header URL to a client."""
    if not uri or len(uri) > 2048 or "\\" in uri:
        return False
    try:
        url = URL(uri)
        return bool(url.scheme in ("https", "http") and url.host and url.user is None
                    and url.password is None and not url.fragment
                    and hass.config.is_allowed_external_url(str(url))
                    and any(URL(base).origin() == url.origin() for base in hass.config.allowlist_external_urls))
    except (ValueError, UnicodeError):
        return False


def _decode(data):
    with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
        if image.width * image.height > 4_000_000:
            return None
    return normalize_photo(data)


async def _fetch(hass, uri):
    client = async_create_clientsession(hass, auto_cleanup=False, cookie_jar=aiohttp.DummyCookieJar(),
                                        auto_decompress=False)
    try:
        async with asyncio.timeout(2), client.get(uri, allow_redirects=False,
                                                  headers={"Accept-Encoding": "identity"}) as response:
            if response.status != 200 or (response.content_length or 0) > _MAX_BYTES:
                return None
            data = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                if len(data) + len(chunk) > _MAX_BYTES:
                    return None
                data.extend(chunk)
            return await hass.async_add_executor_job(_decode, bytes(data))
    except (TimeoutError, aiohttp.ClientError, OSError, ValueError, Image.DecompressionBombError):
        return None
    finally:
        client.detach()


@dataclass
class CallPhoto:
    call_id: str
    generation: int
    direction: str
    viewer: str
    fallback: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    loaded: bool = False
    jpeg: bytes | None = field(default=None, repr=False)

    def key(self, uri):
        value = (self.call_id, self.generation, self.direction, self.viewer, self.fallback, uri)
        return hashlib.sha256(repr(value).encode()).hexdigest()[:40]

    def current(self, hass, runtime, pid):
        call = runtime.sip.get_session(self.call_id, generation=self.generation) if runtime.sip else None
        if not call or not call.live or call.metadata.get("conference_room"):
            return ""
        if self.direction == "recipient" and not caller_photo_visible(hass, runtime, call, self.viewer):
            return ""
        leg = call.artifacts.dial_attempt
        uri = current_icon_uri(call, self.direction, leg.incoming_presentation if leg else None)
        return uri if uri and self.key(uri) == pid and icon_url_allowed(hass, uri) else ""

    async def read(self, hass, runtime, pid, png):
        # Fetch lazily on the HTTP path. A slow provider never delays SIP signaling.
        async with self.lock:
            uri = self.current(hass, runtime, pid)
            if not uri:
                return None
            if not self.loaded:
                self.jpeg = await _fetch(hass, uri)
                self.loaded = True
        photos = runtime.contact_photos
        data = self.jpeg
        if data and png:
            data = await hass.async_add_executor_job(photos._encode_phone_png, data)
        if not data and self.fallback and self.direction == "recipient":
            call = runtime.sip.get_session(self.call_id, generation=self.generation) if runtime.sip else None
            dial = call.artifacts.dial_attempt if call and call.live else None
            offer = dial.incoming_presentation if dial else None
            if call and call.live and _recipient_fallback(hass, call, self.viewer, offer) == self.fallback:
                data = await (photos.async_read_phone_png(self.fallback) if png else photos.async_read(self.fallback))
                if _recipient_fallback(hass, call, self.viewer, offer) != self.fallback:
                    return None
        return data if self.current(hass, runtime, pid) else None


def call_photo_id(hass, runtime, session, direction, viewer, offer, fallback):
    if direction == "recipient":
        if not caller_photo_visible(hass, runtime, session, viewer):
            return ""
        if session.caller_icon_endpoint_id or (not fallback and offer and offer.caller_photo_ref):
            fallback = _recipient_fallback(hass, session, viewer, offer)
    uri = current_icon_uri(session, direction, offer)
    if not icon_url_allowed(hass, uri) or runtime.contact_photos is None or runtime.contacts is None:
        return fallback
    image = CallPhoto(session.call_id, session.generation, direction, viewer, fallback)
    pid = image.key(uri)
    cache = runtime.contact_photos.call_photos
    if pid not in cache:
        if len(cache) >= 128:
            cache.popitem(last=False)
        cache[pid] = image
    return pid


def offered_photo(hass, viewer_endpoint: str, reference: tuple[str, str], *, caller=None) -> str:
    """Resolve the existing caller match against the answering account's current directory."""
    from ..configuration.destination_visibility import viewer_id
    from ..configuration.entry import config_entry
    from ..contacts.runtime import current_book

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


def caller_photo_visible(hass, runtime, session, viewer, source=""):
    """Apply SIP privacy and the current account audience to every picture source."""
    from ..configuration.entry import config_entry

    if session.caller_photo_withheld:
        return False
    identity = source or session.caller_icon_endpoint_id
    if not identity or runtime.contacts is None:
        return True
    entry = config_entry(hass)
    return bool(entry and entry.runtime_data is runtime and _listed_account(entry, identity, viewer))


def _recipient_fallback(hass, session, viewer, offer):
    """Look up the current visible picture for the original recipient and caller."""
    from ..configuration.entry import config_entry

    source = session.caller_icon_endpoint_id
    if source:
        if source != session.participants.source_endpoint_id or not (entry := config_entry(hass)):
            return ""
        return account_photo_id(hass, entry, source, viewer=viewer)
    if offer and offer.caller_photo_ref:
        return offered_photo(hass, viewer, offer.caller_photo_ref, caller=offer.caller_contact)
    return ""


def _listed_account(entry, identity, viewer):
    from ..configuration.destination_visibility import viewer_id

    store = entry.runtime_data.contacts
    key = viewer_id(entry, identity)
    if not key or store is None:
        return ""
    if viewer:
        reader = viewer_id(entry, viewer)
        allowed = store.destination_viewers(key)
        if not reader or store.destination_visibility(key) == "hidden" or (allowed and reader not in allowed):
            return ""
    return key


def account_photo_id(hass, entry, identity, *, viewer=""):
    """Use the account's own picture or an explicitly linked, visible contact."""

    store = entry.runtime_data.contacts
    key = _listed_account(entry, identity, viewer)
    if not key or entry.runtime_data.contact_photos is None:
        return ""
    pid = store.fallback_photo("sip_account", identity)
    sources = getattr(entry.runtime_data.contact_photos, "sources", None)
    if pid and sources and sources.origin(("sip_account", identity)) == "person":
        pid = sources.sip_person_photo(identity)
    if not pid and (contact := store.contact_for_account(entry.entry_id, key)) and contact.enabled:
        if viewer:
            ref = ((contact.source_id, contact.id) if contact.has_directory_target() else ("sip_account", key))
            pid = offered_photo(hass, viewer, ref)
        else:
            pid = contact.photo
    return pid


def _connected_peer(runtime, call_id, viewer, user):
    """Match the current party, never another ringing leg or a previous target."""
    session = runtime.sip.get_session(call_id)
    if (not session or not session.live or session.participants.source_endpoint_id != viewer
            or session.metadata.get("conference_room") or session.route_kind == "paging"):
        return None
    parties = session.participants
    if not parties.dest_endpoint_id and len(parties.ring_endpoint_ids) > 1:
        return None
    peer = runtime.endpoints.get(parties.dest_endpoint_id or parties.target_endpoint_id)
    if not peer or peer.endpoint_id == viewer or (user and user not in (peer.username, peer.sip_uri_user, peer.extension)):
        return None
    return peer


def connected_phone_name(hass, lease, call_id, viewer, user):
    """Resolve the current internal display for a verified calling registration."""
    from ..configuration.entry import config_entry

    entry = config_entry(hass)
    runtime = entry.runtime_data if entry else None
    if not runtime or not runtime.physical_phones or "connected_pai" not in runtime.physical_phones.contact_presentation(lease):
        return "", ""
    peer = _connected_peer(runtime, call_id, viewer, user)
    return (peer.name if peer and _listed_account(entry, peer.endpoint_id, viewer) else ""), ""


def connected_phone_photo(hass, lease, call_id, viewer, user, listed_photo, *, handset):
    """Offer the current callee only to the same registered phone that called."""
    from ...drivers.sip.caller_icons import picture_header
    from ..configuration.entry import config_entry
    from ..contacts.photo_http import phone_photo_url

    entry = config_entry(hass)
    runtime = entry.runtime_data if entry else None
    if not runtime:
        return ""
    if handset:
        if not runtime.physical_phones or not picture_header(runtime.physical_phones.contact_presentation(lease)):
            return ""
    else:
        registrar = runtime.services.get("registrar")
        if not registrar or not registrar.enabled or not any(
                row.contact_uri == lease.uri and row.capability_generation == lease.generation
                for row in registrar.registered_contacts(lease.account_username)):
            return ""
    pid = listed_photo
    if not pid:
        peer = _connected_peer(runtime, call_id, viewer, user)
        if peer is None:
            return ""
        pid = account_photo_id(hass, entry, peer.endpoint_id, viewer=viewer)
    if not pid:
        return ""
    try:
        return phone_photo_url(hass, runtime, pid, png=handset)
    except (TypeError, ValueError):
        return ""
