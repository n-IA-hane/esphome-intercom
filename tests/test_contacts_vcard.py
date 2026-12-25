"""vCard and CSV contact parsing."""

from pathlib import Path

import pytest

from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE
from custom_components.voip_stack.pbx.contacts.vcard import (
    cards_to_contacts,
    parse_contacts_csv,
    parse_vcards,
)

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parent / "fixtures" / "contacts"
GOOD_CARD = "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Good\r\nTEL:123\r\nEND:VCARD\r\n"


def read(name: str) -> str:
    return (FIXTURES / name).read_bytes().decode("utf-8")


def test_apple_group_becomes_category():
    contacts = cards_to_contacts(
        parse_vcards(read("apple_groups.vcf"))[0], source_id="ab1", region="LB"
    )
    mom = next(c for c in contacts if c.name == "Mom")
    assert "Intercom" in mom.categories and all(c.name != "Intercom" for c in contacts)
    assert mom.id == "ab1:" + mom.remote_uid
    dad = next(c for c in contacts if c.name == "Dad Smith")
    assert "Intercom" in dad.categories  # member uid has an :ABPerson suffix
    assert dad.sip_uris == ("sip:dad@example.com",)
    assert dad.organization == "Smith Co"
    stranger = next(c for c in contacts if c.name == "Stranger")
    assert "Intercom" not in stranger.categories
    assert mom.numbers[0].e164 == "+9613123456"


def test_manual_source_uses_plain_uid():
    cards = parse_vcards(GOOD_CARD)[0]
    contact = cards_to_contacts(cards, source_id=MANUAL_SOURCE, region="")[0]
    assert contact.id == contact.remote_uid == cards[0].uid


def test_v3_folded_and_quoted_printable():
    cards, errors = parse_vcards(read("v3_folded_qp.vcf"))
    assert errors == [] and cards[0].name == "Jérôme Folded Name"
    assert cards[0].numbers[0].raw == "+961 70 123 456"


def test_tel_uri_and_garbage_values():
    cards, errors = parse_vcards(read("v4_tel_uri.vcf"))
    nums = [n.raw for n in cards[0].numbers]
    assert "+961-3-123456" in nums and "" not in nums and len(cards) == 2
    assert nums == ["+961-3-123456"]
    assert errors == []
    assert cards[0].uid == "urn:uuid:11111111-2222-4333-8444-555555555555"
    assert cards[0].categories == {"Staff", "Beirut"}
    assert cards[1].numbers[0].preferred and cards[1].numbers[0].label == "home"


def test_missing_uid_is_stable_hash():
    a = parse_vcards(read("v4_tel_uri.vcf"))[0][1]
    b = parse_vcards(read("v4_tel_uri.vcf"))[0][1]
    assert a.uid == b.uid and len(a.uid) == 40


def test_n_composes_name_when_fn_empty():
    card = parse_vcards("BEGIN:VCARD\r\nVERSION:3.0\r\nN:Doe;Jane;;;\r\nEND:VCARD\r\n")[0][0]
    assert card.name == "Jane Doe"


def test_pref_and_type_labels():
    card = parse_vcards(
        "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:A\r\nTEL;TYPE=CELL:1\r\nTEL;TYPE=WORK,PREF:2\r\nEND:VCARD\r\n"
    )[0][0]
    assert [(n.label, n.preferred) for n in card.numbers] == [("cell", False), ("work", True)]


def test_csv_google_export():
    cards, errors = parse_contacts_csv(read("google_export.csv"))
    assert errors == [] and cards[0].numbers and cards[0].name
    ada = cards[0]
    assert ada.name == "Ada Lovelace" and ada.organization == "Analytical Engines"
    assert ada.email == "ada@example.com" and not cards[1].email
    assert [(n.raw, n.label) for n in ada.numbers] == [
        ("+44 20 7946 0958", "cell"),
        ("020 7946 0000", "work"),
        ("020 7946 0001", "work"),
    ]
    assert ada.categories == {"Friends"}
    assert cards[1].numbers[0].label == "home"


@pytest.mark.parametrize(("columns", "address"), [
    ("Email", "ann@example.org"),
    ("E-mail Address", "ann@example.org"),
    ("E-mail Address,E-mail 2 Address", "bad,ann@example.org"),
    ("Email 1 - Value,Email 2 - Label,Email 2 - Value", "other@example.org,* Home,ann@example.org"),
    ("E-mail 1 - Value", "bad ::: ann@example.org"),
])
def test_csv_first_valid_or_preferred_email(columns, address):
    cards, errors = parse_contacts_csv(f"Name,Phone,{columns}\nAnn,012,{address}\n")
    assert not errors and cards[0].email == "ann@example.org"


@pytest.mark.parametrize("properties", [
    "EMAIL:ann@example.org\nEMAIL:second@example.org",
    "EMAIL:second@example.org\nitem1.EMAIL;TYPE=internet,pref:ann@example.org",
    "EMAIL;PREF=20:second@example.org\nEMAIL;PREF=3:ann@example.org\nEMAIL;PREF=1:bad",
    "EMAIL;ENCODING=QUOTED-PRINTABLE:ann=40example.\n org",
])
def test_vcard_preferred_email_survives_conversion(properties):
    cards, errors = parse_vcards(f"BEGIN:VCARD\nFN:Ann\nTEL:012\n{properties}\nEND:VCARD\n")
    assert not errors and cards[0].email == "ann@example.org"
    for source in (MANUAL_SOURCE, "synced"):
        contact, = cards_to_contacts(cards, source_id=source, region="")
        assert contact.email == cards[0].email and not contact.sip_uris


def test_bad_imported_email_does_not_discard_a_number_or_create_a_sip_address():
    for cards, errors in (
        parse_contacts_csv('Name,Phone,Email\nAnn,012,"ann@example.org,other@example.org"\n'),
        parse_vcards("BEGIN:VCARD\nFN:Ann\nTEL:012\nEMAIL:ann@example.org\\nBcc: other@example.org\nEND:VCARD\n"),
    ):
        assert len(errors) == 1 and "invalid email" in errors[0] and "@" not in errors[0]
        assert cards[0].numbers[0].raw == "012"
        assert not cards[0].email and not cards[0].sip_uris


def test_csv_outlook_export():
    text = (
        "First Name,Last Name,Company,Mobile Phone,Home Phone,Business Phone,Categories\r\n"
        "Jo,Bloggs,Acme,0501234567,,0412345678,Family; Work\r\n"
    )
    cards, errors = parse_contacts_csv(text)
    assert errors == [] and cards[0].name == "Jo Bloggs" and cards[0].organization == "Acme"
    assert [(n.raw, n.label) for n in cards[0].numbers] == [
        ("0501234567", "cell"),
        ("0412345678", "work"),
    ]
    assert cards[0].categories == {"Family", "Work"}


def test_csv_empty_and_blank_rows():
    assert parse_contacts_csv("") == ([], [])
    cards, errors = parse_contacts_csv("Name,Phone 1 - Value\r\n,\r\n")
    assert cards == [] and errors == []


def test_broken_card_reports_error_and_keeps_others():
    cards, errors = parse_vcards("BEGIN:VCARD\r\nFN:A\r\n" + GOOD_CARD)
    assert len(cards) == 1 and len(errors) == 1


def test_unterminated_last_card_reports_error():
    cards, errors = parse_vcards(GOOD_CARD + "BEGIN:VCARD\r\nFN:B\r\n")
    assert len(cards) == 1 and len(errors) == 1


def test_group_matches_urn_uuid_card_uid():
    text = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Pal\r\nUID:urn:uuid:abc\r\nTEL:111\r\nEND:VCARD\r\n"
        "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Crew\r\nUID:g1\r\nX-ADDRESSBOOKSERVER-KIND:group\r\n"
        "X-ADDRESSBOOKSERVER-MEMBER:urn:uuid:abc\r\nEND:VCARD\r\n"
    )
    contacts = cards_to_contacts(parse_vcards(text)[0], source_id="s", region="")
    assert [c.name for c in contacts] == ["Pal"]
    assert contacts[0].categories == {"Crew"}


def test_duplicate_ids_get_suffix_in_input_order():
    card = "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Same\r\nEND:VCARD\r\n"
    cards, errors = parse_vcards(card * 3)
    assert errors == []
    ids = [c.id for c in cards_to_contacts(cards, source_id="s", region="")]
    base = ids[0]
    assert ids == [base, base + "~2", base + "~3"]
    assert len(set(ids)) == 3


def test_duplicate_csv_rows_get_distinct_ids():
    cards, _ = parse_contacts_csv("Name\r\nSame\r\nSame\r\n")
    ids = [c.id for c in cards_to_contacts(cards, source_id="s", region="")]
    assert len(set(ids)) == 2 and ids[1] == ids[0] + "~2"


def test_csv_google_primary_marker_and_system_labels():
    text = (
        "Name,Labels,Phone 1 - Label,Phone 1 - Value\r\n"
        "Zed,* myContacts ::: * starred ::: Family,* Mobile,0501112222\r\n"
    )
    cards, errors = parse_contacts_csv(text)
    assert errors == []
    assert [(n.label, n.preferred) for n in cards[0].numbers] == [("cell", True)]
    assert cards[0].categories == {"Family"}


def test_lf_only_bom_lowercase_group_prefix_quoted_type_and_qp_soft_break():
    text = (
        "﻿begin:vcard\nversion:3.0\nuid:lf-1\nfn;charset=utf-8;encoding=quoted-printable:"
        "J=C3=A9r=\n=C3=B4me\nitem1.tel;type=\"cell,voice\":+961 3 123456\nend:vcard\n"
    )
    cards, errors = parse_vcards(text)
    assert errors == [] and len(cards) == 1
    assert cards[0].name == "Jérôme"
    assert [(n.raw, n.label) for n in cards[0].numbers] == [("+961 3 123456", "cell")]


PHOTO_BYTES = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 3


def _folded(text: str, width: int = 74) -> str:
    return "\r\n ".join(text[i : i + width] for i in range(0, len(text), width))


@pytest.mark.parametrize("header", [";base64,", r"\;base64\,", r";base64\,"])
def test_vcard_photo_base64_v3_and_data_uri_v4(header):
    import base64

    b64 = base64.b64encode(PHOTO_BYTES).decode()
    v3 = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Alice Example\r\nTEL:123\r\n"
        + _folded(f"PHOTO;ENCODING=b;TYPE=JPEG:{b64}")
        + "\r\nEND:VCARD\r\n"
    )
    v4 = (
        "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:Bob Example\r\nTEL:456\r\n"
        + _folded(f"PHOTO:data:image/jpeg{header}{b64}")
        + "\r\nEND:VCARD\r\n"
    )
    cards, errors = parse_vcards(v3 + v4)
    assert errors == []
    assert [c.photo for c in cards] == [PHOTO_BYTES, PHOTO_BYTES]


def test_vcard_photo_uri_oversized_and_broken_are_ignored(monkeypatch):
    import base64

    from custom_components.voip_stack.pbx.contacts import vcard

    monkeypatch.setattr(vcard, "MAX_PHOTO_INPUT", 64)
    big = base64.b64encode(b"x" * 65).decode()
    text = "".join(
        f"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Card {i}\r\nTEL:12{i}\r\n{photo}\r\nEND:VCARD\r\n"
        for i, photo in enumerate((
            "PHOTO;VALUE=uri:https://example.org/photo.jpg",
            f"PHOTO;ENCODING=b;TYPE=JPEG:{big}",
            "PHOTO;ENCODING=b;TYPE=JPEG:not*base64!",
            "PHOTO:data:image/jpeg;base64",
        ))
    )
    cards, errors = parse_vcards(text)
    assert errors == []
    assert [c.name for c in cards] == ["Card 0", "Card 1", "Card 2", "Card 3"]
    assert [c.photo for c in cards] == [b"", b"", b"", b""]


def test_cards_to_contacts_uses_photo_for():
    import base64

    b64 = base64.b64encode(PHOTO_BYTES).decode()
    text = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:u1\r\nFN:Alice Example\r\nTEL:123\r\n"
        f"PHOTO;ENCODING=b:{b64}\r\nEND:VCARD\r\n"
        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:u2\r\nFN:Bob Example\r\nTEL:456\r\nEND:VCARD\r\n"
    )
    cards, _ = parse_vcards(text)
    seen = []

    def photo_for(card):
        seen.append(card.uid)
        return "b" * 40 if card.photo else ""

    with_photos = cards_to_contacts(cards, source_id="ab1", region="LB", photo_for=photo_for)
    assert [c.photo for c in with_photos] == ["b" * 40, ""]
    assert seen == ["u1", "u2"]
    assert [c.photo for c in cards_to_contacts(cards, source_id="ab1", region="LB")] == ["", ""]


@pytest.mark.parametrize(("ranks", "expected"), [
    (("PREF=10", "PREF=2"), [False, True]),
    (("TYPE=pref", "TYPE=work"), [True, False]),
    (("PREF=1", "PREF=1"), [False, False]),
    (("PREF=0", "PREF=101"), [False, False]),
])
def test_one_touch_dial_only_uses_an_unambiguous_preferred_tel(ranks, expected):
    cards, errors = parse_vcards(f"BEGIN:VCARD\nVERSION:4.0\nFN:Test\nTEL;{ranks[0]}:123\nTEL;{ranks[1]}:456\nEND:VCARD\n")
    assert not errors
    assert [n.preferred for n in cards[0].numbers] == expected
