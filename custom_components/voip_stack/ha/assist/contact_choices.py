"""Resolve a named contact to one published, authorized voice destination."""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import chain

from ...pbx.contacts.book import linked_contact_id
from ...pbx.contacts.model import MANUAL_SOURCE
from ...pbx.plan.feature_address import PersonRoute
from ...pbx.plan.phone_directory import PhoneDirectory
from ...pbx.plan.roster import RosterError
from ...pbx.plan.router import looks_public_number
from ..contacts.projection import public_number_choices

NUMBER_TYPES = ("home", "mobile", "work", "extension", "fax", "other")
MOBILE_PROMPT = (
    " When several mobiles match, ask which one in phonebook order. "
    "Set mobile_position only for a mobile explicitly chosen by position, starting at one."
)
FIND_CONTACT_DESCRIPTION = (
    "Look up people in the phonebook by name, company, email address, extension or number. "
    "Each result lists the numbers by type. The default is what the name alone calls. "
    "Say a number or email address only when asked for it. "
    "To call or transfer, use the phone tool with the person's name, never with a number found here. "
    "If total is higher than the results shown, ask for the full name."
)
_FORMS = {
    "it": {
        "home": ("a casa", "casa"),
        "mobile": ("al cellulare", "cellulare", "sul cellulare"),
        "work": ("in ufficio", "ufficio", "al lavoro"),
        "extension": ("all'interno", "interno", "l'interno"),
        "fax": ("al fax", "fax"),
        "other": ("all'altro numero", "altro numero", "l'altro numero", "l'altro"),
    },
    "en": {
        "home": ("at home", "home"),
        "mobile": ("on mobile", "mobile", "cell", "cell phone", "on the mobile"),
        "work": ("at work", "work", "office", "at the office"),
        "extension": ("on the extension", "extension", "the extension"),
        "fax": ("on the fax", "fax", "the fax"),
        "other": ("on the other number", "other number", "the other number", "the other one"),
    },
}


def contact_fields():
    """Keep the internal call and transfer tools on the same vocabulary."""
    import probatio
    return {probatio.Optional("number_type"): probatio.In(NUMBER_TYPES),
            probatio.Optional("mobile_position"): probatio.All(int, probatio.Range(min=1, max=50))}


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
    mobile_count: int = 0

    def complete(self, reply):
        book = self.directory.contact_book
        if self.directory.closed or getattr(book, "revision", "") != self.revision:
            return reply
        forms = _FORMS[self.language]
        command = "chiama il contatto" if self.language == "it" else "call the contact"
        answer = _normalized(reply)
        if self.mobile_count:
            ordinals = ({"primo": 1, "secondo": 2, "terzo": 3, "ultimo": self.mobile_count}
                        if self.language == "it" else
                        {"first": 1, "second": 2, "third": 3, "last": self.mobile_count})
            word = (answer.removeprefix("il ").removeprefix("numero ") if self.language == "it"
                    else answer.removeprefix("the ").removeprefix("number "))
            position = int(word) if word.isdecimal() and len(word) <= 2 else ordinals.get(word, 0)
            if 1 <= position <= self.mobile_count:
                suffix = "al cellulare numero" if self.language == "it" else "on mobile number"
                return f"{command} {self.name} {suffix} {position}"
            return reply
        for kind in self.choices:
            if answer in forms[kind]:
                return f"{command} {self.name} {forms[kind][0]}"
        return reply


@dataclass(frozen=True, slots=True)
class ContactChoice:
    name: str
    destination: str = field(default="", repr=False)
    kind: str = ""
    error: str = ""
    choices: tuple[str, ...] = ()
    mobile_count: int = 0

    def feedback(self):
        return {"error": self.error, "target": self.name, "number_type": self.kind,
                "choices": list(self.choices), **({"mobile_count": self.mobile_count} if self.mobile_count else {})}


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


def contact_choice(directory, entries, spoken, requested="", *, viewer, allowed, literal=False, mobile_position=None):
    """Match one visible person and offer only that person's published numbers and lines."""
    if directory is None or directory.closed:
        return None
    name = _normalized(spoken)
    if not name or not name[0].isalpha() or any(ch in name for ch in ":@*#+/"):
        return None
    base, suffix = (name, "") if literal else _qualified(name)
    book = directory.contact_book
    visible = [row for row in entries if row.enabled and directory.listing_current(row)
               and (viewer in row.visible_to if row.visible_to else row.metadata.get("directory_shared", True))]
    visible_links = (r.linked_contact_id for r in visible if r.linked_contact_id and _public_line(directory, r))
    cards = [*book.shared(), *book.personal(viewer), *book.line_contacts(viewer, visible_links)] if book else []
    if suffix and any(_normalized(title) == name for title in chain(
            (row.display_name for row in visible), (card.display_name() for card in cards))):
        base, suffix = name, ""  # The whole phrase is somebody's saved name.
    named = [row for row in visible if _matches(row.display_name, base)
             or _normalized(row.account_username or "") == base]
    owners = {row.linked_contact_id for row in named if row.linked_contact_id and _public_line(directory, row)}
    matches = [card for card in cards if linked_contact_id(card) in owners or _matches(card.display_name(), base)]
    if not matches and not (requested or suffix):
        return None
    if len(matches) > 1:
        return ContactChoice(spoken, error="ambiguous_contact")
    contact = matches[0] if matches else None
    if suffix and requested and requested != suffix:
        return ContactChoice(spoken, error="ambiguous_number")
    requested = requested or suffix
    linked_id = linked_contact_id(contact) if contact is not None else ""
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
    # A person may have a separately named second handset. Preserve an
    # explicit line choice even when both accounts point to the same contact.
    if len(lines) > 1 and (requested == "extension" or (not requested and not _matches(title, base))):
        matched = [(user, row) for user, row in lines.items() if row in named]
        if len(matched) == 1:
            user, line = matched[0]
            return ContactChoice(line.display_name, user, "extension")
    destinations = dict.fromkeys(lines, "extension")
    # The name alone calls this person's SIP account unless an outside number was chosen.
    preferred = next((account for account, row in lines.items() if contact.name in row.person_aliases), "") if contact else ""
    labels = set()
    mobiles = []
    for number, label, explicit in public_number_choices(contact) if contact else ():
        kind = PersonRoute.of(label).value
        labels.add(kind)
        if kind == "mobile":
            # A change in the caller's permissions must not renumber the contact.
            mobiles.append(number)
        if looks_public_number(number) and allowed(number):
            destinations[number] = kind
            if explicit:
                preferred = number
    if not destinations and not requested and not labels:
        return None  # Preserve ordinary SIP-only contacts.

    def chosen(target):
        return ContactChoice(title, target, destinations[target])

    if mobile_position is not None:
        if (requested != "mobile" or type(mobile_position) is not int or not 1 <= mobile_position <= len(mobiles)
                or destinations.get(mobiles[mobile_position - 1]) != "mobile"):
            return ContactChoice(title, error="destination_not_allowed")
        return chosen(mobiles[mobile_position - 1])
    if preferred and (not requested or destinations[preferred] == requested):
        return chosen(preferred)
    kinds = tuple(k for k in NUMBER_TYPES if k in destinations.values())
    if requested:
        selected = [value for value, label in destinations.items() if label == requested]
        if not selected:
            if requested in labels:
                return ContactChoice(title, error="destination_not_allowed")
            return ContactChoice(title, kind=requested, error="contact_number_missing", choices=kinds)
        if len(selected) != 1:
            return ContactChoice(title, kind=requested, error="ambiguous_number",
                                 mobile_count=len(mobiles) if requested == "mobile" else 0)
        return chosen(selected[0])
    if not destinations:
        return ContactChoice(title, error="destination_not_allowed")
    if len(destinations) == 1:
        return chosen(next(iter(destinations)))
    if kinds == ("mobile",):
        return ContactChoice(title, kind="mobile", error="ambiguous_number", mobile_count=len(mobiles))
    if len(kinds) < 2:
        return ContactChoice(title, error="ambiguous_number")
    return ContactChoice(title, error="contact_number", choices=kinds)
