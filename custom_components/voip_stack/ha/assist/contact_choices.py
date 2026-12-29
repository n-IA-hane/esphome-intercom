"""Resolve a named contact to one published, authorized voice destination."""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import chain

from ...pbx.contacts.model import MANUAL_SOURCE
from ...pbx.plan.phone_directory import PhoneDirectory
from ...pbx.plan.roster import RosterError
from ...pbx.plan.router import looks_public_number
from ..contacts.projection import public_number_choices

NUMBER_TYPES = ("home", "mobile", "work", "extension")
_KIND = {"cell": "mobile"}
_FORMS = {
    "it": {
        "home": ("a casa", "casa"),
        "mobile": ("al cellulare", "cellulare", "sul cellulare"),
        "work": ("in ufficio", "ufficio", "al lavoro"),
        "extension": ("all'interno", "interno", "l'interno"),
    },
    "en": {
        "home": ("at home", "home"),
        "mobile": ("on mobile", "mobile", "cell", "cell phone", "on the mobile"),
        "work": ("at work", "work", "office", "at the office"),
        "extension": ("on the extension", "extension", "the extension"),
    },
}


def _normalized(text):
    return " ".join(text.casefold().replace("\u2019", "'").strip(" .!?,").split())


def _qualified(name):
    for forms in _FORMS.values():
        for kind, answers in forms.items():
            for answer in answers:
                if name.endswith(" " + answer):
                    return name.removesuffix(" " + answer), kind
    return name, ""


@dataclass(frozen=True, slots=True)
class NumberQuestion:
    """Only the next turn on this call can complete this choice."""

    name: str
    language: str
    choices: tuple[str, ...]
    directory: PhoneDirectory
    revision: str

    def complete(self, reply):
        book = self.directory.contact_book
        if self.directory.closed or getattr(book, "revision", "") != self.revision:
            return reply
        forms = _FORMS[self.language]
        for kind in self.choices:
            answers = forms[kind]
            if kind == "extension" and "work" not in self.choices:
                answers += forms["work"]
            if _normalized(reply) in answers:
                command = "chiama il contatto" if self.language == "it" else "call the contact"
                return f"{command} {self.name} {forms[kind][0]}"
        return reply


@dataclass(frozen=True, slots=True)
class ContactChoice:
    name: str
    destination: str = field(default="", repr=False)
    kind: str = ""
    error: str = ""
    choices: tuple[str, ...] = ()

    def feedback(self):
        return {"error": self.error, "target": self.name, "number_type": self.kind,
                "choices": list(self.choices)}


def _matches(title, name):
    candidate = _normalized(title)
    return candidate == name or (" " not in name and candidate.startswith(name + " "))


def _public_line(directory, row):
    if not (row.addressing.managed_account and row.metadata.get("directory_destination")
            and directory.listing_current(row)):
        return ""
    try:
        line = directory.resolve(row.account_username)
    except RosterError:
        return ""
    return row.account_username if line and line.reference.endpoint_id == row.reference.endpoint_id else ""


def contact_choice(directory, entries, spoken, requested="", *, viewer, allowed, literal=False):
    """Match one visible person and offer only that person's published numbers and lines."""
    if directory is None or directory.closed:
        return None
    name = _normalized(spoken)
    if not name or not name[0].isalpha() or any(ch in name for ch in ":@*#+/"):
        return None
    base, suffix = (name, "") if literal else _qualified(name)
    book = directory.contact_book
    cards = chain(book.shared(), book.personal(viewer)) if book else ()
    visible = [row for row in entries if row.enabled and directory.listing_current(row)
               and (viewer in row.visible_to if row.visible_to else row.metadata.get("directory_shared", True))]
    named = [row for row in visible if _matches(row.display_name, base)
             or _normalized(row.account_username or "") == base]
    owners = {row.linked_contact_id for row in named if row.linked_contact_id and _public_line(directory, row)}
    # Manual directory-only cards are published as imported. The private
    # linkage belongs to a visible SIP row, never to a similar display name.
    def local_id(card):
        return card.id if card and card.source_id in (MANUAL_SOURCE, "imported") else ""

    matches = [card for card in cards if local_id(card) in owners or _matches(card.display_name(), base)]
    if not matches and not (requested or suffix):
        return None
    if len(matches) > 1:
        return ContactChoice(spoken, error="ambiguous_contact")
    contact = matches[0] if matches else None
    if suffix and requested and requested != suffix:
        return ContactChoice(spoken, error="ambiguous_number")
    requested = requested or suffix
    linked_id = local_id(contact)
    if linked_id:
        rows = [r for r in visible if r.linked_contact_id == linked_id]
    else:
        rows = named if not contact else []
    if any(row not in rows and not (linked_id and row.id == linked_id
            and row.metadata.get("contact_source") == MANUAL_SOURCE) for row in named):
        return ContactChoice(spoken, error="ambiguous_contact")
    lines = {account: row for row in rows if (account := _public_line(directory, row))}
    if not contact and not lines:
        return None
    if not contact and len(lines) > 1:
        return ContactChoice(spoken, error="ambiguous_contact")
    title = contact.display_name() if contact else next(iter(lines.values())).display_name
    destinations = dict.fromkeys(lines, "extension")
    preferred = ""
    labels = set()
    for number, label, explicit in public_number_choices(contact) if contact else ():
        kind = _KIND.get(label, label)
        labels.add(kind)
        # A TEL entry can be the extension of a linked phone. Keep its label
        # and preference but dial the account exactly once, even without a trunk.
        local = [r for r in entries if linked_id and r.linked_contact_id == linked_id
                 and number in (r.extension, r.account_username)]
        if local:
            if len(local) != 1 or local[0].account_username not in lines:
                continue
            target = local[0].account_username
        elif looks_public_number(number) and allowed(number):
            target = number
        else:
            continue
        destinations[target] = kind
        if explicit:
            preferred = target
    if not destinations and not requested and not labels:
        return None  # Preserve ordinary SIP-only contacts.

    def chosen(target):
        return ContactChoice(title, target, "extension" if target in lines else destinations[target])

    if preferred and (not requested or destinations[preferred] == requested):
        return chosen(preferred)
    kinds = tuple(k for k in NUMBER_TYPES if k in destinations.values())
    if requested:
        # Never substitute an extension for a blocked work line or missing mobile.
        if requested == "work" and "work" not in labels and lines:
            requested = "extension"
        selected = (list(lines) if requested == "extension" else
                    [value for value, label in destinations.items() if label == requested])
        if not selected:
            if requested in labels:
                return ContactChoice(title, error="destination_not_allowed")
            return ContactChoice(title, kind=requested, error="contact_number_missing", choices=kinds)
        if len(selected) != 1:
            return ContactChoice(title, kind=requested, error="ambiguous_number")
        return chosen(selected[0])
    if not destinations:
        return ContactChoice(title, error="destination_not_allowed")
    if len(destinations) == 1:
        return chosen(next(iter(destinations)))
    if len(kinds) < 2:
        return ContactChoice(title, error="ambiguous_number")
    return ContactChoice(title, error="contact_number", choices=kinds)
