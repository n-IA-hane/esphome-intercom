"""Portable address books use only contact fields and preserve dial strings."""

import csv
import io

import pytest

from custom_components.voip_stack.pbx.contacts.book import ContactBook, ldap_contact_uid
from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber
from custom_components.voip_stack.pbx.contacts.portable import export_contacts
from custom_components.voip_stack.pbx.contacts.vcard import (
    cards_to_contacts,
    parse_contacts_csv,
    parse_vcards,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("format", "parse"), [("csv", parse_contacts_csv), ("vcf", parse_vcards)])
def test_round_trip_all_displayed_rows_without_device_settings(format, parse):
    manual = Contact(
        id=r"desk,4;\North",
        source_id=MANUAL_SOURCE,
        name='Zoë, "Desk"; 工房',
        organization=r"North\West; Services, Ltd.",
        extension="0011",
        numbers=(
            ContactNumber("040 123456", label="work"),
            ContactNumber("+39 02 12345678", label="cell", preferred=True),
            ContactNumber("0044 1234;5", label=r"*Línea,2;\desk"),
            ContactNumber("123:::456"),
        ),
        categories=frozenset({"*Local", "Friends; Family", r"A\B", "A,B", "A:::B"}),
        sip_uris=("sip:desk@example.net:5090;transport=tcp", "sips:desk@[2001:db8::1]"),
        share_override="hide",
        enabled=False,
        remote_uid="private-uid",
        remote_etag="private-etag",
        photo="a" * 40,
    )
    rows = [
        (manual, "address_book"),
        (Contact("private-dav", "private-source", "Ann", numbers=(ContactNumber("021"),)), "address_book"),
        (Contact("private-bell", "subentry", "Bell", sip_uris=("sip:door@example.net",)), "sip_device"),
        (Contact("private-a", "subentry", "Gate", extension="070"), "automation"),
        (Contact("private-b", "subentry", "Radio", extension="501"), "media"),
        (Contact("private-c", "subentry", "Future", extension="502"), "unknown-kind"),
        (Contact("private-d", "subentry", "Unnamed route"), "native"),
    ]
    text = export_contacts(iter(rows), format)
    assert "private-" not in text and manual.photo not in text
    cards, errors = parse(text)
    assert errors == []
    assert [card.voip_kind for card in cards] == [kind for _, kind in rows]
    assert [card.voip_reference for card in cards] == [
        "", *(ldap_contact_uid(c) for c, _ in rows[1:])
    ]
    if format == "csv":
        exported = list(csv.DictReader(io.StringIO(text, newline="")))
        assert [row["Type"] for row in exported] == [kind for _, kind in rows]
        assert [row["VoIP Stack ID"] for row in exported] == [manual.id] + [""] * (len(rows) - 1)
        assert exported[1]["VoIP Stack Reference"] == ldap_contact_uid(rows[1][0])
        assert all(not row["VoIP Stack Enabled"] and not row["VoIP Stack Share Override"]
                   for row in exported[1:])
    else:
        assert text.count("UID;VALUE=text:") == 1
        assert "X-VOIP-STACK-KIND:automation\r\n" in text
        assert f"X-VOIP-STACK-REFERENCE:{ldap_contact_uid(rows[1][0])}\r\n" in text
        assert text.count("X-VOIP-STACK-ENABLED;VALUE=boolean:") == 1
        assert text.count("X-VOIP-STACK-SHARE-OVERRIDE;VALUE=text:") == 1
    contacts = cards_to_contacts(cards, source_id=MANUAL_SOURCE, region="IT")
    assert [c.name for c in contacts] == [c.name for c, _ in rows]
    assert [c.extension for c in contacts] == [c.extension for c, _ in rows]
    assert [c.sip_uris for c in contacts] == [c.sip_uris for c, _ in rows]
    assert all(c.source_id == MANUAL_SOURCE for c in contacts)
    assert all(not c.numbers for c in contacts[2:])
    first = contacts[0]
    assert first.id == manual.id and first.organization == manual.organization
    assert first.categories == manual.categories
    assert [(n.raw, n.label, n.preferred) for n in first.numbers] == [
        (n.raw, n.label, n.preferred) for n in manual.numbers
    ]
    assert first.preferred_number().e164 == "+390212345678"
    assert first.share_override == "hide" and not first.enabled and not first.photo


@pytest.mark.parametrize(("format", "parse"), [("csv", parse_contacts_csv), ("vcf", parse_vcards)])
def test_manual_privacy_survives_fresh_import_without_overriding_a_synced_source(format, parse):
    rows = [
        Contact("private", MANUAL_SOURCE, "Hidden", extension="101", share_override="hide"),
        Contact("disabled", MANUAL_SOURCE, "Disabled", extension="102", enabled=False),
        Contact("off", MANUAL_SOURCE, "Off", extension="103", enabled=False, share_override="share"),
    ]
    assert not ContactBook(rows, {}, "").shared()
    text = export_contacts(((contact, "address_book") for contact in rows), format)
    cards, errors = parse(text)
    assert not errors
    imported = cards_to_contacts(cards, source_id=MANUAL_SOURCE, region="")
    assert [(c.enabled, c.share_override) for c in imported] == [
        (True, "hide"), (False, "inherit"), (False, "share")
    ]
    assert not ContactBook(imported, {}, "").shared()
    synced = cards_to_contacts(cards, source_id="dav", region="")
    assert all(c.enabled and c.share_override == "inherit" for c in synced)


@pytest.mark.parametrize(("format", "parse"), [("csv", parse_contacts_csv), ("vcf", parse_vcards)])
def test_malformed_missing_or_duplicate_privacy_markers_never_enable_sharing(format, parse):
    contact = Contact("private", MANUAL_SOURCE, "Private", extension="102", share_override="hide")
    text = export_contacts([(contact, "address_book")], format)
    broken = [text.replace("TRUE", "yes"), text.replace("hide", "public")]
    if format == "csv":
        broken.append(text.replace("VoIP Stack Share Override", "Unused"))
        broken.append(text.replace("VoIP Stack ID", "VoIP Stack Enabled"))
    else:
        broken.append(text.replace("X-VOIP-STACK-SHARE-OVERRIDE;VALUE=text:hide\r\n", ""))
        broken.append(text.replace("END:VCARD", "X-VOIP-STACK-SHARE-OVERRIDE;VALUE=text:share\r\nEND:VCARD"))
        broken.append(text.replace(";VALUE=boolean:TRUE", ";VALUE=text:TRUE"))
    for modified in broken:
        assert modified != text
        cards, errors = parse(modified)
        assert not errors
        imported, = cards_to_contacts(cards, source_id=MANUAL_SOURCE, region="")
        assert not imported.enabled and imported.share_override == "hide"


@pytest.mark.parametrize(("format", "parse"), [("csv", parse_contacts_csv), ("vcf", parse_vcards)])
def test_organization_only_and_unlabelled_synced_contact_keep_their_own_fields(format, parse):
    company = Contact("shop", MANUAL_SOURCE, "", organization="Corner Store", numbers=(ContactNumber("123"),))
    remote = Contact("private-id", "private-source", "")
    text = export_contacts([(company, "address_book"), (remote, "address_book")], format)
    cards, errors = parse(text)
    assert not errors and len(cards) == 2 and "private-" not in text
    assert not cards[0].name and cards[0].organization == company.organization
    assert not cards[1].name and cards[1].voip_reference == ldap_contact_uid(remote)


@pytest.mark.parametrize("format", ["csv", "vcf"])
def test_dialable_sip_addresses_exclude_credentials_and_private_parameters(format):
    contact = Contact("ann", MANUAL_SOURCE, "Ann", sip_uris=(
        "sip:ann:private-pass@example.net;transport=tcp;password=private-value?Subject=private-info",
        "sips:desk%3Aprivate-pass@example.org:5061;user=phone",
        "https://private-url.example.net/",
        "sip:desk@example.net\r\nEMAIL:private-address",
    ))
    text = export_contacts([(contact, "address_book")], format)
    assert "sip:ann@example.net;transport=tcp" in text
    assert "sips:desk@example.org:5061;user=phone" in text
    assert "private-" not in text


@pytest.mark.parametrize(("format", "parse"), [("csv", parse_contacts_csv), ("vcf", parse_vcards)])
def test_sip_alias_punctuation_belongs_to_the_user_not_a_header(format, parse):
    uris = ("sip:Office,%20East@example.org", "sip:Hall?East@example.org")
    contact = Contact("rooms", "directory", "Rooms", sip_uris=(
        uris[0], uris[1] + "?Subject=private-info", '"Office, West" <sip:west@example.org>',
    ))
    text = export_contacts([(contact, "ring_group")], format)
    cards, errors = parse(text)
    assert not errors and cards[0].sip_uris == (*uris, "sip:west@example.org")
    assert "private-info" not in text and "Office, West" not in text


def test_csv_protects_cells_and_keeps_literal_prefixes_and_column_boundaries():
    contact = Contact(
        id="@id",
        source_id=MANUAL_SOURCE,
        name='=1+1,"next";\n@field',
        organization="'Example",
        categories=frozenset({"-Budget"}),
        extension="007",
        numbers=(
            ContactNumber("+12025550123", label="@cell"),
            ContactNumber("0044-171", label="-second"),
            ContactNumber("12345678901234567", label="'work"),
        ),
    )
    text = export_contacts([(contact, "address_book")], "csv")
    row, = csv.DictReader(io.StringIO(text, newline=""))
    assert row["Name"] == "'" + contact.name
    assert row["Organization Name"] == "''Example"
    assert row["Extension"] == "'007" and row["VoIP Stack ID"] == "'@id"
    assert row["Categories"] == "'-Budget"
    assert row["Phone 1 - Label"] == "'@cell" and row["Phone 2 - Label"] == "'-second"
    assert row["Phone 1 - Value"] == "'+12025550123"
    assert row["Phone 2 - Value"] == "'0044-171"
    assert row["Phone 3 - Value"] == "'12345678901234567"
    cards, errors = parse_contacts_csv(text)
    assert errors == [] and cards[0].numbers == contact.numbers
    assert cards[0].name == contact.name and cards[0].organization == contact.organization
    assert cards[0].uid == contact.id and cards[0].extension == "007"


@pytest.mark.parametrize("prefix", ["\t", "\r", "\n", " ", "\ufeff", "＝", "＋", "－", "＠"])
def test_csv_protects_other_spreadsheet_prefixes(prefix):
    contact = Contact("a", MANUAL_SOURCE, prefix + "=1+2")
    text = export_contacts([(contact, "address_book")], "csv")
    row, = csv.DictReader(io.StringIO(text, newline=""))
    assert row["Name"] == "'" + contact.name


def test_vcard_folds_utf8_and_escapes_text_without_injecting_properties():
    contact = Contact(
        "ada", MANUAL_SOURCE, ("楽🎵" * 26) + "\r\nTEL:999",
        organization="Foo,Bar;Baz\\Quux",
        numbers=(ContactNumber("+1234", label="cell", preferred=True),),
        extension="001",
        sip_uris=("sip:ada@example.org;transport=tcp",),
        categories=frozenset({"Friends, Family", "Work"}),
    )
    text = export_contacts([(contact, "address_book")], "vcf")
    assert text.startswith("BEGIN:VCARD\r\nVERSION:4.0\r\nFN:")
    assert text.endswith("\r\nEND:VCARD\r\n")
    assert "\r\n " in text
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    assert "\n" not in text.replace("\r\n", "") and "\r" not in text.replace("\r\n", "")
    unfolded = text.replace("\r\n ", "")
    assert r"\nTEL:999" in unfolded and "\r\nTEL:999" not in unfolded
    assert r"ORG:Foo\,Bar\;Baz\\Quux" in unfolded
    assert r"CATEGORIES:Friends\, Family,Work" in unfolded
    assert "TEL;VALUE=text;TYPE=voice;X-VOIP-STACK-EXTENSION=1:001\r\n" in unfolded
    assert "TEL;VALUE=text;TYPE=cell;PREF=1:+1234\r\n" in unfolded
    assert "IMPP:sip:ada@example.org;transport=tcp\r\n" in unfolded
    cards, errors = parse_vcards(text)
    assert errors == [] and cards[0].name == contact.name.replace("\r\n", "\n")
    assert cards[0].numbers == contact.numbers and cards[0].extension == contact.extension


def test_other_imports_keep_literal_apostrophes_and_distinct_sip_and_tel_targets():
    cards, errors = parse_contacts_csv(
        "Name,Extension,SIP URI,Mobile Phone,Categories,Type\r\n"
        "'+Example,007,sip:name@example.org,+15551234,* starred ::: Team,automation\r\n"
    )
    assert errors == [] and cards[0].name == "'+Example"
    assert not cards[0].voip_kind and not cards[0].voip_reference
    assert cards[0].voip_enabled and cards[0].voip_share_override == "inherit"
    assert cards[0].extension == "007" and cards[0].sip_uris == ("sip:name@example.org",)
    assert cards[0].categories == {"Team"} and cards[0].numbers[0].label == "cell"
    cards, errors = parse_vcards(
        "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:Example\r\n"
        "TEL;VALUE=uri:tel:+15551234;ext=125\r\nTEL;VALUE=uri:sip:007@example.org\r\n"
        "END:VCARD\r\n"
    )
    assert errors == [] and cards[0].extension == ""
    assert not cards[0].voip_kind and not cards[0].voip_reference
    assert cards[0].voip_enabled and cards[0].voip_share_override == "inherit"
    assert cards[0].sip_uris == ("sip:007@example.org",)
    assert cards[0].numbers == (ContactNumber("+15551234"),)


def test_empty_export_and_unknown_format():
    assert export_contacts([], "vcf") == ""
    assert parse_contacts_csv(export_contacts([], "csv")) == ([], [])
    with pytest.raises(ValueError):
        export_contacts([], "other")
