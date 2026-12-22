# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Portable phone books without device configuration or remote address book identifiers."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
import csv
from dataclasses import dataclass, replace
import io

from ...core.sip import SipError, name_addr_uri, parse_sip_uri
from .book import ldap_contact_uid
from .model import MANUAL_SOURCE, Contact

CSV_ID = "VoIP Stack ID"
CSV_KIND = "Type"
CSV_REFERENCE = "VoIP Stack Reference"
CSV_ENABLED = "VoIP Stack Enabled"
CSV_SHARE = "VoIP Stack Share Override"
VCARD_DISPLAY = "X-VOIP-STACK-DISPLAY"
VCARD_EXTENSION = "X-VOIP-STACK-EXTENSION"
VCARD_KIND = "X-VOIP-STACK-KIND"
VCARD_REFERENCE = "X-VOIP-STACK-REFERENCE"
VCARD_ENABLED = "X-VOIP-STACK-ENABLED"
VCARD_SHARE = "X-VOIP-STACK-SHARE-OVERRIDE"


@dataclass(frozen=True, slots=True)
class _Row:
    contact: Contact
    kind: str
    reference: str
    enabled: str
    share_override: str


def portable_sip_uris(values: Iterable[str]) -> Iterator[str]:
    """Keep SIP addresses and public dialing parameters, dropping passwords and headers."""
    for value in values:
        try:
            # Commas and question marks are legal in a SIP user (RFC 3261 section 25.1).
            raw = name_addr_uri(value) if "<" in value else value
            start = raw.find("@") + 1
            uri = parse_sip_uri(raw[:start] + raw[start:].partition("?")[0])
            params = tuple(p for p in uri.params if p[0].lower() in {"transport", "user"})
            yield str(replace(uri, user=uri.user.partition(":")[0], params=params))
        except SipError:
            continue


def _csv_text(value: str) -> str:
    """Protect formulas, leading zeros and literal apostrophes in spreadsheet cells."""
    if value and (
        value[0].isspace()
        or value[0] in "'=+-@＝＋－＠0\ufeff"
        or (len(value) > 15 and value.isdecimal())
    ):
        return "'" + value
    return value


def csv_original(value: str) -> str:
    """Undo one protective apostrophe only in files with our own header."""
    if value.startswith("'") and _csv_text(value[1:]) == value:
        return value[1:]
    return value


def _csv(rows: list[_Row]) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output, quoting=csv.QUOTE_ALL)
    phones = max((len(row.contact.numbers) for row in rows), default=0) or 1
    sips = max((len(row.contact.sip_uris) for row in rows), default=0) or 1
    header = ["Name", CSV_KIND, "Organization Name", CSV_ID, CSV_REFERENCE, "Extension",
              "Categories", CSV_ENABLED, CSV_SHARE]
    for i in range(1, phones + 1):
        header.extend(f"Phone {i} - {field}" for field in ("Label", "Value", "Preferred"))
    header.extend(f"SIP URI {i}" for i in range(1, sips + 1))
    include_email = any(row.contact.email for row in rows)
    if include_email:
        header.append("Email")
    writer.writerow(header)
    for item in rows:
        contact = item.contact
        categories = ";".join(
            label.replace("\\", "\\\\").replace(";", "\\;") for label in sorted(contact.categories)
        )
        row = [contact.name, item.kind, contact.organization, contact.id, item.reference,
               contact.extension, categories, item.enabled, item.share_override]
        for number in contact.numbers:
            row.extend((number.label, number.raw, "1" if number.preferred else ""))
        row.extend([""] * (3 * (phones - len(contact.numbers))))
        row.extend(contact.sip_uris)
        row.extend([""] * (sips - len(contact.sip_uris)))
        if include_email:
            row.append(contact.email)
        writer.writerow(map(_csv_text, row))
    return output.getvalue()


def _escape(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    return (
        value.replace("\\", "\\\\").replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")
    )


def _fold(line: str) -> Iterator[str]:
    """Fold at 75 UTF-8 bytes including each continuation space (RFC 6350 section 3.2)."""
    start = size = 0
    for index, char in enumerate(line):
        width = len(char.encode())
        if size + width > 75:
            yield ("" if not start else " ") + line[start:index]
            start, size = index, 1
        size += width
    yield ("" if not start else " ") + line[start:]


def _vcard(row: _Row) -> Iterator[str]:
    contact = row.contact
    yield "BEGIN:VCARD"
    yield "VERSION:4.0"
    # FN is mandatory. A generated display value must not overwrite an empty personal name.
    display = contact.display_name() or contact.extension or next(iter(contact.sip_uris), "")
    yield ("FN:" if contact.name else f"FN;{VCARD_DISPLAY}=1:") + _escape(display)
    if contact.id:
        yield "UID;VALUE=text:" + _escape(contact.id)
    yield f"{VCARD_KIND}:" + _escape(row.kind)
    if row.reference:
        yield f"{VCARD_REFERENCE}:" + row.reference
    else:
        yield f"{VCARD_ENABLED};VALUE=boolean:" + row.enabled
        yield f"{VCARD_SHARE};VALUE=text:" + _escape(row.share_override)
    if contact.organization:
        yield "ORG:" + _escape(contact.organization)
    if contact.email:
        yield "EMAIL:" + _escape(contact.email)
    if contact.extension:
        # A regular TEL for other phones, distinguishable from an outside number on import.
        yield f"TEL;VALUE=text;TYPE=voice;{VCARD_EXTENSION}=1:" + _escape(contact.extension)
    for i, number in enumerate(contact.numbers, 1):
        label = number.label
        custom = label not in {"home", "work", "cell", "other"}
        group = f"item{i}." if custom else ""
        kind = "voice" if custom or label == "other" else label
        pref = ";PREF=1" if number.preferred else ""
        yield f"{group}TEL;VALUE=text;TYPE={kind}{pref}:" + _escape(number.raw)
        if custom:
            yield f"{group}X-ABLabel:" + _escape(label)
    for uri in contact.sip_uris:
        yield "IMPP:" + uri
    if contact.categories:
        yield "CATEGORIES:" + ",".join(_escape(item) for item in sorted(contact.categories))
    yield "END:VCARD"


def _rows(rows: Iterable[tuple[Contact, str]]) -> Iterator[_Row]:
    for contact, kind in rows:
        contact = contact.portable_copy() if kind == "address_book" else contact.public_copy()
        manual = kind == "address_book" and contact.source_id == MANUAL_SOURCE
        public = replace(contact, id=contact.id if manual else "",
                         sip_uris=tuple(portable_sip_uris(contact.sip_uris)))
        if manual:
            enabled = "TRUE" if contact.enabled is True else "FALSE"
            yield _Row(public, kind, "", enabled, contact.share_override)
        else:
            yield _Row(public, kind, ldap_contact_uid(contact), "", "")


def export_contacts(rows: Iterable[tuple[Contact, str]], format: str) -> str:
    """Keep local IDs for panel contacts and opaque matching keys for other owners."""
    if format == "csv":
        return _csv(list(_rows(rows)))
    if format == "vcf":
        return "".join(part + "\r\n" for row in _rows(rows) for line in _vcard(row) for part in _fold(line))
    raise ValueError("Unsupported contact export format")
