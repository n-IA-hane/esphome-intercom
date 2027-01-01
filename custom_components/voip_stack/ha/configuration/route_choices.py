# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One list of the destinations a phone can use when it forwards or cannot answer."""

from __future__ import annotations

from ...pbx.account.phone_policy import DestinationKind, PhoneDestination
from ...pbx.plan.phone_directory import directory_destination_kind
from ...pbx.plan.roster import RosterError
from .account_records import linked_contact, phone_endpoint_id, phone_subentries
from .form_fields import phone_route_value
from .linked_numbers import linked_numbers
from .quick_contacts import choices as directory_choices

RULES = (("forward", "always"), ("busy", "busy"), ("unavailable", "unavailable"), ("no_answer", "no_answer"))
# The last rule acts on calls the account makes. The editor shows it with the external-call permission.
ACCOUNT_RULES = (*RULES, ("external_blocked", "external_blocked"))


def _choice(section, kind, name, detail, action, destination, **extra):
    return {"id": phone_route_value(destination), "section": section, "kind": kind, "name": name,
            "detail": detail, "action": action, "target": destination.target, **extra}


def _mask(item, private):
    """Tell two private numbers apart without publishing either one."""
    return "··· " + "".join(c for c in item.number if c.isdecimal())[-3:] if private and item.private else item.raw


def _rows(directory, viewer, contact, everything):
    """Hidden accounts stay hidden, except from the same person and the administrator."""
    for row in directory.snapshot():
        if not (row.enabled and directory.listing_current(row) and row.metadata.get("directory_destination")):
            continue
        if (everything or row.metadata.get("directory_shared", True) or viewer in row.visible_to
                or (contact is not None and row.linked_contact_id == contact.id)):
            yield row


def route_choices(entry, subentry_id, *, admin=False, contacts=False):
    """Accounts, services, linked numbers and mailboxes, in the order they are shown.

    ``contacts`` adds the phonebook for editors without a remote search.
    """
    runtime = getattr(entry, "runtime_data", None)
    account = entry.subentries.get(subentry_id) if subentry_id else None
    contact = linked_contact(entry, account)
    directory = getattr(runtime, "directory", None)
    result, phonebook, listed = [], [], set()
    if directory is not None:
        rows = tuple(_rows(directory, subentry_id, contact, admin))
        for item in directory_choices(entry, subentry_id, destinations=rows, include_all=True,
                                      selected=None if contacts else ()):
            number = item["extension"] or item["number"]
            target = item.get("endpoint_id") or number or item["sip_uri"] or item["name"]
            if not target:
                continue
            section = "phonebook" if item["kind"] == "contact" else "accounts"
            (phonebook if section == "phonebook" else result).append(_choice(
                section, item["kind"], item["name"], number or item["sip_uri"], "forward",
                PhoneDestination(DestinationKind.CONTACT, target),
                **({"endpoint_id": item["endpoint_id"]} if item.get("endpoint_id") else {})))
            listed.add(item.get("endpoint_id"))
    result.sort(key=lambda row: ("endpoint_id" not in row, row["name"].casefold(), row["detail"]))
    result.extend(_choice("numbers", item.kind, "", _mask(item, not admin), "number",
                          PhoneDestination(DestinationKind.MOBILE, item.number_id))
                  for item in linked_numbers(entry, runtime, subentry_id).values())
    own = {"section": "voicemail", "kind": "voicemail", "name": "", "detail": "", "action": "voicemail", "target": "",
           "id": phone_route_value(PhoneDestination(DestinationKind.VOICEMAIL, "own"), ("own",)), "own": True}
    if account is not None and not (account.data.get("voicemail") or {}).get("enabled"):
        own["disabled"] = True
    mailboxes = []
    for row in phone_subentries(entry):
        identity = phone_endpoint_id(row)
        if (row.subentry_id == subentry_id or not row.data.get("enabled", True)
                or not (row.data.get("voicemail") or {}).get("enabled") or not (admin or identity in listed)):
            continue
        mailboxes.append(_choice("voicemail", "voicemail", row.data.get("name") or row.title or identity,
                                 row.data.get("extension") or "", "voicemail",
                                 PhoneDestination(DestinationKind.VOICEMAIL, identity)))
    mailboxes.sort(key=lambda row: row["name"].casefold())
    return [*result, own, *mailboxes, *phonebook]


def route_rule(entry, own_targets, destination, choices, *, viewer=""):
    """Describe one saved destination, including one that is no longer offered."""
    if destination is None:
        return None
    # The account editor also opens while the integration is not running.
    runtime = getattr(entry, "runtime_data", None)
    endpoints, directory = getattr(runtime, "endpoints", None), getattr(runtime, "directory", None)
    identity = phone_route_value(destination, own_targets)
    if destination.kind is DestinationKind.HANGUP:
        return {"id": identity, "kind": "hangup", "name": "", "detail": ""}
    match = next((row for row in choices if row["id"] == identity), None)
    if match is None and destination.kind is DestinationKind.CONTACT:
        # Older rules may name an extension, a login or a display name.
        endpoint = endpoints.by_username(destination.target) if endpoints is not None else None
        wanted = endpoint.endpoint_id if endpoint is not None else destination.target
        match = next((row for row in choices if row["action"] == "forward"
                      and wanted in (row["target"], row["detail"], row["name"])), None)
    if match is not None:
        return {key: match[key] for key in ("id", "kind", "name", "detail", "own", "endpoint_id") if key in match}
    if destination.kind is DestinationKind.MOBILE:
        return {"id": identity, "kind": "missing_number", "name": "", "detail": ""}
    endpoint = endpoints.get(destination.target) if endpoints is not None else None
    if destination.kind is DestinationKind.VOICEMAIL:
        return {"id": identity, "kind": "voicemail", "detail": "",
                "name": endpoint.name if endpoint is not None else destination.target}
    if endpoint is not None:
        return {"id": identity, "kind": "sip_account", "name": endpoint.name, "detail": endpoint.extension or ""}
    book = getattr(directory, "contact_book", None)
    if book is not None and (listed := book.listed_number(destination.target, viewer)):
        return {"id": identity, "kind": "contact", "name": listed[0].display_name(), "detail": listed[1]}
    try:
        row = directory.resolve(destination.target) if directory is not None else None
    except RosterError:
        row = None
    if row is not None and row.metadata.get("directory_shared", True):
        return {"id": identity, "kind": directory_destination_kind(row), "name": row.display_name,
                "detail": row.extension or row.number or ""}
    return {"id": identity, "kind": "sip" if "@" in destination.target or ":" in destination.target else "manual",
            "name": destination.target, "detail": ""}
