# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Versioned contact files. Only panel contacts enter the ordinary import path."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import json
from typing import Any

import voluptuous as vol

from ...pbx.contacts.book import ldap_contact_uid
from ...pbx.contacts.documents import read_document
from ...pbx.contacts.model import MANUAL_SOURCE, Contact, normalize_email
from ...pbx.contacts.portable import export_contacts, portable_sip_uris
from ...pbx.contacts.vcard import ParsedCard
from .panel_directory import DIRECTORY_SOURCE, PanelRow

FORMAT = "voip_stack.contacts"
VERSION = 1

# File categories belong to the directory format, independent of how a call is delivered.
_EXPORT_SCOPES = {"address_book": "contacts", "sip_account": "accounts"}

# Separate allowlists for editable records and references. In particular, never
# serialize a config subentry, a device binding, a photo capability or a DAV UID.
_TEXT = vol.All(str, vol.Length(max=2048))
_ID = vol.All(str, vol.Length(min=1, max=1024))
_NUMBER = {"raw": _TEXT, "label": _TEXT, "preferred": bool}
_MANUAL = {
    "source_id": MANUAL_SOURCE, "id": _ID, "name": _TEXT, "organization": _TEXT,
    vol.Optional("email"): _TEXT,
    "extension": _TEXT, "numbers": [_NUMBER], "sip_uris": [_TEXT], "categories": [_TEXT],
    "share_override": vol.In(("inherit", "share", "hide")), "enabled": bool,
}
_CREATE_KEYS = {"source", "kind", "id", "name", "extension", "enabled", "settings"}
_REFERENCE = {
    "source": vol.In(("subentry", DIRECTORY_SOURCE, "synced")),
    "kind": vol.In(("address_book", "native", "sip_device", "media", "automation", "sip_account",
                    "ring_group", "conference", "paging", "queue", "assist", "service", "group")),
    "id": _ID, "name": _TEXT, "extension": _TEXT, "enabled": bool, "shared": bool,
    vol.Optional("email"): normalize_email,
    "numbers": [_TEXT], "sip_uris": [_TEXT], "categories": [_TEXT],
    "settings": {
        vol.Optional("media_player"): _TEXT,
        vol.Optional("timeout"): vol.Any(int, float),
        vol.Optional("fallback_destination"): _TEXT,
        vol.Optional("members"): [_ID],
        vol.Optional("two_way"): bool,
    },
}
_DOCUMENT = vol.Schema(
    {"format": FORMAT, "version": VERSION, "contacts": [_MANUAL], "references": [_REFERENCE]},
    required=True, extra=vol.PREVENT_EXTRA,
)


def export_scope(kind: str) -> str:
    """Classify panel rows and imported references with the same file vocabulary."""
    return _EXPORT_SCOPES.get(kind, "services")


def _settings(row: PanelRow, data: Mapping, selected: set[str]) -> dict[str, Any]:
    """Only take attributes relevant to this destination, never arbitrary metadata."""
    if row.kind == "media":
        target = str((data.get("metadata") or {}).get("media_target") or data.get("media_player") or "")
        if target.startswith(("media.", "media_player.")):
            return {"media_player": target.replace("media.", "media_player.", 1)}
    if row.kind == "automation":
        meta = data.get("metadata") or {}
        timeout = meta.get("automation_timeout")
        fallback = meta.get("fallback_destination") or ""
        if isinstance(timeout, (int, float)):
            # An out-of-selection or private fallback must not leak its route
            # or silently turn into an automation with no fallback.
            if fallback and fallback not in selected:
                return {"timeout": timeout}
            return {"timeout": timeout, "fallback_destination": fallback}
    if row.kind in ("ring_group", "queue", "conference", "paging"):
        settings = {"members": [identity for identity in data.get("members", ()) if identity in selected]}
        if row.kind == "paging":
            settings["two_way"] = bool(data.get("two_way", False))
        return settings
    return {}


def _scope(rows: Iterable[PanelRow]) -> set[str]:
    return {key for row in rows if row.contact.source_id in (MANUAL_SOURCE, "subentry", DIRECTORY_SOURCE)
            for key in (row.contact.id, row.contact.name, row.contact.extension, row.route) if key}


def reference(row: PanelRow, subentries: Mapping, selected: set[str]) -> dict[str, Any]:
    contact = row.contact.portable_copy()
    synced = row.kind == "address_book"
    owner = subentries.get(row.subentry_id)
    return {
        "source": "synced" if synced else contact.source_id,
        "id": ldap_contact_uid(contact) if synced else contact.id,
        "kind": row.kind, "name": contact.display_name(), "extension": contact.extension,
        **({"email": contact.email} if synced and contact.email else {}),
        "enabled": contact.enabled, "shared": row.shared,
        "numbers": [number.raw for number in contact.numbers],
        "sip_uris": list(portable_sip_uris(contact.sip_uris)),
        "categories": sorted(contact.categories),
        "settings": _settings(row, owner.data, selected) if owner is not None else {},
    }


def _manual_record(contact: Contact) -> dict[str, Any]:
    contact = contact.portable_copy()
    return {
        "source_id": MANUAL_SOURCE, "id": contact.id, "name": contact.name,
        "organization": contact.organization, "extension": contact.extension,
        **({"email": contact.email} if contact.email else {}),
        "numbers": [{"raw": n.raw, "label": n.label, "preferred": n.preferred} for n in contact.numbers],
        "sip_uris": list(portable_sip_uris(contact.sip_uris)),
        "categories": sorted(contact.categories), "enabled": contact.enabled,
        "share_override": contact.share_override,
    }


def export_file(rows: list[PanelRow], fmt: str, subentries: Mapping,
                suggestions: list[dict] | None = None) -> str:
    """Serialize a single filtered snapshot outside the event loop."""
    if fmt != "json":
        return export_contacts(((row.contact, row.kind) for row in rows), fmt)
    selected = _scope(rows)
    contacts, references = [], []
    for row in rows:
        if row.contact.source_id == MANUAL_SOURCE:
            contacts.append(_manual_record(row.contact))
        else:
            references.append(reference(row, subentries, selected))
    document = {"format": FORMAT, "version": VERSION, "contacts": contacts, "references": references}
    if suggestions is not None:
        document.update(version=2, suggestions=suggestions)
    return json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2)


def extension_suggestions(rows: list[PanelRow]) -> list[dict]:
    """Only explicit migration files can suggest a number, never a local account ID."""
    extensions = {r.subentry_id: r.contact.extension for r in rows
                  if export_scope(r.kind) == "accounts" and r.contact.extension and r.subentry_id}
    return [
        {"contact": c.id if c.has_directory_target() else "", "name": c.name,
         "extension": extensions[link.subentry_id]}
        for row in rows if (c := row.contact).source_id == MANUAL_SOURCE and c.name
        for link in c.account_links if link.subentry_id in extensions
    ]


def _key(record: dict) -> tuple[str, str, str]:
    return record["source"], record["kind"], record["id"].casefold()


def read_file(content: str) -> tuple[list[Contact], list[dict], list[dict]]:
    """Do not fall back to a general-purpose roster when the format is unknown."""
    raw = read_document(content)
    if not isinstance(raw, dict) or type(raw.get("version")) is not int:
        raise ValueError("Invalid contact version")
    suggestions = []
    if raw["version"] == 2:
        suggestions = vol.Schema(vol.All([{
            vol.Required("contact"): _TEXT,
            vol.Required("name"): _ID,
            vol.Required("extension"): vol.All(str, vol.Match(r"^[0-9]{1,64}\Z")),
        }], vol.Length(max=5000)))(raw.pop("suggestions", None))
        raw["version"] = VERSION
    document = _DOCUMENT(raw)
    contacts = [Contact.from_dict(record) for record in document["contacts"]]
    references = document["references"]
    if len({c.id.casefold() for c in contacts}) != len(contacts) or len({_key(r) for r in references}) != len(references):
        raise ValueError("Duplicate record")
    names = {c.id: c.name for c in contacts}
    numbers = {r["extension"] for r in references if export_scope(r["kind"]) == "accounts"}
    for hint in suggestions:
        if hint["extension"] not in numbers or (hint["contact"] and names.get(hint["contact"]) != hint["name"]):
            raise ValueError("Invalid extension suggestion")
    return contacts, references, suggestions


def review_references(
    records: list[dict], incoming: list[Contact], current: list[PanelRow], subentries: Mapping,
    can_add: Callable[[dict], bool],
) -> list[dict]:
    """Compare by source and stable identity, never by display name alone."""
    selected = {key for r in records if r["source"] != "synced"
                for key in (r["id"], r["name"], r["extension"]) if key}
    included = {_key(r) for r in records}
    selected.update(row.route for row in current if row.route and
                    (row.contact.source_id, row.kind, row.contact.id.casefold()) in included)
    selected.update(key for c in incoming for key in (c.id, c.name, c.extension) if key)
    existing = {}
    for row in current:
        if row.contact.source_id != MANUAL_SOURCE:
            item = reference(row, subentries, selected)
            existing[_key(item)] = item
    result = []
    for record in records:
        local = existing.get(_key(record))
        status = "missing" if local is None else "matched" if local == record else "changed"
        preview = {k: record[k] for k in ("kind", "name", "extension", "sip_uris")}
        preview["numbers"] = [{"raw": raw} for raw in record["numbers"]]
        preview["status"] = status
        if status == "missing" and record["source"] == "subentry" and record["kind"] in ("media", "automation"):
            payload = {key: record[key] for key in _CREATE_KEYS}
            if can_add(payload):
                preview.update(record=payload, can_create=True)
        result.append(preview)
    return result


def review_portable(cards: list[ParsedCard], current: list[PanelRow]) -> list[dict]:
    """Keep managed rows out of manual imports even when another PBX exported them."""
    local = {ldap_contact_uid(row.contact): row for row in current if row.contact.source_id != MANUAL_SOURCE}
    result = []
    for card in cards:
        row = local.get(card.voip_reference)
        name = card.name or card.organization or (card.numbers[0].raw if card.numbers else "")
        status = "missing"
        if row is not None:
            c = row.contact
            matches = (
                row.kind == card.voip_kind and name == c.display_name() and c.extension == card.extension
                and c.organization == card.organization and c.email == card.email
                and [(n.raw, n.label, n.preferred) for n in c.numbers] ==
                [(n.raw, n.label, n.preferred) for n in card.numbers]
                and tuple(portable_sip_uris(c.sip_uris)) == card.sip_uris
                and c.categories == card.categories
            )
            status = "matched" if matches else "changed"
        result.append({
            "kind": card.voip_kind, "name": name, "extension": card.extension,
            "numbers": [{"raw": n.raw} for n in card.numbers], "sip_uris": list(card.sip_uris), "status": status,
        })
    return result
