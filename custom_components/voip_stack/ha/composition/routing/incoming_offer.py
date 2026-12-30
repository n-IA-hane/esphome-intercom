"""Resolve a ringing presentation once, without changing the admitted source."""

from __future__ import annotations

from ....pbx.dial.offers import IncomingPresentation
from ....pbx.plan.directory import GroupKind
from ....pbx.plan.routing import RouteAction
from ...configuration.account_records import phone_subentry_by_endpoint_id
from ...configuration.entry import config_entry
from ...configuration.group_records import group_records
from ...configuration.ringtones import ringtone_profile
from ...runtime.entry import require_runtime_data
from ...runtime.media_references import audio_reference


def _current_group(entry, decision, queue_offer):
    """Only a live queue attempt or an explicitly selected ring group qualifies."""
    if entry is None or decision.action is not RouteAction.GROUP or decision.account is not None:
        return {}
    if queue_offer is not None:
        return group_records(entry, "queue").get(queue_offer.queue_id, {})
    group = decision.entry.group if decision.entry is not None else None
    if group is not None and group.kind is GroupKind.RING and group.identity:
        return group_records(entry, "ring").get(group.identity, {})
    return {}


def incoming_presentation(hass, invite, source_endpoint_id, decision, queue_offer) -> IncomingPresentation:
    """Use the retained peer and this destination, never a previous Dial or fallback."""
    runtime = require_runtime_data(hass)
    entry = config_entry(hass)
    group = _current_group(entry, decision, queue_offer)
    number = invite.routing_caller
    name = invite.caller or number
    label = group.get("caller_label")
    if label:
        name = f"{name} - {label}" if group.get("caller_label_position") == "after" else f"{label} - {name}"

    contact = None
    admitted = None
    phone = None
    trunk = {}
    # A retained media source can carry caller details without SIP ingress.
    # Only an explicitly admitted trunk supplies a provider identity.
    if getattr(invite, "received_via_trunk", False):
        # The admitted URI already respects Privacy. A raw provider header
        # can contain a withheld number or a different person's display name.
        directory = runtime.directory
        if hasattr(invite, "caller_contact"):
            admitted = invite.caller_contact
            if admitted and (admitted.number != number or admitted.name != invite.caller
                             or not admitted.current(directory)):
                admitted = None
        elif directory is not None and not directory.closed:
            # A retained outbound dialog has no incoming INVITE admission.
            matched_name, candidate = directory.identify_caller(number)
            if matched_name == invite.caller:
                admitted = candidate
        # A retained outbound trunk dialog has no incoming provider policy.
        if getattr(invite, "caller_uri", None) is not None:
            trunk = runtime.trunk_configs.get(invite.trunk_id, {}) if invite.trunk_id else runtime.trunk_config
    elif source_endpoint_id:
        # Only the retained local account can supply the number shown in HA.
        # SIP keeps the admitted URI user even when the extension differs.
        source = runtime.endpoints.get(source_endpoint_id)
        if source is not None and source.extension:
            number = source.extension
        if entry is not None and runtime.contacts is not None:
            phone = phone_subentry_by_endpoint_id(entry, source_endpoint_id)
            if phone is not None:
                contact = runtime.contacts.contact_for_account(entry.entry_id, phone.subentry_id)

    # Keep the private SIP hint independent of each account's directory visibility.
    same_source = source_endpoint_id and source_endpoint_id == getattr(invite, "identified_source_endpoint_id", "")
    icon = getattr(invite, "caller_icon_uri", "") if same_source or getattr(invite, "received_via_trunk", False) else ""
    photo_ref = admitted.key if admitted and admitted.has_photo else None
    if contact and contact.enabled and contact.photo:
        if phone and not contact.has_directory_target():
            photo_ref = ("sip_account", phone.subentry_id)
        else:
            photo_ref = (contact.source_id, contact.id)
    ringtone_id = admitted.ringtone_id if admitted else ""
    if contact and contact.enabled:
        ringtone_id = contact.ringtone_id
    for identity in (ringtone_id, group.get("ringtone_id"), trunk.get("ringtone_id")):
        if profile := ringtone_profile(entry, identity):
            ringtone = audio_reference(hass, profile["media"])
            return IncomingPresentation(name, number, ringtone, profile["alert_info"], photo_ref, caller_icon_uri=icon,
                                        caller_contact=admitted)
    return IncomingPresentation(name, number, caller_photo_ref=photo_ref, caller_icon_uri=icon, caller_contact=admitted)
