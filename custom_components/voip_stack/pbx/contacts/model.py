# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Contact records shared by every contact source."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache
import re
from typing import Any, Literal

MANUAL_SOURCE = "manual"

ShareOverride = Literal["inherit", "share", "hide"]
ShareMode = Literal["caller_id_only", "all", "categories"]

_PHOTO_ID = re.compile(r"[0-9a-f]{40}")
_EMAIL_ATOM = re.compile(r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+")
_DOMAIN_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


@lru_cache(maxsize=65536)
def dialable(raw: str) -> str:
    """Keep digits, ``*``, ``#`` and a ``+`` that opens the number.

    The ``+`` counts only when it is the first non-whitespace character,
    optionally after opening parentheses.
    """
    out: list[str] = []
    leading = True
    for ch in raw or "":
        if ch.isascii() and ch.isdigit() or ch in "*#":
            out.append(ch)
            leading = False
        elif ch == "+" and leading:
            out.append(ch)
            leading = False
        elif not (ch.isspace() or ch == "("):
            leading = False
    return "".join(out)


def normalize_email(value: object) -> str:
    """Accept an empty field or one plain mailbox, without names, lists or headers."""
    if not isinstance(value, str):
        raise ValueError("Email must be text")
    address = value.strip(" ")
    if not address:
        return ""
    local, _, domain = address.partition("@")
    if (
        len(address) > 254 or len(local) > 64 or "." not in domain
        or not all(_EMAIL_ATOM.fullmatch(atom) for atom in local.split("."))
        or not all(_DOMAIN_LABEL.fullmatch(label) for label in domain.split("."))
    ):
        raise ValueError("Enter a single email address")
    return address


def valid_photo_id(value: Any) -> bool:
    """True for a stored photo's content id: 40 lowercase hex characters."""
    return isinstance(value, str) and _PHOTO_ID.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class AccountLink:
    """Local reference to one HA phone subentry, independent of its SIP login."""

    entry_id: str
    subentry_id: str

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) and value and value == value.strip()
                   for value in (self.entry_id, self.subentry_id)):
            raise ValueError("An account link requires an entry and a phone")

    def to_dict(self) -> dict[str, str]:
        return {"entry_id": self.entry_id, "subentry_id": self.subentry_id}


@dataclass(frozen=True, slots=True)
class ContactNumber:
    raw: str
    e164: str = ""
    label: str = "other"
    preferred: bool = False
    # Local identity is deliberately not part of portable contact equality.
    number_id: str = field(default="", compare=False)
    private: bool = False
    # Native TEL identifiers belong solely to the synced partition. A selected
    # reference can outlive a change of value or a renumbered CLIENTPIDMAP.
    pids: tuple[str, ...] = field(default=(), repr=False)
    selected_ref: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class Contact:
    id: str
    source_id: str
    name: str
    organization: str = ""
    numbers: tuple[ContactNumber, ...] = ()
    sip_uris: tuple[str, ...] = ()
    extension: str = ""
    categories: frozenset[str] = frozenset()
    share_override: ShareOverride = "inherit"
    enabled: bool = True
    remote_uid: str = ""
    remote_etag: str = ""
    # Content id of the contact's stored photo, or "" for none.
    photo: str = ""
    account_links: tuple[AccountLink, ...] = ()
    # Existing manual contacts keep their routes and quick access on upgrade.
    quick_dial: bool = True
    directory_only: bool = False
    ringtone_id: str = ""
    visible_to: tuple[str, ...] = ()
    email: str = field(default="", repr=False)

    def number_by_id(self, number_id: str) -> ContactNumber | None:
        return next((n for n in self.numbers if number_id and n.number_id == number_id), None)

    def public_copy(self) -> Contact:
        """Strip private details and local settings before publishing a directory row."""
        if not (self.email or self.visible_to or self.ringtone_id or self.account_links
                or any(n.private or n.number_id or n.pids or n.selected_ref for n in self.numbers)):
            return self
        return replace(self, email="", account_links=(), ringtone_id="", visible_to=(),
                       numbers=tuple(replace(n, number_id="", pids=(), selected_ref="")
                                     for n in self.numbers if not n.private))

    def portable_copy(self) -> Contact:
        """Admin contact files may carry email alongside the public directory fields."""
        public = self.public_copy()
        return replace(public, email=self.email) if self.email else public

    def has_directory_target(self) -> bool:
        """An account-only card or a private mobile must not create another dial alias."""
        return bool(self.extension or self.sip_uris or any(not n.private for n in self.numbers))

    def has_route(self) -> bool:
        return not self.directory_only and self.has_directory_target()

    def retain_local_settings(self, previous: Contact) -> Contact:
        """Merge portable data without reassigning a rule to a different number."""
        private_keys = {n.e164 or n.raw for n in previous.numbers if n.private}
        available = [n for n in previous.numbers if not n.private]
        result: list[ContactNumber] = []
        for number in self.numbers:
            if (number.e164 or number.raw) in private_keys:
                continue
            match = next((old for old in available if old.raw == number.raw), None)
            if match is None and number.e164:
                match = next((old for old in available if old.e164 == number.e164), None)
            if match is not None:
                available.remove(match)
                number = replace(number, number_id=match.number_id)
            result.append(number)
        for index, old in enumerate(previous.numbers):
            if old.private:
                result.insert(index, old)
        if any(n.private and n.preferred for n in result):
            result = [n if n.private else replace(n, preferred=False) for n in result]
        return replace(self, numbers=tuple(result), email=self.email or previous.email,
                       account_links=previous.account_links,
                       quick_dial=previous.quick_dial, visible_to=previous.visible_to, directory_only=previous.directory_only and not self.extension,
                       ringtone_id=previous.ringtone_id)

    def display_name(self) -> str:
        if self.name:
            return self.name
        if self.organization:
            return self.organization
        return self.numbers[0].raw if self.numbers else ""

    def names_account(self) -> bool:
        """A linked person answers on SIP unless a public number is explicitly preferred."""
        return bool(self.account_links) and not any(n.preferred and not n.private for n in self.numbers)

    def use_linked_quick_dial(self) -> bool:
        """A linked card needs an explicit public preference for one-touch number dialing."""
        return (self.quick_dial and self.source_id == MANUAL_SOURCE and self.names_account()
                and any(not number.private for number in self.numbers))

    def default_number(self) -> ContactNumber | None:
        """The chosen public number, or the only one. Several without a choice have no default."""
        public = [n for n in self.numbers if not n.private]
        if chosen := next((n for n in public if n.preferred), None):
            return chosen
        return public[0] if len({n.e164 or n.raw for n in public}) == 1 else None

    def needs_number_choice(self) -> bool:
        """The name alone selects nothing: several public numbers, no default and no other address."""
        return bool(not self.sip_uris and self.default_number() is None
                    and any(not n.private for n in self.numbers))

    def preferred_number(self) -> ContactNumber | None:
        for number in self.numbers:
            if number.preferred:
                return number
        for number in self.numbers:
            if number.label == "cell":
                return number
        return self.numbers[0] if self.numbers else None

    def to_dict(self, *, synced_partition: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "source_id": self.source_id,
            "name": self.name,
            "organization": self.organization,
            **({"email": self.email} if self.email else {}),
            "numbers": [
                {
                    "raw": n.raw,
                    "e164": n.e164,
                    "label": n.label,
                    "preferred": n.preferred,
                    **({"number_id": n.number_id} if n.number_id else {}),
                    **({"pids": list(n.pids)} if synced_partition and n.pids else {}),
                    **({"private": True} if n.private else {}),
                }
                for n in self.numbers
            ],
            "sip_uris": list(self.sip_uris),
            "extension": self.extension,
            "categories": sorted(self.categories),
            "share_override": self.share_override,
            "enabled": self.enabled,
            "remote_uid": self.remote_uid,
            "remote_etag": self.remote_etag,
            "photo": self.photo,
            **({"visible_to": list(self.visible_to)} if self.visible_to else {}),
            **({"quick_dial": False} if not self.quick_dial else {}),
            **({"directory_only": True} if self.directory_only else {}),
            **({"ringtone_id": self.ringtone_id} if self.ringtone_id else {}),
            **({"account_links": [link.to_dict() for link in self.account_links]} if self.account_links else {}),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, synced_partition: bool = False) -> Contact:
        viewers = raw.get("visible_to", ())
        if not isinstance(viewers, (list, tuple)) or not all(isinstance(v, str) and v for v in viewers):
            raise ValueError("Invalid directory audience")
        return cls(
            visible_to=tuple(viewers),
            id=str(raw["id"]),
            source_id=str(raw["source_id"]),
            name=str(raw.get("name", "")),
            organization=str(raw.get("organization", "")),
            email=normalize_email(raw.get("email", "")),
            numbers=tuple(
                ContactNumber(
                    raw=str(n.get("raw", "")),
                    e164=str(n.get("e164", "")),
                    label=str(n.get("label", "other")),
                    preferred=bool(n.get("preferred", False)),
                    number_id=str(n.get("number_id") or ""),
                    pids=tuple(n["pids"]) if synced_partition and isinstance(n.get("pids"), list)
                        and all(isinstance(p, str) and re.fullmatch("[a-f0-9]{32}", p) for p in n["pids"]) else (),
                    private=bool(n.get("private", False)),
                )
                for n in raw.get("numbers") or ()
            ),
            sip_uris=tuple(str(u) for u in raw.get("sip_uris") or ()),
            extension=str(raw.get("extension", "")),
            categories=frozenset(str(c) for c in raw.get("categories") or ()),
            share_override=raw.get("share_override", "inherit"),
            enabled=bool(raw.get("enabled", True)),
            remote_uid=str(raw.get("remote_uid", "")),
            remote_etag=str(raw.get("remote_etag", "")),
            photo=raw["photo"] if valid_photo_id(raw.get("photo")) else "",
            quick_dial=raw.get("quick_dial", True) is True,
            directory_only=raw.get("directory_only") is True,
            ringtone_id=str(raw.get("ringtone_id") or ""),
            account_links=tuple(AccountLink(**link) for link in raw.get("account_links") or ()),
        )
