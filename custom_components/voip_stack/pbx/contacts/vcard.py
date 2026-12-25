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
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace

from .model import MANUAL_SOURCE, Contact, ContactNumber, ShareOverride, normalize_email
from .numbers import with_e164
from .portable import (
    CSV_ENABLED,
    CSV_ID,
    CSV_KIND,
    CSV_REFERENCE,
    CSV_SHARE,
    VCARD_DISPLAY,
    VCARD_ENABLED,
    VCARD_EXTENSION,
    VCARD_KIND,
    VCARD_REFERENCE,
    VCARD_SHARE,
    csv_original,
)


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
    extension: str = ""
    # Match read-only exports in the panel. Never interpret these as device settings.
    voip_reference: str = ""
    voip_kind: str = ""
    voip_enabled: bool = True
    voip_share_override: ShareOverride = "inherit"
    email: str = ""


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


def _sharing(
    kind: str, reference: str, enabled: str | None, override: str | None,
) -> tuple[bool, ShareOverride]:
    """Keep foreign imports unchanged. A partial panel record must never become public."""
    if reference or (not kind and enabled is None and override is None):
        return True, "inherit"
    if kind == "address_book" and enabled in ("TRUE", "FALSE"):
        if override == "inherit":
            return enabled == "TRUE", "inherit"
        if override == "share":
            return enabled == "TRUE", "share"
        if override == "hide":
            return enabled == "TRUE", "hide"
    return False, "hide"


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
    group: str


def _import_email(value: str) -> str:
    """A malformed optional address must not discard a usable phone contact."""
    try:
        return normalize_email(value)
    except ValueError:
        return ""


def _preference_rank(prop: _Prop) -> int:
    """vCard 3 marks the preferred address by type. Version 4 ranks it from 1 to 100."""
    if any(t.lower() == "pref" for t in prop.params.get("TYPE", ())):
        return 1
    rank = next(iter(prop.params.get("PREF", ())), "")
    return int(rank) if re.fullmatch(r"[1-9][0-9]?|100", rank) else 101


def _typed_value(props: list[_Prop], name: str, value_type: str) -> str | None:
    """Distinguish an absent field from a malformed or repeated privacy setting."""
    found = [prop for prop in props if prop.name == name]
    if not found:
        return None
    if len(found) != 1 or [v.lower() for v in found[0].params.get("VALUE", [])] != [value_type]:
        return ""
    return found[0].value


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
    group, _, name = pieces[0].strip().upper().rpartition(".")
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
    return _Prop(name, params, value, group)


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
        # Some CardDAV servers escape the comma in a data URI as vCard text.
        if not comma or not header.removesuffix("\\").lower().endswith(";base64"):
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


def _pid_sources(props: list[_Prop]) -> dict[str, str]:
    """RFC 6350 sections 6.7.7 and 7.1.3. Source indices are local to one card."""
    if [p.value for p in props if p.name == "VERSION"] != ["4.0"]:
        return {}
    if len([p for p in props if p.name == "UID" and p.value.strip()]) != 1:
        return {}
    sources = {}
    for prop in props:
        if prop.name != "CLIENTPIDMAP":
            continue
        index, _, uri = prop.value.partition(";")
        index = index.strip().lstrip("0")
        if not index or not re.fullmatch(r"[0-9]+", index):
            continue
        if index in sources or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9+.-]*:[^\s\x00]+", uri):
            sources[index] = ""
        else:
            sources[index] = uri.lower() if uri.lower().startswith(_UUID_PREFIX) else uri
    return sources


def _tel_pids(prop: _Prop, sources: dict[str, str]) -> tuple[str, ...]:
    """Keep only global identities supplied by the source, without exposing its URI."""
    pids = set()
    for pid in prop.params.get("PID", ()):
        local, _, index = pid.partition(".")
        uri = sources.get(index.lstrip("0"))
        local = local.lstrip("0")
        if uri and re.fullmatch(r"[0-9]+", local):
            pids.add(hashlib.sha256(f"{uri}\0{local}".encode()).hexdigest()[:32])
    return tuple(sorted(pids))


def _build_card(props: list[_Prop]) -> ParsedCard:
    fn = family = given = org = uid = kind = extension = ""
    email = ""
    email_rank = 102
    number_rank, preferred_index = 101, None
    voip_reference = voip_kind = ""
    numbers: list[ContactNumber] = []
    sources = _pid_sources(props)
    sips: list[str] = []
    categories: set[str] = set()
    members: list[str] = []
    photo = b""
    labels = {
        p.group: _unescape(p.value).strip()
        for p in props
        if p.group and p.name == "X-ABLABEL" and not p.value.startswith("_$!<")
    }
    for prop in props:
        name = prop.name
        if name == "UID":
            uid = prop.value.strip()
            if any(v.lower() == "text" for v in prop.params.get("VALUE", [])):
                uid = _unescape(uid)
        elif name == "FN" and prop.params.get(VCARD_DISPLAY) != ["1"]:
            fn = _unescape(prop.value).strip()
        elif name == "N":
            parts = _split_unescaped(prop.value, ";")
            family = _unescape(parts[0]).strip() if parts else ""
            given = _unescape(parts[1]).strip() if len(parts) > 1 else ""
        elif name == "ORG":
            org = _unescape(_split_unescaped(prop.value, ";")[0]).strip()
        elif name == "EMAIL":
            rank = _preference_rank(prop)
            if rank < email_rank and (address := _import_email(_unescape(prop.value))):
                email, email_rank = address, rank
        elif name == VCARD_KIND:
            voip_kind = _unescape(prop.value).strip()
        elif name == VCARD_REFERENCE:
            voip_reference = _unescape(prop.value).strip()
        elif name == "TEL":
            if prop.params.get(VCARD_EXTENSION) == ["1"]:
                extension = _unescape(prop.value).strip()
                continue
            if prop.value.strip().lower().startswith(("sip:", "sips:")):
                sips.append(prop.value.strip())
                continue
            raw = _tel_raw(prop)
            if not raw or not _has_digit(raw):
                continue
            types = [t for v in prop.params.get("TYPE", []) for t in v.split(",")]
            rank = _preference_rank(prop)
            if rank < number_rank:
                number_rank, preferred_index = rank, len(numbers)
            elif rank == number_rank:
                preferred_index = None
            label = labels.get(prop.group) or _label(types)
            numbers.append(ContactNumber(raw=raw, label=label,
                                         pids=_tel_pids(prop, sources) if sources else ()))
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
    if preferred_index is not None:
        numbers[preferred_index] = replace(numbers[preferred_index], preferred=True)
    nums = tuple(numbers)
    enabled, override = _sharing(
        voip_kind, voip_reference,
        _typed_value(props, VCARD_ENABLED, "boolean"), _typed_value(props, VCARD_SHARE, "text"),
    )
    return ParsedCard(
        uid=uid or _fallback_uid(fn or name, nums),
        name=name,
        organization=org,
        email=email,
        numbers=nums,
        sip_uris=tuple(sips),
        extension=extension,
        voip_reference=voip_reference,
        voip_kind=voip_kind,
        voip_enabled=enabled,
        voip_share_override=override,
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
                card = _build_card(current)
                if not card.email and any(p.name == "EMAIL" and p.value.strip() for p in current):
                    errors.append(f"card {index}: ignored invalid email address")
                cards.append(card)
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
_GOOGLE_PHONE = re.compile(r"^phone (\d+) - (value|type|label|preferred)$")
_EMAIL_COLUMN = re.compile(r"e-?mail(?: [0-9]+)?(?: - value| address)?")
_SIP_URI = re.compile(r"^sip(?:[ _]uri)?(?: \d+)?$")
_PORTABLE_HEADERS = {key.lower() for key in (CSV_ID, CSV_REFERENCE, CSV_ENABLED, CSV_SHARE)}


def _first(row: dict[str, str], cols: tuple[str, ...]) -> str:
    for col in cols:
        value = row.get(col, "").strip()
        if value:
            return value
    return ""


def _csv_values(text: str) -> list[str]:
    return [v.strip() for v in text.split(":::") if v.strip()]


def _csv_email(row: dict[str, str]) -> str:
    """First valid address in a plain, Outlook or Google export, respecting Google's star."""
    first = ""
    for key, value in row.items():
        if not _EMAIL_COLUMN.fullmatch(key):
            continue
        prefix = key.removesuffix(" - value")
        label = _first(row, (prefix + " - type", prefix + " - label"))
        for item in value.split(":::"):
            if address := _import_email(item):
                if label.startswith("*"):
                    return address
                first = first or address
                break
    return first


def _csv_card(row: dict[str, str]) -> ParsedCard | None:
    portable = not _PORTABLE_HEADERS.isdisjoint(row)
    if portable:
        row = {key: csv_original(value) for key, value in row.items()}
    reference = row.get(CSV_REFERENCE.lower(), "").strip() if portable else ""
    kind = row.get(CSV_KIND.lower(), "").strip() if portable else ""
    enabled, override = _sharing(
        kind, reference,
        row.get(CSV_ENABLED.lower(), "") if portable else None,
        row.get(CSV_SHARE.lower(), "") if portable else None,
    )
    name = _first(row, _NAME_COLS) or " ".join(
        p for p in (_first(row, _GIVEN_COLS), _first(row, _FAMILY_COLS)) if p
    )
    org = _first(row, _ORG_COLS)
    extension = _first(row, ("extension",))
    sips = tuple(value.strip() for key, value in row.items() if _SIP_URI.match(key) and value.strip())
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
        if portable:
            raw = fields.get("value", "").strip()
            if _has_digit(raw):
                numbers.append(ContactNumber(
                    raw=raw, label=label_text or "other", preferred=fields.get("preferred") == "1"
                ))
            continue
        preferred = label_text.startswith("*")
        label = _label(re.split(r"[ :,]+", label_text.lstrip("*").strip().lower()))
        for raw in _csv_values(fields.get("value", "")):
            if _has_digit(raw):
                numbers.append(ContactNumber(raw=raw, label=label, preferred=preferred))
    categories: set[str] = set()
    for col in _CATEGORY_COLS:
        if portable:
            categories.update(
                _unescape(item) for item in _split_unescaped(row.get(col, ""), ";") if item
            )
            continue
        for item in re.split(r":::|;", row.get(col, "")):
            item = item.strip()
            if item.startswith("*"):  # Google system labels: * myContacts, * starred
                continue
            if item:
                categories.add(item)
    if not (name or org or numbers or extension or sips or reference):
        return None
    nums = tuple(numbers)
    return ParsedCard(
        uid=row.get(CSV_ID.lower(), "").strip() or _fallback_uid(name, nums),
        name=name,
        organization=org,
        email=_csv_email(row),
        numbers=nums,
        sip_uris=sips,
        extension=extension,
        voip_reference=reference,
        voip_kind=kind,
        voip_enabled=enabled,
        voip_share_override=override,
        categories=frozenset(categories),
    )


def parse_contacts_csv(text: str) -> tuple[list[ParsedCard], list[str]]:
    """Parse a VoIP Stack, Google or Outlook contacts CSV export."""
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
    ambiguous = any(keys.count(key) > 1 for key in _PORTABLE_HEADERS)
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
            if ambiguous:
                row[CSV_ENABLED.lower()] = ""
            card = _csv_card(row)
        except Exception as err:  # noqa: BLE001
            errors.append(f"csv row {line}: {err}")
            continue
        if card is not None:
            if not card.email and any(_EMAIL_COLUMN.fullmatch(k) and v.strip() for k, v in row.items()):
                errors.append(f"csv row {line}: ignored invalid email address")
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
    uids = Counter(card.uid for card in cards if not card.is_group)
    for card in cards:
        if card.is_group:
            continue
        key = _uid_key(card.uid)
        groups = memberships.get(key, set()) | memberships.get(key.split(":", 1)[0], set())
        base = card.uid if source_id == MANUAL_SOURCE else f"{source_id}:{card.uid}"
        seen[base] = seen.get(base, 0) + 1
        contact_id = base if seen[base] == 1 else f"{base}~{seen[base]}"
        # A duplicate UID gets a display suffix, not a durable TEL namespace.
        numbers = card.numbers
        if source_id == MANUAL_SOURCE or uids[card.uid] != 1:
            numbers = tuple(replace(n, pids=()) if n.pids else n for n in numbers)
        contacts.append(
            Contact(
                id=contact_id,
                source_id=source_id,
                name=card.name,
                organization=card.organization,
                email=card.email,
                numbers=with_e164(numbers, region),
                sip_uris=card.sip_uris,
                extension=card.extension,
                categories=card.categories | frozenset(groups),
                enabled=card.voip_enabled if source_id == MANUAL_SOURCE else True,
                share_override=card.voip_share_override if source_id == MANUAL_SOURCE else "inherit",
                remote_uid=card.uid,
                remote_etag=card.etag,
                photo=photo_for(card) if photo_for is not None else "",
            )
        )
    return contacts
