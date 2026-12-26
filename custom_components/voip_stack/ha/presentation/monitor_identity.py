"""Resolve client labels and photo capabilities only for authorized monitor rows."""

from homeassistant.helpers import device_registry as dr

from ...core import sip
from ..configuration.account_records import phone_subentry_by_endpoint_id
from ..configuration.destination_visibility import viewer_id
from ..contacts.call_photo import call_photo_id
from ..contacts.photo_http import offered_photo, photo_path
from ..runtime.esphome_inventory import device_info, runtime_for_entry


def _photo(runtime, pid):
    if not pid or runtime.contact_photos is None:
        return ""
    return photo_path(runtime.contacts.photo_token(pid), pid)


def account_photo(hass, entry, identity, *, viewer=""):
    return _photo(entry.runtime_data, account_photo_id(hass, entry, identity, viewer=viewer))


def account_photo_id(hass, entry, identity, *, viewer=""):
    """Use the account's own picture or an explicitly linked, visible contact."""
    runtime = entry.runtime_data
    store = runtime.contacts
    if store is None or runtime.contact_photos is None:
        return ""
    key = viewer_id(entry, identity)
    if not key:
        return ""
    if viewer:
        reader = viewer_id(entry, viewer)
        allowed = store.destination_viewers(key)
        if not reader or store.destination_visibility(key) == "hidden" or (allowed and reader not in allowed):
            return ""
    pid = store.fallback_photo("sip_account", identity)
    if not pid and (contact := store.contact_for_account(entry.entry_id, key)) and contact.enabled:
        if viewer:
            ref = ((contact.source_id, contact.id) if contact.has_directory_target() else ("sip_account", key))
            pid = offered_photo(hass, viewer, ref)
        else:
            pid = contact.photo
    return pid


def _handset(hass, entry, peer, user, display):
    """Recognize the managed ESP's own UPDATE, never an arbitrary SIP label."""
    row = phone_subentry_by_endpoint_id(entry, peer.endpoint_id)
    if row is None or not row.data.get("managed_esphome"):
        return ""
    origin = hass.config_entries.async_get_entry(row.data.get("origin_entry_id") or "")
    if origin is None or origin.domain != "esphome":
        return ""
    device = dr.async_get(hass).async_get(row.data.get("device_id") or "")
    if device is None or device.config_entry_id != origin.entry_id:
        return ""
    info = device_info(runtime_for_entry(origin))
    node = getattr(info, "name", "") or origin.data.get("device_name")
    if not node or user != node or display not in (device.name, getattr(info, "friendly_name", "")):
        return ""
    return device.name_by_user or device.name or display


def monitor_peer(hass, entry, owner, call, peer_readable):
    """Only the live conversation may supply the other party's photo or client."""
    runtime = entry.runtime_data
    session = runtime.sip.get_session(call["call_id"], generation=call["generation"])
    if session is None or not session.live:
        return {}
    if session.metadata.get("conference_room"):
        room = getattr(session.control.application, "room", None)
        member = room.legs.get(session.call_id) if room is not None else None
        if member is None or member.session is not session:
            return {}
        names = [endpoint.name for leg in room.legs.values()
                 if leg.endpoint_id and leg.endpoint_id != owner and peer_readable(leg.endpoint_id)
                 and (endpoint := runtime.endpoints.get(leg.endpoint_id)) is not None]
        return {"conference_count": room.count, "conference_peers": names}
    if session.route_kind == "paging" and (speaker := session.metadata.get("paging_speaker_id")):
        endpoint = runtime.endpoints.get(speaker)
        return {"paging_speaker": endpoint.name} if endpoint is not None and peer_readable(speaker) else {}
    peer = runtime.endpoints.get(call.get("peer_endpoint_id"))
    readable = bool(peer and peer_readable(peer.endpoint_id))
    name = call.get("peer_name", "")
    if not name or name.casefold() in {"anonymous", "restricted", "unavailable"}:
        return {}
    if peer is None:
        if call.get("peer_endpoint_id") or runtime.contacts is None:
            return {}
        dial = session.artifacts.dial_attempt
        offer = dial.incoming_presentation if dial else None
        fallback = ""
        if call["direction"] == "recipient" and offer and offer.caller_photo_ref:
            fallback = offered_photo(hass, owner, offer.caller_photo_ref)
        pid = call_photo_id(hass, runtime, session, call["direction"], owner, offer, fallback)
        return {"peer_photo": path} if (path := _photo(runtime, pid)) else {}
    result = {}
    if call["direction"] == "initiator" and call["state"] == "confirmed":
        uri = session.metadata.get("connected_uri")
        # A transfer can replace the destination before the new client
        # sends an UPDATE. The previous observation belongs to its own leg.
        if uri and session.metadata.get("connected_endpoint_id", peer.endpoint_id) != peer.endpoint_id:
            result["peer_name"] = peer.name
        elif uri:
            try:
                user = sip.parse_sip_uri(uri).user
            except sip.SipError:
                return {}
            device = _handset(hass, entry, peer, user, name)
            if device:
                result["peer_name"] = peer.name
                if readable and device != peer.name:
                    result["peer_device_name"] = device
            elif user not in (peer.username, peer.extension, peer.sip_uri_user):
                # A changed SIP identity does not inherit the dialed photo.
                return {}
        if not result and name not in (peer.name, peer.username, peer.extension, peer.sip_uri_user):
            return {}
    if readable:
        pid = account_photo_id(hass, entry, peer.endpoint_id, viewer=owner)
        if call["direction"] == "recipient" and session.participants.source_endpoint_id == peer.endpoint_id:
            dial = session.artifacts.dial_attempt
            pid = call_photo_id(hass, runtime, session, "recipient", owner,
                                dial.incoming_presentation if dial else None, pid)
        if path := _photo(runtime, pid):
            result["peer_photo"] = path
    return result
