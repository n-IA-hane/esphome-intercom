"""Contact model and number normalization."""

import pytest

from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber, normalize_email
from custom_components.voip_stack.pbx.contacts.numbers import (
    caller_keys,
    dialable,
    normalize_number,
    with_e164,
)

pytestmark = pytest.mark.unit


def test_display_name_fallbacks():
    assert Contact(id="a", source_id="manual", name="", organization="ACME").display_name() == "ACME"
    assert Contact(id="a", source_id="manual", name="", numbers=(ContactNumber("03 123 456"),)).display_name() == "03 123 456"


def test_preferred_number_order():
    n = (ContactNumber("1", label="home"), ContactNumber("2", label="cell"), ContactNumber("3", preferred=True))
    assert Contact(id="a", source_id="s", name="x", numbers=n).preferred_number().raw == "3"
    assert Contact(id="a", source_id="s", name="x", numbers=n[:2]).preferred_number().raw == "2"
    assert Contact(id="a", source_id="s", name="x").preferred_number() is None


def test_round_trip_dict():
    c = Contact(id="a", source_id="s", name="x", categories=frozenset({"B", "A"}), share_override="hide")
    assert Contact.from_dict(c.to_dict()) == c and c.to_dict()["categories"] == ["A", "B"]


def test_email_is_optional_and_never_a_dial_target():
    original = Contact("ann", "manual", "Ann")
    assert "email" not in original.to_dict()
    assert Contact.from_dict(original.to_dict()).email == normalize_email("  ") == ""
    address = "Ann.Smith+alerts@sub-domain.example.org"
    saved = Contact.from_dict({**original.to_dict(), "email": f" {address} "})
    assert saved.email == saved.to_dict()["email"] == address
    assert saved.public_copy() == original and saved.portable_copy() == saved
    assert not saved.has_route() and not saved.has_directory_target()


@pytest.mark.parametrize("value", [
    None, 1, [], "no-at", "@example.org", "a@localhost", "a@@example.org",
    "a b@example.org", ".a@example.org", "a..b@example.org", "a.@example.org",
    "a@-example.org", "a@example-.org", "a@example..org", "a@ex_ample.org",
    "A <a@example.org>", "a@example.org,b@example.org", "a@example.org;b@example.org",
    "a@example.org\r\nBcc: other@example.org", "a@example.org\n", "\ta@example.org", "a\0@example.org",
    "a" * 65 + "@example.org", "a@" + "x" * 64 + ".org", "a@" + ("x" * 63 + ".") * 4 + "org",
])
def test_email_rejects_malformed_or_multiple_addresses(value):
    with pytest.raises(ValueError):
        Contact.from_dict({"id": "a", "source_id": "manual", "email": value})


def test_round_trip_with_numbers():
    c = Contact(
        id="a", source_id="s", name="x", organization="o",
        numbers=(ContactNumber("03 1", "+9613", "cell", True),),
        sip_uris=("sip:x@h",), extension="12", enabled=False,
        remote_uid="u", remote_etag="e",
    )
    assert Contact.from_dict(c.to_dict()) == c


def test_normalize_local_and_international():
    assert normalize_number("03 123 456", "LB") == "+9613123456"
    assert normalize_number("+961 3 123 456", "LB") == "+9613123456"
    assert normalize_number("00961 3 123456", "LB") == "+9613123456"
    assert normalize_number("kitchen", "LB") == ""


def test_caller_keys_forms():
    assert caller_keys("9613123456", "LB")[-1] == "+9613123456"
    assert caller_keys("03123456", "LB") == ("+9613123456",)
    assert caller_keys("anonymous", "LB") == () and caller_keys("", "LB") == ()


def test_dialable():
    assert dialable("+961 (3) 123-456") == "+9613123456" and dialable("*97") == "*97" and dialable("1+2") == "12"


def test_with_e164_fills_only_numbers():
    out = with_e164((ContactNumber("03 123 456"), ContactNumber("kitchen")), "LB")
    assert [n.e164 for n in out] == ["+9613123456", ""]


def test_region_is_case_insensitive():
    assert normalize_number("03 123 456", "lb") == "+9613123456"
    assert normalize_number("+9613123456", "") == "+9613123456"


def test_dialable_plus_only_leading():
    assert dialable("ext+1") == "1"
    assert dialable("(+961) 3") == "+9613"


def test_caller_keys_rejects_letters():
    assert caller_keys(" 1-800-FLOWERS", "US") == ()
    assert caller_keys("Restricted", "LB") == () and caller_keys("UNAVAILABLE", "LB") == ()


def test_photo_round_trips_and_rejects_bad_ids():
    photo = "a" * 40
    c = Contact(id="a", source_id="s", name="x", photo=photo)
    assert c.to_dict()["photo"] == photo
    assert Contact.from_dict(c.to_dict()) == c
    raw = c.to_dict()
    for bad in ("../x", "A" * 40, "a" * 39, "g" * 40, 7):
        raw["photo"] = bad
        assert Contact.from_dict(raw).photo == ""
    del raw["photo"]
    assert Contact.from_dict(raw).photo == ""


def test_roster_round_trip_keeps_photo_and_email():
    from dataclasses import replace

    from custom_components.voip_stack.pbx.contacts.legacy import (
        contact_from_roster_record,
        is_address_book_record,
        roster_record_from_contact,
    )
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber

    stored = Contact(id="alice", source_id=MANUAL_SOURCE, name="Alice Example", photo="d" * 40,
                     email="alice@example.org",
                     numbers=(ContactNumber(raw="+15550100", preferred=True),))
    record = roster_record_from_contact(stored)
    assert record["metadata"]["photo"] == "d" * 40 and is_address_book_record(record)
    edited = contact_from_roster_record(record, region="US", previous=stored)
    assert edited.photo == "d" * 40 and edited.email == stored.email
    assert stored.email not in str(record)
    # The roster never attaches a photo of its own: only the stored contact's survives.
    assert contact_from_roster_record(record, region="US").photo == ""
    assert "photo" not in roster_record_from_contact(replace(stored, photo=""))["metadata"]
