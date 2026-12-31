"""Which roster records move into the contact store, and how they convert."""

import pytest

from custom_components.voip_stack.pbx.contacts.legacy import (
    ADDRESS_BOOK_FIELDS,
    contact_from_roster_record,
    is_address_book_record,
    roster_record_from_contact,
)
from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber

pytestmark = pytest.mark.unit

PLAIN = {"id": "a", "name": "A", "number": "1", "port": 0, "address": "", "sip_profile": "auto"}


def test_address_book_fields_are_exact():
    assert ADDRESS_BOOK_FIELDS == {"id", "name", "number", "extension", "sip_uri", "enabled", "type"}


def test_plain_contact_is_address_book():
    assert is_address_book_record(PLAIN)


def test_defaulted_device_fields_count_as_absent():
    assert is_address_book_record({
        **PLAIN, "ha_bridge": False, "dahua_audio": "auto", "extension": "", "sip_uri": "",
        "enabled": False, "type": "contact", "metadata": {},
    })
    assert is_address_book_record({"id": "a", "name": "A", "metadata": {
        "contact_source": "manual", "directory_shared": True,
        "contact_numbers": ["1"], "categories": ["x"],
    }})


def test_service_default_metadata_flags_count_as_absent():
    # add_contact always supplies conference_ring=False, which lands in metadata.
    assert is_address_book_record({"id": "a", "name": "A", "metadata": {"conference_ring": False}})
    assert is_address_book_record({"id": "a", "name": "A", "metadata": {"ring_group": "", "transport": None}})
    assert not is_address_book_record({"id": "a", "name": "A", "metadata": {"conference_ring": True}})


@pytest.mark.parametrize("extra", [
    {"address": "10.0.0.5"},
    {"port": 5060},
    {"sip_profile": "dahua"},
    {"dahua_audio": "pcm"},
    {"metadata": {"transport": "udp"}},
    {"metadata": {"ring_group": "x"}},
    {"metadata": {"conference_group": "x"}},
    {"metadata": {"sip_port": 5062}},
    {"metadata": {"virtual_endpoint": "automation"}},
    {"ha_bridge": True},
    {"type": "automation"},
    {"timeout": 30},
    {"fallback_destination": "100"},
    {"unknown_field": "value"},
])
def test_device_fields_keep_subentry(extra):
    assert not is_address_book_record({"id": "a", "name": "A", **extra})


def test_non_mapping_metadata_keeps_subentry():
    assert not is_address_book_record({"id": "a", "name": "A", "metadata": ["x"]})


def test_roster_record_converts_to_a_single_number_that_nobody_marked_as_preferred():
    contact = contact_from_roster_record(
        {"id": "pizza", "name": "Pizza", "number": "02 1234 5678", "extension": "55",
         "sip_uri": "sip:p@example.net", "enabled": False},
        region="IT",
    )
    assert contact.source_id == MANUAL_SOURCE and contact.id == "pizza"
    assert contact.name == "Pizza" and contact.extension == "55" and not contact.enabled
    assert contact.sip_uris == ("sip:p@example.net",)
    assert len(contact.numbers) == 1
    only = contact.numbers[0]
    assert only.raw == "02 1234 5678" and not only.preferred and only.e164 == "+390212345678"
    assert contact.default_number() is only


def test_roster_record_without_number_has_no_numbers():
    contact = contact_from_roster_record({"name": "Nameonly"}, region="")
    assert contact.id == "Nameonly" and contact.numbers == ()


def test_region_is_data_not_hardcoded():
    row = {"id": "x", "name": "X", "number": "2025550123"}
    assert contact_from_roster_record(row, region="US").numbers[0].e164 == "+12025550123"
    assert contact_from_roster_record(row, region="").numbers[0].e164 == ""


def test_roster_record_roundtrip_keeps_numbers_categories_and_previous_extras():
    previous = Contact(
        id="c", source_id=MANUAL_SOURCE, name="C", organization="Acme",
        numbers=(ContactNumber("111", label="cell", preferred=True), ContactNumber("222", label="work")),
        sip_uris=("sip:a@x", "sip:b@x"), categories=frozenset({"family"}), share_override="hide",
    )
    record = roster_record_from_contact(previous, shared=True)
    assert record == {
        "id": "c", "name": "C", "extension": "", "number": "111", "sip_uri": "sip:a@x", "enabled": True,
        "metadata": {"contact_source": "manual", "directory_shared": True, "quick_dial": False,
                     "contact_numbers": ["111", "222"], "categories": ["family"]},
    }
    assert is_address_book_record(record)
    again = contact_from_roster_record(record, region="", previous=previous)
    assert again.numbers == previous.numbers
    assert again.sip_uris == previous.sip_uris
    assert again.categories == previous.categories
    assert again.organization == "Acme" and again.share_override == "hide"


def test_shared_flag_comes_from_caller():
    contact = Contact(id="c", source_id=MANUAL_SOURCE, name="C")
    assert roster_record_from_contact(contact, shared=False)["metadata"]["directory_shared"] is False
    assert roster_record_from_contact(contact, shared=False)["number"] == ""
