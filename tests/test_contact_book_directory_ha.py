"""Caller ID can use private contacts. Only shared contacts reach Assist."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigSubentry

from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha

MOM = "+9613123456"


def remote(source_id, uid, name, number, **fields):
    from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber

    return Contact(id=f"{source_id}:{uid}", source_id=source_id, name=name,
                   numbers=(ContactNumber(raw=number, preferred=True),),
                   remote_uid=uid, **fields)


def manual(contact_id, name, *numbers):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber

    return Contact(id=contact_id, source_id=MANUAL_SOURCE, name=name,
                   numbers=tuple(ContactNumber(raw=n, preferred=i == 0) for i, n in enumerate(numbers)))


@pytest.fixture
async def book_lab(lab):
    """The automation lab with a loaded store, one address-book source and the book attached."""
    from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook
    from custom_components.voip_stack.ha.contacts.runtime import async_attach_contacts
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    hass, entry, runtime = lab.hass, next(iter(lab.hass.config_entries.async_entries("voip_stack"))), lab.runtime
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="address_book", title="Phone", unique_id="address_book:ab1",
        data={"share_mode": "caller_id_only", "precedence": 0}))
    lab.source_id = next(s.subentry_id for s in entry.subentries.values() if s.subentry_type == "address_book")
    store = ContactStore(hass, entry.entry_id)
    await store.async_load()
    store.update_settings(home_region="LB")
    runtime.contacts = store
    lab.store, lab.entry = store, entry
    coordinator = entry_phonebook(hass, runtime)
    coordinator.async_refresh = AsyncMock()
    lab.refresh = coordinator.async_refresh
    lab.unsubscribe = async_attach_contacts(hass, entry, runtime)
    yield lab
    lab.unsubscribe()


async def test_remote_contact_names_trunk_caller(hass, book_lab):
    book_lab.store.replace_partition(book_lab.source_id, [remote(book_lab.source_id, "u1", "Mom", MOM)])
    assert book_lab.runtime.directory.caller_display_name("03123456") == "Mom"
    assert book_lab.runtime.directory.caller_display_name(MOM) == "Mom"


async def test_internal_literal_match_wins(hass, book_lab):
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    directory = book_lab.runtime.directory
    directory.replace([*directory.snapshot(), RosterEntry("alice", name="Alice Account", extension="101")])
    book_lab.store.replace_partition(book_lab.source_id, [remote(book_lab.source_id, "u1", "Remote 101", "101")])
    assert directory.caller_display_name("101") == "Alice Account"
    directory.replace([RosterEntry("alice", name="Alice Account", number=MOM)])
    book_lab.store.replace_partition(book_lab.source_id, [remote(book_lab.source_id, "u1", "Other", MOM)])
    assert directory.caller_match(MOM) == ("Alice Account", None)


async def test_remote_contact_is_not_routable(hass, book_lab):
    from custom_components.voip_stack.ha.contacts.projection import remote_roster_entry
    from custom_components.voip_stack.pbx.plan.roster import parse_roster_json

    contact = remote(book_lab.source_id, "u1", "Mom", MOM)
    book_lab.store.replace_partition(book_lab.source_id, [contact])
    directory = book_lab.runtime.directory
    generation = directory.generation
    assert directory.resolve("Mom") is None
    assert directory.resolve(MOM) is None
    assert directory.resolve_reference(contact.id) is None
    assert all("Mom" not in (row.name, row.display_name) for row in directory.snapshot())
    (row,) = parse_roster_json([remote_roster_entry(contact)])
    assert list(directory.dial_users(row)) == []
    assert directory.generation == generation


async def test_manual_contact_multi_number_lookup(hass, book_lab):
    book_lab.store.upsert_manual([manual("dad", "Dad", "+9613111111", "+9613222222")])
    directory = book_lab.runtime.directory
    assert directory.caller_display_name("+9613222222") == "Dad"
    assert directory.caller_display_name("03222222") == "Dad"
    assert directory.resolve("+9613222222") is None


async def test_store_change_triggers_single_refresh(hass, book_lab):
    rows = [remote(book_lab.source_id, f"u{i}", f"Person {i}", f"+9613{100000 + i}") for i in range(300)]
    book_lab.refresh.reset_mock()
    book_lab.store.replace_partition(book_lab.source_id, rows)
    await hass.async_block_till_done()
    book_lab.refresh.assert_awaited_once_with(deliver=True)
    assert len(book_lab.runtime.directory.contact_book.all()) == 300


async def test_region_change_applies_without_resync(hass, book_lab):
    book_lab.store.replace_partition(book_lab.source_id, [remote(book_lab.source_id, "u1", "Mom", "03123456")])
    directory = book_lab.runtime.directory
    assert directory.caller_display_name("03123456") == "Mom"
    book_lab.store.update_settings(home_region="US")
    await hass.async_block_till_done()
    assert directory.caller_display_name("03123456") == ""
    book_lab.store.update_settings(home_region="LB")
    assert directory.caller_display_name("03123456") == "Mom"


async def test_disabled_source_does_not_name_callers(hass, book_lab):
    from custom_components.voip_stack.ha.contacts.runtime import source_policies

    book_lab.store.replace_partition(book_lab.source_id, [remote(book_lab.source_id, "u1", "Mom", MOM)])
    subentry = book_lab.entry.subentries[book_lab.source_id]
    book_lab.hass.config_entries.async_update_subentry(
        book_lab.entry, subentry, data={**subentry.data, "enabled": False})
    assert set(source_policies(book_lab.entry)) == {"manual"}
    book_lab.store.update_settings(esp_reserve=9)  # any store change rebuilds
    assert book_lab.runtime.directory.caller_display_name(MOM) == ""


async def test_source_policy_reads_subentry_data(hass, book_lab):
    from custom_components.voip_stack.ha.contacts.runtime import source_policies

    subentry = book_lab.entry.subentries[book_lab.source_id]
    book_lab.hass.config_entries.async_update_subentry(book_lab.entry, subentry, data={
        "precedence": 3, "share_mode": "categories", "share_categories": ["Family"]})
    policy = source_policies(book_lab.entry)[book_lab.source_id]
    assert (policy.precedence, policy.share_mode, policy.share_categories) == (3, "categories", frozenset({"Family"}))


async def test_manual_contact_dicts_follow_book_sharing(hass, book_lab):
    from custom_components.voip_stack.ha.configuration.store import manual_contact_dicts

    book_lab.store.upsert_manual([replace(manual("dad", "Dad", "+9613111111"), share_override="hide"),
                                  manual("mom", "Mom", "+9613123456")])
    shared = {row["id"]: row["metadata"]["directory_shared"] for row in manual_contact_dicts(book_lab.entry)
              if row["metadata"].get("contact_source") == "manual"}
    assert shared == {"dad": False, "mom": True}


async def test_assist_resolves_remote_contact_to_number(hass, book_lab, monkeypatch):
    from custom_components.voip_stack.ha.assist import assist_intents

    monkeypatch.setattr(assist_intents, "_voip_devices", AsyncMock(return_value=[]))
    book_lab.store.replace_partition(book_lab.source_id, [remote(book_lab.source_id, "u1", "Mom", MOM)])
    private = await assist_intents._phonebook_contacts(hass)
    assert not any(c.canonical == MOM or "Mom" in c.tokens for c in private)
    book_lab.store.set_share_override(f"{book_lab.source_id}:u1", "share")
    candidates = await assist_intents._phonebook_contacts(hass)
    mom = next(item for item in candidates if item.canonical == MOM)
    assert "Mom" in mom.tokens
    resolution = assist_intents._resolve_contact_name("call Mom".removeprefix("call "), candidates)
    assert resolution.canonical == MOM and not resolution.error


async def test_unique_private_number_names_peer_without_rewriting_original_from(hass, book_lab):
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.core.sip import parse_sip_uri
    from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
    from custom_components.voip_stack.ha.directory.call_photo import offered_photo
    from custom_components.voip_stack.ha.sip.ingress import SipIngressPolicy
    from custom_components.voip_stack.drivers.sip.sip_server_state import SipInitialInvite

    runtime = book_lab.runtime
    runtime.trunk_configs["remote"] = normalized_trunk_config(
        {"trunk_enabled": True, "trunk_server": "127.0.0.7", "trunk_options_interval": 0})
    book_lab.store.replace_partition(book_lab.source_id, [remote(book_lab.source_id, "u1", "Mom", MOM)])
    # An admitted peer trunk call: admission already bound it to the trunk's account.
    invite = SipInitialInvite(
        source_host="127.0.0.7", source_port=5060, received_via_trunk=True, trunk_id="remote",
        authenticated_username="remote_pbx", caller_uri=parse_sip_uri(f"sip:{MOM}@peer.example"),
        request_uri=parse_sip_uri("sip:Casa@home.example"), target="Casa", caller=MOM,
        call_id="from-name", cseq="1 INVITE",
    )
    policy = SipIngressPolicy(hass, runtime.transport_config, "127.0.0.1", None)

    def admitted(from_header, *, privacy=False):
        invite_ = replace(invite, caller="Provider Name")
        request = sip.parse_message(sip.build_request("INVITE", str(invite.request_uri), [
            ("Via", "SIP/2.0/UDP 127.0.0.7:5060;branch=z9hG4bK-from"), ("From", from_header + ";tag=peer"),
            ("To", "<sip:Casa@home.example>"), ("Call-ID", "from-name"), ("CSeq", "1 INVITE"),
            *([("Privacy", "id")] if privacy else [])]))
        return policy.identity_for_invite(request, invite_)

    named = admitted(f'"Provider Name" <sip:{MOM}@peer.example>')
    from custom_components.voip_stack.ha.sip.caller_identity import outbound_identity
    assert (named.caller_name, named.caller_number, named.caller) == ("Provider Name", MOM, "Mom")
    forwarded = outbound_identity(hass, {"trunk_caller_id_policy": "caller"}, invite=named)
    assert (forwarded.name, forwarded.user) == ("Provider Name", MOM)
    private = admitted(f'"Provider Name" <sip:{MOM}@peer.example>', privacy=True)
    assert (private.caller, private.routing_caller) == ("Anonymous", "anonymous")
    from custom_components.voip_stack.ha.composition.routing.incoming_offer import incoming_presentation
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
    destination = RouteDecision(RouteAction.FORWARD, target="bedroom1")
    assert incoming_presentation(hass, named, "", destination, None).caller_number == MOM
    assert incoming_presentation(hass, private, "", destination, None).caller_number == "anonymous"
    forwarded = outbound_identity(hass, {"trunk_caller_id_policy": "caller"}, invite=private)
    assert (forwarded.name, forwarded.user) == ("Anonymous", "anonymous")
    anonymous = replace(invite, caller=MOM)
    request = sip.parse_message(sip.build_request("INVITE", str(invite.request_uri), [
        ("Via", "SIP/2.0/UDP 127.0.0.7:5060;branch=z9hG4bK-bare"), ("From", f"<sip:{MOM}@peer.example>;tag=peer"),
        ("To", "<sip:Casa@home.example>"), ("Call-ID", "bare-from"), ("CSeq", "1 INVITE")]))
    assert policy.identity_for_invite(request, anonymous).caller == "Mom"
    book_lab.store.replace_partition(book_lab.source_id, [
        remote(book_lab.source_id, "u1", "Mom", MOM),
        remote(book_lab.source_id, "u2", "Dad", MOM)])
    assert admitted(f'"Provider Name" <sip:{MOM}@peer.example>').caller == "Provider Name"
    assert policy.identity_for_invite(request, anonymous).caller == MOM

    original = remote(book_lab.source_id, "a", "Mom", MOM, share_override="share", photo="a" * 40)
    book_lab.store.replace_partition(book_lab.source_id, [original])
    named = policy.identity_for_invite(request, anonymous)
    offer = incoming_presentation(hass, named, "", destination, None)
    assert offer.caller_photo_ref == (original.source_id, original.id)
    # A refresh between admission and a later dial attempt cannot substitute
    # a namesake, even if both the display name and the number are unchanged.
    replacement = remote(book_lab.source_id, "b", "Mom", MOM, share_override="share", photo="b" * 40)
    book_lab.store.replace_partition(book_lab.source_id, [replacement])
    assert incoming_presentation(hass, named, "", destination, None).caller_photo_ref is None
    assert incoming_presentation(hass, private, "", destination, None).caller_photo_ref is None
    fresh = policy.identity_for_invite(request, anonymous)
    renewed = incoming_presentation(hass, fresh, "", destination, None)
    assert offered_photo(hass, "bedroom1", renewed.caller_photo_ref, caller=renewed.caller_contact) == replacement.photo
    # Keep the UID and photo but move the number after the offer was created.
    moved = replace(replacement, numbers=(replace(replacement.numbers[0], raw="+9613222222"),))
    book_lab.store.replace_partition(book_lab.source_id, [moved])
    assert not offered_photo(hass, "bedroom1", renewed.caller_photo_ref, caller=renewed.caller_contact)


async def test_assist_resolves_number_less_remote_contact_to_its_sip_uri(hass, book_lab, monkeypatch):
    from custom_components.voip_stack.ha.assist import assist_intents

    monkeypatch.setattr(assist_intents, "_voip_devices", AsyncMock(return_value=[]))
    door = remote(book_lab.source_id, "door", "Front door", MOM, sip_uris=("sip:front@door.example",))
    door = replace(door, numbers=(), share_override="share")
    book_lab.store.replace_partition(book_lab.source_id, [door])
    candidates = await assist_intents._phonebook_contacts(hass)
    resolution = assist_intents._resolve_contact_name("Front door", candidates)
    assert resolution.canonical == "sip:front@door.example" and not resolution.error


async def test_assist_resolves_a_manual_contact_without_ambiguity(hass, book_lab, monkeypatch):
    """A manual contact is a directory row already; the book must not add a second candidate."""
    from custom_components.voip_stack.ha.assist import assist_intents
    from .test_contact_sharing_ldap_ha import manual_row

    monkeypatch.setattr(assist_intents, "_voip_devices", AsyncMock(return_value=[]))
    dad = manual("dad", "Dad", "+961 3 999999")
    book_lab.store.upsert_manual([dad])
    book_lab.runtime.directory.upsert(manual_row(dad))
    candidates = await assist_intents._phonebook_contacts(hass)
    resolution = assist_intents._resolve_contact_name("Dad", candidates)
    assert not resolution.error and resolution.canonical == "Dad"


async def test_export_phonebook_lists_synced_contacts_without_touching_the_roster(hass, book_lab, monkeypatch):
    import json
    from homeassistant.core import ServiceCall
    from custom_components.voip_stack.ha.services import phonebook_services

    async def refreshed(_hass):
        return []

    monkeypatch.setattr(phonebook_services, "async_refresh_directory", refreshed)
    book_lab.store.upsert_manual([manual("dad", "Dad", "+9613999999")])
    book_lab.store.replace_partition(book_lab.source_id, [
        remote(book_lab.source_id, "u1", "Mom", MOM), remote(book_lab.source_id, "u2", "Aunt", "+9613555555")])
    book_lab.store.set_share_override(f"{book_lab.source_id}:u1", "share")

    async def no_delivery(_hass):
        raise AssertionError("An export must not provision devices")

    handlers = phonebook_services.build_phonebook_service_handlers(no_delivery)
    result = await handlers["export_phonebook"](ServiceCall(hass, "voip_stack", "export_phonebook", {}))
    # The roster stays what set_contacts can restore: no synced contact appears in it.
    assert json.loads(result["roster_json"])["contacts"] == []
    assert set(result) == {"roster_json"}
    result = await handlers["export_phonebook"](ServiceCall(
        hass, "voip_stack", "export_phonebook", {"include_contacts": True}))
    rows = {row["id"]: row for row in result["contacts"]}
    assert set(rows) == {"dad", f"{book_lab.source_id}:u1", f"{book_lab.source_id}:u2"}
    mom = rows[f"{book_lab.source_id}:u1"]
    assert (mom["source_id"], mom["share_override"], mom["shared"], mom["source_title"]) == (
        book_lab.source_id, "share", True, "Phone")
    assert rows[f"{book_lab.source_id}:u2"]["shared"] is False
    assert (rows["dad"]["source_id"], rows["dad"]["source_title"]) == ("manual", "manual")
    assert "password" not in json.dumps(result).lower()
