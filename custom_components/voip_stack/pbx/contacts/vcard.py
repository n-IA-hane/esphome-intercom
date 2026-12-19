# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""vCard 3.0/4.0 and CSV parsing into neutral contact cards."""

from __future__ import annotations

import binascii
import csv
import hashlib
import io
import quopri
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .model import MANUAL_SOURCE, Contact, ContactNumber
from .numbers import with_e164


@dataclass(frozen=True, slots=True)
class ParsedCard:
    uid: str
    name: str
    organization: str = ""
    numbers: tuple[ContactNumber, ...] = ()
    sip_uris: tuple[str, ...] = ()
    categories: frozenset[str] = frozenset()
    is_group: bool = False
    group_members: tuple[str, ...] = ()
    etag: str = ""
    # The first embedded photo, still encoded as the card sent it.
    photo: bytes = b""


_LABELS = {
    "cell": "cell",
    "mobile": "cell",
    "iphone": "cell",
    "home": "home",
    "work": "work",
    "business": "work",
}
_UUID_PREFIX = "urn:uuid:"
# An embedded photo larger than this is ignored, before it is decoded.
MAX_PHOTO_INPUT = 5 * 1024 * 1024


def _uid_key(uid: str) -> str:
    key = uid.strip()
    if key.lower().startswith(_UUID_PREFIX):
        key = key[len(_UUID_PREFIX) :]
    return key.lower()


def _fallback_uid(name: str, numbers: tuple[ContactNumber, ...]) -> str:
    first = numbers[0].raw if numbers else ""
    return hashlib.sha1(f"{name}|{first}".encode()).hexdigest()  # noqa: S324 - identity, not security


def _label(types: Iterable[str]) -> str:
    for item in types:
        label = _LABELS.get(item.strip().lower())
        if label:
            return label
    return "other"


def _has_digit(text: str) -> bool:
    return any(ch.isdigit() for ch in text)


def _unescape(text: str) -> str:
    out: list[str] = []
    it = iter(text)
    for ch in it:
        if ch == "\\":
            nxt = next(it, "")
            out.append("\n" if nxt in "nN" else nxt)
        else:
            out.append(ch)
    return "".join(out)


def _split_unescaped(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    it = iter(text)
    for ch in it:
        if ch == "\\":
            cur.append(ch)
            cur.append(next(it, ""))
        elif ch == sep:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def _unfold(text: str) -> list[str]:
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines: list[str] = []
    for line in raw_lines:
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    # vCard 3.0 quoted-printable soft breaks: a trailing "=" continues the value.
    merged: list[str] = []
    pending: str | None = None
    for line in lines:
        if pending is not None:
            pending += line
            if pending.endswith("="):
                pending = pending[:-1]
                continue
            merged.append(pending)
            pending = None
            continue
        head = line.split(":", 1)[0].upper()
        if "QUOTED-PRINTABLE" in head and line.endswith("="):
            pending = line[:-1]
            continue
        merged.append(line)
    if pending is not None:
        merged.append(pending)
    return [line for line in merged if line.strip()]


@dataclass(slots=True)
class _Prop:
    name: str
    params: dict[str, list[str]]
    value: str


def _split_params(text: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    quoted = False
    for ch in text:
        if ch == '"':
            quoted = not quoted
        elif ch == ";" and not quoted:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    parts.append("".join(cur))
    return parts


def _parse_line(line: str) -> _Prop | None:
    head, sep, value = line.partition(":")
    if not sep:
        return None
    pieces = _split_params(head)
    name = pieces[0].rsplit(".", 1)[-1].strip().upper()
    if not name:
        return None
    params: dict[str, list[str]] = {}
    for piece in pieces[1:]:
        key, eq, val = piece.partition("=")
        if not eq:  # vCard 2.1 style bare type, e.g. TEL;CELL:
            key, val = "TYPE", key
        params.setdefault(key.strip().upper(), []).extend(
            v.strip().strip('"') for v in val.split(",") if v.strip()
        )
    encodings = [e.upper() for e in params.get("ENCODING", [])]
    if "QUOTED-PRINTABLE" in encodings:
        charset = (params.get("CHARSET") or ["utf-8"])[0]
        try:
            value = quopri.decodestring(value.encode("latin-1", "replace")).decode(charset)
        except (LookupError, UnicodeDecodeError):
            value = quopri.decodestring(value.encode("latin-1", "replace")).decode(
                "utf-8", "replace"
            )
    return _Prop(name, params, value)


def _tel_raw(prop: _Prop) -> str:
    value = prop.value.strip()
    if value.lower().startswith("tel:") or any(
        v.lower() == "uri" for v in prop.params.get("VALUE", [])
    ):
        if value.lower().startswith("tel:"):
            value = value[4:]
        value = value.split(";", 1)[0]
    else:
        value = _unescape(value)
    return value.strip()


def _photo(prop: _Prop) -> bytes:
    """The bytes of an inline ``PHOTO``: vCard 3.0 ``ENCODING=b`` or a 4.0 ``data:`` URI.

    A photo by reference (a URL) is never fetched. Oversized or undecodable data is
    ignored, so a bad photo never costs the rest of the card.
    """
    value = prop.value.strip()
    encodings = {e.lower() for e in prop.params.get("ENCODING", [])}
    if value.lower().startswith("data:"):
        header, comma, value = value.partition(",")
        if not comma or not header.lower().endswith(";base64"):
            return b""
    elif not encodings & {"b", "base64"}:
        return b""
    text = "".join(value.split())
    if len(text) > MAX_PHOTO_INPUT * 4 // 3 + 4:
        return b""
    try:
        data = binascii.a2b_base64(text, strict_mode=True)
    except (binascii.Error, ValueError):
        return b""
    return data if 0 < len(data) <= MAX_PHOTO_INPUT else b""


def _build_card(props: list[_Prop]) -> ParsedCard:
    fn = family = given = org = uid = kind = ""
    numbers: list[ContactNumber] = []
    sips: list[str] = []
    categories: set[str] = set()
    members: list[str] = []
    photo = b""
    for prop in props:
        name = prop.name
        if name == "UID":
            uid = prop.value.strip()
        elif name == "FN":
            fn = _unescape(prop.value).strip()
        elif name == "N":
            parts = _split_unescaped(prop.value, ";")
            family = _unescape(parts[0]).strip() if parts else ""
            given = _unescape(parts[1]).strip() if len(parts) > 1 else ""
        elif name == "ORG":
            org = _unescape(_split_unescaped(prop.value, ";")[0]).strip()
        elif name == "TEL":
            raw = _tel_raw(prop)
            if not raw or not _has_digit(raw):
                continue
            types = [t for v in prop.params.get("TYPE", []) for t in v.split(",")]
            preferred = any(t.lower() == "pref" for t in types) or "PREF" in prop.params
            numbers.append(ContactNumber(raw=raw, label=_label(types), preferred=preferred))
        elif name == "IMPP":
            value = prop.value.strip()
            if value.lower().startswith(("sip:", "sips:")):
                sips.append(value)
        elif name == "X-SIP":
            value = prop.value.strip()
            if value:
                sips.append(value)
        elif name == "CATEGORIES":
            categories.update(
                _unescape(c).strip() for c in _split_unescaped(prop.value, ",") if c.strip()
            )
        elif name == "PHOTO" and not photo:
            photo = _photo(prop)
        elif name == "X-ADDRESSBOOKSERVER-KIND":
            kind = prop.value.strip().lower()
        elif name == "X-ADDRESSBOOKSERVER-MEMBER":
            value = prop.value.strip()
            if value.lower().startswith(_UUID_PREFIX):
                value = value[len(_UUID_PREFIX) :]
            if value:
                members.append(value)
    name = fn or " ".join(p for p in (given, family) if p)
    nums = tuple(numbers)
    return ParsedCard(
        uid=uid or _fallback_uid(fn or name, nums),
        name=name,
        organization=org,
        numbers=nums,
        sip_uris=tuple(sips),
        categories=frozenset(categories),
        is_group=kind == "group",
        group_members=tuple(members),
        photo=photo,
    )


def parse_vcards(text: str) -> tuple[list[ParsedCard], list[str]]:
    """Parse vCard text into cards and per-card error strings."""
    cards: list[ParsedCard] = []
    errors: list[str] = []
    current: list[_Prop] | None = None
    index = 0
    for line in _unfold((text or "").lstrip("\ufeff")):
        upper = line.strip().upper()
        if upper == "BEGIN:VCARD":
            if current is not None:
                errors.append(f"card {index}: missing END:VCARD")
            index += 1
            current = []
        elif upper == "END:VCARD":
            if current is None:
                errors.append("END:VCARD without BEGIN")
                continue
            try:
                cards.append(_build_card(current))
            except Exception as err:  # noqa: BLE001 - one bad card must not stop the sync
                errors.append(f"card {index}: {err}")
            current = None
        elif current is not None:
            try:
                prop = _parse_line(line)
            except Exception as err:  # noqa: BLE001
                errors.append(f"card {index}: {err}")
                continue
            if prop is not None:
                current.append(prop)
    if current is not None:
        errors.append(f"card {index}: missing END:VCARD")
    return cards, errors


_NAME_COLS = ("name", "display name", "full name")
_GIVEN_COLS = ("given name", "first name")
_FAMILY_COLS = ("family name", "last name")
_ORG_COLS = ("organization name", "organization 1 - name", "company", "organization")
_CATEGORY_COLS = ("labels", "categories", "group membership")
_OUTLOOK_PHONES = {
    "primary phone": ("other", True),
    "mobile phone": ("cell", False),
    "mobile": ("cell", False),
    "home phone": ("home", False),
    "home phone 2": ("home", False),
    "business phone": ("work", False),
    "business phone 2": ("work", False),
    "company main phone": ("work", False),
    "other phone": ("other", False),
    "phone": ("other", False),
    "telephone": ("other", False),
}
_GOOGLE_PHONE = re.compile(r"^phone (\d+) - (value|type|label)$")


def _first(row: dict[str, str], cols: tuple[str, ...]) -> str:
    for col in cols:
        value = row.get(col, "").strip()
        if value:
            return value
    return ""


def _csv_values(text: str) -> list[str]:
    return [v.strip() for v in text.split(":::") if v.strip()]


def _csv_card(row: dict[str, str]) -> ParsedCard | None:
    name = _first(row, _NAME_COLS) or " ".join(
        p for p in (_first(row, _GIVEN_COLS), _first(row, _FAMILY_COLS)) if p
    )
    org = _first(row, _ORG_COLS)
    numbers: list[ContactNumber] = []
    indexed: dict[str, dict[str, str]] = {}
    for key, value in row.items():
        match = _GOOGLE_PHONE.match(key)
        if match and value.strip():
            indexed.setdefault(match.group(1), {})[match.group(2)] = value
        elif key in _OUTLOOK_PHONES and value.strip():
            label, preferred = _OUTLOOK_PHONES[key]
            for raw in _csv_values(value.replace(";", ":::")):
                if _has_digit(raw):
                    numbers.append(ContactNumber(raw=raw, label=label, preferred=preferred))
    for _, fields in sorted(indexed.items(), key=lambda kv: int(kv[0])):
        label_text = (fields.get("type") or fields.get("label", "")).strip()
        preferred = label_text.startswith("*")
        label = _label(re.split(r"[ :,]+", label_text.lstrip("*").strip().lower()))
        for raw in _csv_values(fields.get("value", "")):
            if _has_digit(raw):
                numbers.append(ContactNumber(raw=raw, label=label, preferred=preferred))
    categories: set[str] = set()
    for col in _CATEGORY_COLS:
        for item in re.split(r":::|;", row.get(col, "")):
            item = item.strip()
            if item.startswith("*"):  # Google system labels: * myContacts, * starred
                continue
            if item:
                categories.add(item)
    if not (name or org or numbers):
        return None
    nums = tuple(numbers)
    return ParsedCard(
        uid=_fallback_uid(name, nums),
        name=name,
        organization=org,
        numbers=nums,
        categories=frozenset(categories),
    )


def parse_contacts_csv(text: str) -> tuple[list[ParsedCard], list[str]]:
    """Parse a Google or Outlook contacts CSV export."""
    cards: list[ParsedCard] = []
    errors: list[str] = []
    reader = csv.reader(io.StringIO((text or "").lstrip("\ufeff"), newline=""))
    try:
        header = next(reader)
    except StopIteration:
        return cards, errors
    except csv.Error as err:
        return cards, [f"csv header: {err}"]
    keys = [h.strip().lower() for h in header]
    line = 1
    while True:
        try:
            values = next(reader)
        except StopIteration:
            break
        except csv.Error as err:
            errors.append(f"csv row {line + 1}: {err}")
            line += 1
            continue
        line += 1
        try:
            row = {k: v for k, v in zip(keys, values, strict=False)}
            card = _csv_card(row)
        except Exception as err:  # noqa: BLE001
            errors.append(f"csv row {line}: {err}")
            continue
        if card is not None:
            cards.append(card)
    return cards, errors


def cards_to_contacts(
    cards: Iterable[ParsedCard],
    *,
    source_id: str,
    region: str,
    photo_for: Callable[[ParsedCard], str] | None = None,
) -> list[Contact]:
    """Drop group cards, fold their names into member categories, build contacts.

    ``photo_for`` maps a card to its stored photo id; without it no contact has a photo.
    """
    cards = list(cards)
    memberships: dict[str, set[str]] = {}
    for card in cards:
        if card.is_group:
            for member in card.group_members:
                memberships.setdefault(_uid_key(member), set()).add(card.name)
    contacts: list[Contact] = []
    seen: dict[str, int] = {}
    for card in cards:
        if card.is_group:
            continue
        key = _uid_key(card.uid)
        groups = memberships.get(key, set()) | memberships.get(key.split(":", 1)[0], set())
        base = card.uid if source_id == MANUAL_SOURCE else f"{source_id}:{card.uid}"
        seen[base] = seen.get(base, 0) + 1
        contact_id = base if seen[base] == 1 else f"{base}~{seen[base]}"
        contacts.append(
            Contact(
                id=contact_id,
                source_id=source_id,
                name=card.name,
                organization=card.organization,
                numbers=with_e164(card.numbers, region),
                sip_uris=card.sip_uris,
                categories=card.categories | frozenset(groups),
                remote_uid=card.uid,
                remote_etag=card.etag,
                photo=photo_for(card) if photo_for is not None else "",
            )
        )
    return contacts
