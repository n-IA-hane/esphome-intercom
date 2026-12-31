# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Canonical phonebook composition shared by routing and public consumers."""

from __future__ import annotations

from ...core.legacy_identifiers import LEGACY_ACCOUNT_CARD_MODE

from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

from ...pbx.plan.directory import DirectoryReference, GroupDestination, GroupKind
from ...pbx.plan.phone_directory import PhoneDirectory, public_metadata
from ...pbx.plan.directory_aliases import same_route_name, service_directory_reference
from ...pbx.plan.feature_address import PersonRoute
from ...pbx.account.phone_endpoint import EndpointAvailability, PhoneEndpoint
from .entries import assemble_directory_entries, directory_candidates, endpoint_route_fields, merge_registered_entries
from ...pbx.plan.roster import RosterEntry
from ..runtime.entry import require_runtime_data, runtime_data


if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ...pbx.plan.peer import Peer


def account_ha_route(runtime, endpoint) -> tuple[bool, bool]:
    """Return saved association and HA route eligibility for one account.

    A live document adds a route only for its lease. A saved dashboard keeps
    its declared route while closed. Admission still requires a receiver.
    """
    bindings = runtime.ha_bindings
    bound = endpoint.kind.is_legacy_browser or bool(bindings and bindings.has_binding(endpoint.endpoint_id))
    return bound, bound or (endpoint.availability is not EndpointAvailability.UNAVAILABLE
                            and runtime.browser_documents.count(endpoint.endpoint_id) > 0)


def _ha_client_metadata(runtime, endpoint, row):
    """Keep saved associations independent of the current HA delivery path."""
    bound, route = account_ha_route(runtime, endpoint)
    # Accounts with SIP Contacts include their HA receivers in the common fork.
    return {"ha_client_supported": True, "ha_binding": bound, "local_ha": route and not row.sip_contacts.declared}


def routing_snapshot(runtime, *, entries=None):
    """Join configured identities with current binding owners without I/O."""
    directory = getattr(runtime, "directory", None)
    if directory is None or directory.closed:
        raise ValueError("Phone directory is unavailable")
    entries = list(directory.snapshot() if entries is None else entries)
    video_disabled = {row.reference.endpoint_id for row in entries
                      if row.metadata.get('configured_video_enabled') is False}
    sip_runtime = getattr(runtime, "sip", None)
    registrar = runtime.services.get("registrar") if sip_runtime is not None else None
    registered = registrar.registered_roster_entries() if registrar is not None else ()
    configured = []
    for row in entries:
        endpoint = runtime.endpoints.get(row.reference.endpoint_id)
        username = endpoint.username if endpoint is not None else row.id
        if registrar is not None and username.casefold() in registrar.accounts and (
                row.sip_contacts.registered or row.sip_contacts.declared):
            # An old derived view cannot retain a departed Contact or lend its
            # learned capabilities to another registration of the same account.
            if endpoint is None:
                continue
            row = _endpoint_entry(endpoint)
        configured.append(row)
    entries = merge_registered_entries(configured, registered, runtime.endpoints)
    result = []
    for row in entries:
        endpoint = runtime.endpoints.get(row.reference.endpoint_id)
        if endpoint is not None and endpoint.endpoint_id in video_disabled:
            row = replace(row, metadata={**row.metadata, 'configured_video_enabled': False, 'sip_video_codec': ''})
        if endpoint is not None and endpoint.supports_ha_client:
            row = replace(row, metadata={**row.metadata, **_ha_client_metadata(runtime, endpoint, row)})
        result.append(row)
    return result


def _endpoint_entry(endpoint, *, include_policy=True):
    browser = endpoint.kind.is_legacy_browser
    return RosterEntry(id=endpoint.username or endpoint.sip_uri_user, name=endpoint.name,
        account_username=endpoint.username or endpoint.sip_uri_user,
        reference=DirectoryReference(endpoint.endpoint_id, endpoint.kind.value, endpoint.device_id or ""),
        extension=endpoint.extension, ha_bridge=True,
        enabled=endpoint.availability is not EndpointAvailability.UNAVAILABLE,
        metadata={"username": endpoint.username, "sip_uri_user": endpoint.sip_uri_user,
                  "device_id": endpoint.device_id, "account_id": "ha", "local_ha": browser,
                  "capabilities": sorted(endpoint.capabilities), "registered": False,
                  "availability": endpoint.availability.value,
                  "ring_group": endpoint.ring_group, "conference_group": endpoint.conference_group,
                  "conference_ring": endpoint.conference_ring,
                  **({"call_policy": endpoint.policy.public_data()} if include_policy else {})})


def compose_directory_entries(hass, peers, registered):
    """Use current wire bindings and persistent identities in one composition."""
    from ...pbx.plan.groups import collect_groups

    runtime = require_runtime_data(hass)
    normalized = []
    for peer in peers:
        endpoint = runtime.endpoints.get(peer.endpoint_id) if peer.endpoint_id else None
        if endpoint is None and peer.device_id:
            endpoint = runtime.endpoints.by_device_id(peer.device_id)
        if isinstance(endpoint, PhoneEndpoint):
            peer = replace(peer, endpoint_id=endpoint.endpoint_id, endpoint_kind=endpoint.kind.value)
        normalized.append(peer)
    candidates = directory_candidates(hass, normalized, registered, runtime.endpoints)
    entries = {}
    for row in candidates:
        if row.metadata.get("auto") and row.addressing.group_label:
            continue
        identity = str(row.reference.endpoint_id or row.id).casefold()
        entries[identity] = row
    for endpoint in runtime.endpoints.endpoints:
        if isinstance(endpoint, PhoneEndpoint) and endpoint.endpoint_id.casefold() not in entries:
            entries[endpoint.endpoint_id.casefold()] = _endpoint_entry(endpoint, include_policy=False)
    if runtime.queues is not None:
        runtime.queues.refresh()
        for row in runtime.queues.roster_entries():
            entries[row.reference.endpoint_id] = row
    from ..configuration.paging_config import paging_group_entries

    from ..configuration.entry import config_entry
    entry = config_entry(hass)
    if entry is not None:
        for row in paging_group_entries(entry, hass=hass):
            entries[row.reference.endpoint_id] = row
        from ..configuration.group_config import group_roster_entries
        for row in group_roster_entries(hass, entry):
            entries[row.reference.endpoint_id] = row
    for group in collect_groups([], entries.values(), [], existing_entries=entries.values()).values():
        entries[f"group:{group.group_type}:{group.name}".casefold()] = RosterEntry(
            id=group.name, name=group.name, ha_bridge=True, enabled=bool(group.members),
            group=GroupDestination(GroupKind(group.group_type), tuple(group.members), tuple(group.ring_members)),
            metadata={"endpoint_kind": "group", "auto": group.auto})
    from ..configuration.account_records import person_account
    from ..configuration.destination_visibility import destination_owners
    from ..contacts.panel_directory import destination_owner
    from ..contacts.projection import number_labels
    from ..contacts.runtime import current_book

    visibility = getattr(getattr(runtime, "contacts", None), "destination_visibility", None)
    owners = destination_owners(entry) if entry is not None and visibility else {}
    book = current_book(entry)
    result = []
    for row in entries.values():
        endpoint = runtime.endpoints.get(row.reference.endpoint_id)
        # Capture forwarding policy in the final row, without building and
        # decoding another complete Contact catalog for this intermediate step.
        bridge, fields = (endpoint_route_fields(row, endpoint) if endpoint is not None
                          else (row.ha_bridge, row.metadata))
        metadata = public_metadata(fields)
        if row.addressing.group_label or row.addressing.service_label in {"ring_group", "conference"}:
            kind = "group"
            identity = row.reference.endpoint_id or f"group:{row.addressing.group_label or 'explicit'}:{row.id}"
        elif row.addressing.service_label:
            kind = "service"
            identity = service_directory_reference(row)
        elif isinstance(endpoint, PhoneEndpoint):
            from ..configuration.account_records import phone_subentry_by_endpoint_id

            kind, identity = endpoint.kind.value, endpoint.endpoint_id
            # Publish the literal configured address. Consumers must not infer
            # a SIP login from a display label or an ASCII-only identifier.
            metadata.update(account_id="ha", availability=endpoint.availability.value,
                            username=endpoint.username, sip_uri_user=endpoint.sip_uri_user)
            account = phone_subentry_by_endpoint_id(entry, identity) if entry is not None else None
            metadata.pop("photo", None)
            store = getattr(runtime, "contacts", None)
            if account is not None and store is not None and (photo := store.fallback_photo("sip_account", identity)):
                metadata["photo"] = photo
            if account is not None and account.data.get('video_enabled') is False:
                metadata.update(configured_video_enabled=False, sip_video_codec='')
            if endpoint.supports_ha_client:
                metadata.update(_ha_client_metadata(runtime, endpoint, row))
        else:
            # Explicit static phone metadata may declare its account context.
            # Unknown contacts never become phones because of a URI or label.
            kind = row.reference.endpoint_kind or "contact"
            if kind not in {"esphome", "browser", "sip_account"} or not (
                    row.reference.endpoint_id and metadata.get("account_id")):
                kind = "contact"
            identity = row.reference.endpoint_id or f"contact:{row.id}"
        # Listing preferences never remove a route from the PBX.
        viewers = ()
        linked_contact_id, aliases = "", ()
        if metadata.get("contact_source") and visibility:
            contact = runtime.contacts.manual_contact(row.id)
            if contact and (labels := number_labels(contact)):
                metadata["number_labels"] = labels
            if contact and contact.share_override == "share" and contact.has_directory_target():
                viewers = contact.visible_to
        elif owners and (owner := destination_owner(row, owners)):
            if kind == "sip_account":
                linked = runtime.contacts.contact_for_account(entry.entry_id, owner)
                if linked:
                    linked_contact_id = linked.id
                    main, by_name = person_account(entry, linked)
                    if main == owner:
                        extension = PersonRoute.EXTENSION.address(linked.name)
                        aliases = (linked.name, extension) if by_name else (extension,)
                    # The same label on an account must not answer for a person who is called elsewhere.
                    row = replace(row, name_is_label=same_route_name(row.name, linked.name)
                                  and (by_name or linked.has_route() or bool(book and book.is_shared(linked))))
            mode = visibility(owner)
            metadata["directory_destination"] = True
            viewers = runtime.contacts.destination_viewers(owner)
            if mode != "quick":
                metadata["quick_dial"] = False
            if mode == "hidden" or viewers:
                metadata["directory_shared"] = False
        reference = replace(row.reference, endpoint_id=str(identity), endpoint_kind=kind)
        listing = metadata.get("directory_destination") or metadata.get("contact_source")
        revision = runtime.contacts.revision if visibility and listing else ""
        result.append(replace(row, metadata=metadata, ha_bridge=bridge, reference=reference,
            visible_to=viewers, listing_revision=revision,
            linked_contact_id=linked_contact_id, person_aliases=aliases,
            account_username=row.id if kind in {"esphome", "browser", LEGACY_ACCOUNT_CARD_MODE, "sip_account"} else ""))
    return result


async def async_refresh_directory(hass, *, peers=None, registered=None, prepare_peers=None):
    """Publish only while the runtime and latest refresh still own the result."""
    from .peer_snapshot import async_build_peer_snapshot
    from ..configuration.config import async_advertise_host
    from .entries import registered_roster_entries

    runtime = require_runtime_data(hass)
    if runtime.directory is None:
        runtime.directory = PhoneDirectory()
    directory = runtime.directory
    if directory.closed:
        return None
    generation = directory.begin_refresh()
    if peers is None:
        peers = await async_build_peer_snapshot(hass)
    if (runtime_data(hass) is not runtime or runtime.directory is not directory
            or not directory.owns_refresh(generation)):
        return None
    if prepare_peers is not None:
        peers = prepare_peers(peers)
    if registered is None:
        registered = registered_roster_entries(hass)
    book = directory.contact_book
    entries = compose_directory_entries(hass, peers, registered)
    host = str(runtime.transport_config.get("advertise_host") or "")
    if not host:
        host = next((peer.host for peer in peers if peer.is_ha and peer.host), "") or await async_advertise_host(hass)
    if (runtime_data(hass) is not runtime or runtime.directory is not directory
            or not directory.owns_refresh(generation) or book is not directory.contact_book):
        return None
    directory.advertise_host = host
    directory.replace(entries, refresh_generation=generation)
    store = getattr(runtime, "contacts", None)
    if book is not None and store and store.quick.legacy:
        from ..configuration.entry import config_entry
        from ..configuration.quick_contacts import migrate_quick

        migrate_quick(config_entry(hass))
    return directory.snapshot()


def directory_user(directory, row):
    """Return the public SIP identity exposed to directory clients."""
    if row.addressing.managed_account and not row.addressing.application:
        return row.id
    return next(directory.dial_users(row), "")


def directory_uri(hass, row):
    """Return a canonical PBX address while retaining the row's call policy."""
    from ...core.sip import SipUri
    from ...pbx.plan.directory_aliases import contact_key_reference

    runtime = require_runtime_data(hass)
    host = runtime.transport_config.get("advertise_host") or getattr(runtime.directory, "advertise_host", "")
    if not host:
        return ""
    if contact_key_reference(row) or row.addressing.application:
        user = directory_user(runtime.directory, row)
    else:
        user = row.id
    return str(SipUri(user, host, int(runtime.transport_config["sip_port"]))) if user else ""


def directory_number_uri(hass, number: str) -> str:
    """A PBX address that dials ``number`` through HA, or ``""`` without a host."""
    from ...core.sip import SipUri
    from ...pbx.contacts.numbers import dialable

    runtime = require_runtime_data(hass)
    host = runtime.transport_config.get("advertise_host") or getattr(runtime.directory, "advertise_host", "")
    user = dialable(number)
    if not host or not user:
        return ""
    return str(SipUri(user, host, int(runtime.transport_config["sip_port"])))


def application_routing_snapshot(runtime, saved_peers, saved_entries):
    """Resolve saved declarations against the current account/Contact projection."""
    directory = runtime.directory
    entries = (routing_snapshot(runtime, entries=saved_entries)
               if directory is not None and not directory.closed else list(saved_entries))
    phone_kinds = {"sip_account", "esphome", "browser", LEGACY_ACCOUNT_CARD_MODE}
    retired = {entry.id.casefold() for entry in saved_entries
               if entry.addressing.managed_account
               and runtime.endpoints.get(entry.reference.endpoint_id) is None}
    entries = [entry for entry in entries if entry.id.casefold() not in retired
               and (not entry.addressing.managed_account
                    or runtime.endpoints.get(entry.reference.endpoint_id) is not None)]
    # Physical peers are discovery inputs, not a Contact cache. Their current
    # routes and capabilities now come from the registrar overlay above.
    peers = [peer for peer in saved_peers if peer.endpoint_kind not in phone_kinds]
    return peers, entries


def roster_from_peers(hass: HomeAssistant, peers: list[Peer], registered_entries: list[RosterEntry]) -> list[RosterEntry]:
    """Share canonical identities without caching a call's Contact selection."""
    runtime = runtime_data(hass)
    if runtime is not None and runtime.directory is not None and not runtime.directory.closed:
        return compose_directory_entries(hass, peers, registered_entries)
    return assemble_directory_entries(hass, peers, registered_entries)


def contact_lookup(hass: HomeAssistant, source_endpoint_id: str = ""):
    """Bind phonebook names to the contacts the calling account may see."""
    from ..configuration.destination_visibility import viewer_id
    from ..configuration.entry import config_entry

    directory = getattr(runtime_data(hass), "directory", None)
    if directory is None or directory.closed:
        return None
    return partial(directory.contact_destination, viewer=viewer_id(config_entry(hass), source_endpoint_id))
