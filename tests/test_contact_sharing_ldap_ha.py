"""Only the shared set reaches handsets and cards; managed ESPs get a 64-entry budget."""

import asyncio
import json
from dataclasses import replace

import pytest
from homeassistant.config_entries import ConfigSubentry

from .test_ldap_directory_ha import BASE, bind, collect, equality, parts, receive, response, search, tlv
from .test_managed_phones_ha import phone_record
from .test_phone_services_ha import (
    custom_integration_path as custom_integration_path,
    managed as managed,
    phone_lab as phone_lab,
)
from .test_phone_services_lifecycle_ha import start

pytestmark = [pytest.mark.ha, pytest.mark.usefixtures("socket_enabled")]

BIND_PASSWORD = b"fixture-only-password"
HOST = "pbx.example.org"
PORT = 5060
DAD = "+9613999999"
PHOTO = "a" * 40
PHOTO_URL = f"http://192.0.2.10:8123/api/voip_stack/contact_photo/token/{PHOTO}.jpg"


def contact(source, uid, name, *numbers, **fields):
    from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber

    return Contact(id=f"{source}:{uid}", source_id=source, name=name,
                   numbers=tuple(ContactNumber(raw=n, preferred=i == 0) for i, n in enumerate(numbers)),
                   remote_uid=uid, **fields)


def manual_contact(contact_id, name, *numbers, **fields):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber

    return Contact(id=contact_id, source_id=MANUAL_SOURCE, name=name,
                   numbers=tuple(ContactNumber(raw=n, preferred=i == 0) for i, n in enumerate(numbers)), **fields)


def manual_row(item):
    from custom_components.voip_stack.pbx.contacts.legacy import roster_record_from_contact
    from custom_components.voip_stack.pbx.plan.roster import parse_roster_json

    return parse_roster_json([roster_record_from_contact(item, shared=item.share_override != "hide")])[0]


def book_of(contacts, **modes):
    from custom_components.voip_stack.pbx.contacts.book import ContactBook, SourcePolicy

    policies = {source: SourcePolicy(source, index, mode) for index, (source, mode) in enumerate(modes.items())}
    return ContactBook(contacts, policies, "LB")


def internal_rows(count):
    """"kitchen" models a managed ESP: its registry and directory kind is sip_account."""
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    rows = [RosterEntry("kitchen", name="Kitchen", extension="100", sip_uri=f"sip:kitchen@{HOST}",
                        metadata={"endpoint_id": "kitchen", "endpoint_kind": "sip_account", "registered": True}),
            RosterEntry("desk", name="Desk", extension="101", sip_uri=f"sip:desk@{HOST}",
                        metadata={"endpoint_id": "desk", "endpoint_kind": "sip_account", "registered": True})]
    for index in range(count - 1):  # "desk" is internal too
        name = f"user{index:02d}"
        rows.append(RosterEntry(name, name=f"User {index:02d}", extension=f"2{index:02d}",
                                sip_uri=f"sip:{name}@{HOST}",
                                metadata={"endpoint_id": name, "endpoint_kind": "sip_account"}))
    return rows


def make_directory(internal, book, extra_rows=()):
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory

    value = PhoneDirectory([*internal_rows(internal), *extra_rows])
    value.set_contact_book(book)
    return value


@pytest.fixture
async def make_server():
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from custom_components.voip_stack.pbx.contacts.numbers import dialable
    from custom_components.voip_stack.core.sip import SipUri

    started = []

    async def make(directory, reserve=8, photo_uri=None):
        async def authenticate(username, password):
            return username if username in {"kitchen", "desk"} and password == BIND_PASSWORD else None

        server = LdapDirectoryServer(
            directory, authenticate,
            contact_book=lambda: directory.contact_book,
            number_uri=lambda number: str(SipUri(dialable(number), HOST, PORT)),
            esp_reserve_for=lambda principal: reserve if principal == "kitchen" else None,
            photo_uri=photo_uri)
        await server.async_start("127.0.0.1", 0)
        started.append(server)
        return server

    yield make
    for server in started:
        await server.async_close()
    await asyncio.sleep(0)


async def query(server, username="kitchen", *, managed=True, filter=None, attributes=("cn", "uid", "telephoneNumber", "labeledURI", "ou")):
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    try:
        packet = bind(username=username)
        if managed and username == "kitchen":
            packet = packet.replace(b"ou=accounts,", b"ou=espbooks,")
        writer.write(packet)
        await writer.drain()
        assert response(await receive(reader)) == (1, 0x61, 0)
        writer.write(search(filter=filter, attributes=attributes, size=256))
        await writer.drain()
        frames = await collect(reader, 2)
    finally:
        writer.close()
        await writer.wait_closed()
    assert response(frames[-1]) == (2, 0x65, 0)
    rows = []
    for frame in frames:
        if response(frame)[1] != 0x64:
            continue
        fields = parts(parts(parts(frame)[0][1])[1][1])
        rows.append((fields[0][1].decode(), {
            parts(item[1])[0][1].decode(): tuple(value[1].decode() for value in parts(parts(item[1])[1][1]))
            for item in parts(fields[1][1])}))
    return rows


def contacts_only(rows):
    return [(dn, attrs) for dn, attrs in rows if attrs.get("ou") == ("contact",)]


def many(count, source="src", prefix="Ann"):
    return [contact(source, f"u{index:02d}", f"{prefix} {index:02d}", f"+961370{index:04d}") for index in range(count)]


# --- sensor ---------------------------------------------------------------------------------


@pytest.fixture
async def sensor_lab(managed):
    from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook
    from custom_components.voip_stack.ha.contacts.runtime import async_attach_contacts
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    lab = managed
    hass, entry = lab.hass, lab.entry
    for key, mode in (("shared", "all"), ("private", "caller_id_only")):
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="address_book", title=key, unique_id=f"address_book:{key}",
            data={"share_mode": mode, "precedence": 0}))
    ids = {sub.title: sub.subentry_id for sub in entry.subentries.values() if sub.subentry_type == "address_book"}
    store = ContactStore(hass, entry.entry_id)
    await store.async_load()
    store.update_settings(home_region="LB")
    lab.runtime.contacts = store
    lab.store, lab.sources = store, ids
    lab.coordinator = entry_phonebook(hass, lab.runtime)
    await lab.coordinator.async_start()
    lab.unsubscribe = async_attach_contacts(hass, entry, lab.runtime)
    yield lab
    lab.unsubscribe()
    await lab.coordinator.async_close()


async def test_sensor_carries_only_shared_set(hass, sensor_lab):
    lab = sensor_lab
    shared, private = lab.sources["shared"], lab.sources["private"]
    lab.store.replace_partition(shared, [contact(shared, "dad", "Dad", "+961 3 999999")])
    lab.store.replace_partition(private, [contact(private, "mom", "Mom", "+9613123456")])
    lab.store.upsert_manual([manual_contact("secret", "Secret", "+9613000001", share_override="hide"),
                             manual_contact("pal", "Pal", "+9613000002")])
    await hass.async_block_till_done()
    rows = json.loads(lab.coordinator.roster_json)["contacts"]
    names = {row["name"] for row in rows}
    assert {"Dad", "Pal"} <= names and not names & {"Mom", "Secret"}
    dad = next(row for row in rows if row["name"] == "Dad")
    assert dad["number"] == DAD and dad["extension"] == "" and dad["metadata"]["contact_source"] == shared
    assert names - {"Ingresso"} == {"Dad", "Pal"} and lab.coordinator.count == len(rows)
    assert "Dad" not in lab.coordinator.phonebook and "Pal" not in lab.coordinator.phonebook


async def test_contact_email_is_absent_from_the_sensor_card_esp_and_ldap(hass, sensor_lab, make_server):
    from custom_components.voip_stack.ha.contacts.projection import shared_set_signature
    from custom_components.voip_stack.ha.contacts.runtime import export_contacts
    from custom_components.voip_stack.ha.web.phonebook_search import directory_page

    lab = sensor_lab
    source = lab.sources["shared"]
    address = "private@example.org"
    local = manual_contact("pal", "Pal", "+9613000002", email=address)
    dad = contact(source, "dad", "Dad", DAD, email=address)
    lab.store.upsert_manual([local])
    lab.store.replace_partition(source, [dad, contact(source, "empty", "No target", email=address)])
    lab.store.set_presentation([(source, dad.id)], quick_dial=True, ringtone_id=None)
    await hass.async_block_till_done()
    book = lab.runtime.directory.contact_book
    assert {c.name for c in book.shared()} == {"Pal", "Dad"}
    assert all("email" not in c.to_dict() for c in book.shared())
    assert book.search(address, shared=True) == ([], 0)
    assert directory_page(book, address, 0, 10)["total"] == 0
    assert address not in str(directory_page(book, "", 0, 10))
    assert address not in lab.coordinator.roster_json
    assert address not in str(export_contacts(lab.entry, lab.store))
    directory = make_directory(2, book, [manual_row(local)])
    server = await make_server(directory)
    for user in ("desk", "kitchen"):
        rows = await query(server, user, attributes=("*",))
        assert {attrs["cn"][0] for _, attrs in contacts_only(rows)} == {"Pal", "Dad"}
        assert address not in str(rows)
    signature = shared_set_signature(book, 8)
    lab.store.upsert_manual([replace(local, email="new@example.org")])
    await hass.async_block_till_done()
    assert shared_set_signature(lab.runtime.directory.contact_book, 8) == signature


async def test_remote_contact_without_number_uses_its_sip_uri_on_the_sensor(hass, sensor_lab):
    lab = sensor_lab
    shared = lab.sources["shared"]
    lab.store.replace_partition(shared, [
        contact(shared, "door", "Front door", sip_uris=("sip:front@door.example",)),
        contact(shared, "nobody", "Nobody"),
    ])
    await hass.async_block_till_done()
    rows = json.loads(lab.coordinator.roster_json)["contacts"]
    door = next(row for row in rows if row["name"] == "Front door")
    assert (door["number"], door["sip_uri"]) == ("", "sip:front@door.example")
    assert "Nobody" not in {row["name"] for row in rows}


async def test_bad_remote_contacts_do_not_stop_the_sensor(hass, sensor_lab):
    lab = sensor_lab
    shared = lab.sources["shared"]
    lab.store.replace_partition(shared, [
        contact(shared, "dad", "Dad", "+961 3 999999"),
        contact(shared, "long", "م" * 600, "+9613000005"),  # 1200 bytes: over the roster's 1024-byte name limit
        contact(shared, "uri", "Bad URI", sip_uris=("front door",)),
        contact(shared, "door", "Front door", sip_uris=("sip:front@door.example",)),
    ])
    await hass.async_block_till_done()
    names = {row["name"] for row in json.loads(lab.coordinator.roster_json)["contacts"]}
    assert {"Dad", "Front door"} <= names and not names & {"م" * 600, "Bad URI"}
    assert lab.coordinator.count == len(json.loads(lab.coordinator.roster_json)["contacts"])
    lab.store.upsert_manual([manual_contact("pal", "Pal", "+9613000002")])
    await hass.async_block_till_done()
    assert "Pal" in {row["name"] for row in json.loads(lab.coordinator.roster_json)["contacts"]}


async def test_editing_one_contact_rebuilds_only_its_own_row(hass, sensor_lab, monkeypatch):
    """With 900 contacts, rebuilding every row stopped Home Assistant for more than half a second."""
    from custom_components.voip_stack.ha.contacts import projection

    lab, built = sensor_lab, []
    shared = lab.sources["shared"]
    original = projection.remote_roster_entry
    monkeypatch.setattr(projection, "remote_roster_entry",
                        lambda item, target=None: built.append(item.name) or original(item, target))
    people = [contact(shared, f"r{i}", f"Row {i}", f"+96130001{i:02}") for i in range(20)]
    lab.store.replace_partition(shared, people)
    await hass.async_block_till_done()
    assert sorted(built) == sorted(item.name for item in people)
    built.clear()
    lab.store.replace_partition(shared, [replace(people[0], name="Renamed"), *people[1:]])
    await hass.async_block_till_done()
    assert built == ["Renamed"]
    names = {row["name"] for row in json.loads(lab.coordinator.roster_json)["contacts"]}
    assert {"Renamed", "Row 1", "Row 19"} <= names and "Row 0" not in names


def test_remote_projection_prefers_the_number_and_falls_back_to_the_first_sip_uri():
    from custom_components.voip_stack.ha.contacts.projection import is_publishable, remote_roster_entry

    both = contact("src", "a", "Both", "+961 3 111111", sip_uris=("sip:both@x.example",))
    uri_only = contact("src", "b", "Uri only", sip_uris=("sip:one@x.example", "sip:two@x.example"))
    neither = contact("src", "c", "Neither")
    assert (remote_roster_entry(both)["number"], remote_roster_entry(both)["sip_uri"]) == ("+9613111111", "")
    assert (remote_roster_entry(uri_only)["number"], remote_roster_entry(uri_only)["sip_uri"]) == ("", "sip:one@x.example")
    assert [is_publishable(item) for item in (both, uri_only, neither)] == [True, True, False]


def test_remote_sip_uri_is_published_only_when_parseable():
    from custom_components.voip_stack.ha.contacts.projection import is_publishable, remote_dial_target, valid_sip_uri

    assert [valid_sip_uri(value) for value in ("sip:a@x.example", "sips:a@x.example:5061", "front door", "tel:+1", "",
                                               "sip:a@x.example\nVia: x", "sip:")] == [True, True, False, False, False, False, False]
    fallback = contact("src", "a", "Fallback", sip_uris=("front door", "sip:ok@x.example"))
    broken = contact("src", "b", "Broken", sip_uris=("front door",))
    assert remote_dial_target(fallback) == ("", "sip:ok@x.example")
    assert remote_dial_target(broken) == ("", "") and not is_publishable(broken)


# --- LDAP records ---------------------------------------------------------------------------


async def test_ldap_remote_record_shape(make_server):
    dad = contact("src", "dad", "Dad", "+961 3 999999", "03 888888", "+961 3 999999")
    directory = make_directory(2, book_of([dad], src="all"))
    rows = await query(await make_server(directory), "desk", filter=equality("cn", b"Dad"))
    (dn, attrs), = rows
    from custom_components.voip_stack.pbx.contacts.book import ldap_contact_uid

    assert dn == f"uid={ldap_contact_uid(dad)},ou=contact,{BASE}"
    assert attrs["ou"] == ("contact",)
    assert attrs["telephonenumber"] == (DAD, "03888888")
    assert attrs["labeleduri"] == (f"sip:{DAD}@{HOST}:{PORT}",)


async def test_ldap_remote_contact_without_number_uses_its_sip_uri(make_server):
    items = [contact("src", "door", "Front door", sip_uris=("sip:front@door.example", "sip:other@door.example")),
             contact("src", "nobody", "Nobody")]
    directory = make_directory(1, book_of(items, src="all"))
    rows = await query(await make_server(directory), "desk")
    (dn, attrs), = [row for row in contacts_only(rows)]
    assert attrs["cn"] == ("Front door",)
    assert attrs["labeleduri"] == ("sip:front@door.example",)
    assert "telephonenumber" not in attrs
    assert "Nobody" not in {attrs["cn"][0] for _, attrs in contacts_only(rows)}


async def test_ldap_does_not_publish_an_unparseable_sip_uri(make_server):
    items = [contact("src", "bad", "Bad URI", sip_uris=("front door",)),
             contact("src", "good", "Good URI", sip_uris=("sip:front@door.example",))]
    rows = await query(await make_server(make_directory(1, book_of(items, src="all"))), "desk")
    published = {attrs["cn"][0]: attrs for _, attrs in contacts_only(rows)}
    assert set(published) == {"Good URI"} and published["Good URI"]["labeleduri"] == ("sip:front@door.example",)


async def test_ldap_manual_contact_publishes_every_number_in_order(make_server):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    mum = manual_contact("mum", "Mum", "+961 3 111111", "+9613222222", "+961 3 111111")
    directory = make_directory(1, book_of([mum], **{MANUAL_SOURCE: "all"}), [manual_row(mum)])
    rows = await query(await make_server(directory), "desk", filter=equality("cn", b"Mum"))
    (dn, attrs), = rows
    assert dn.startswith("uid=") and f",ou=contact,{BASE}" in dn
    assert attrs["telephonenumber"][0] in {"+961 3 111111", "+9613111111"}
    assert attrs["telephonenumber"][1:] == ("+9613222222",)


def photo_link(pid):
    return f"http://192.0.2.10:8123/api/voip_stack/contact_photo/token/{pid}.jpg"


LDAP_FIELDS = ("cn", "uid", "telephoneNumber", "labeledURI", "ou", "businessCategory")


async def test_ldap_publishes_photo_link_after_the_sip_uri(make_server):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    mum = manual_contact("mum", "Mum", "+9613111111", photo=PHOTO, sip_uris=(f"sip:mum@{HOST}",))
    dad = contact("src", "dad", "Dad", DAD, photo="b" * 40)
    door = contact("src", "door", "Door", sip_uris=("sip:front@door.example",), photo="c" * 40)
    directory = make_directory(1, book_of([mum, dad, door], **{MANUAL_SOURCE: "all", "src": "all"}), [manual_row(mum)])
    rows = await query(await make_server(directory, photo_uri=photo_link), "kitchen", attributes=LDAP_FIELDS)
    links = {attrs["cn"][0]: attrs["labeleduri"] for _, attrs in contacts_only(rows)}
    assert links["Mum"] == (f"sip:mum@{HOST}", f"{photo_link(PHOTO)} photo")
    assert links["Dad"] == (f"sip:{DAD}@{HOST}:{PORT}", f"{photo_link('b' * 40)} photo")
    assert links["Door"] == ("sip:front@door.example", f"{photo_link('c' * 40)} photo")


async def test_ldap_skips_a_photo_link_it_cannot_build(make_server):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    mum = manual_contact("mum", "Mum", "+9613111111", photo=PHOTO)
    dad = contact("src", "dad", "Dad", DAD, photo="b" * 40)
    directory = make_directory(1, book_of([mum, dad], **{MANUAL_SOURCE: "all", "src": "all"}), [manual_row(mum)])
    for hook in (None, lambda pid: ""):
        rows = await query(await make_server(directory, photo_uri=hook), "desk", attributes=LDAP_FIELDS)
        values = [value for _, attrs in contacts_only(rows) for value in attrs.get("labeleduri", ())]
        assert values and not any(value.endswith(" photo") for value in values)


async def test_ldap_publishes_categories(make_server):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    mum = manual_contact("mum", "Mum", "+9613111111", categories=frozenset({"family", "close"}))
    dad = contact("src", "dad", "Dad", DAD, categories=frozenset({"work", "family"}))
    pal = contact("src", "pal", "Pal", "+9613000002")
    directory = make_directory(1, book_of([mum, dad, pal], **{MANUAL_SOURCE: "all", "src": "all"}), [manual_row(mum)])
    server = await make_server(directory)
    rows = await query(server, "desk", attributes=LDAP_FIELDS)
    categories = {attrs["cn"][0]: attrs.get("businesscategory") for _, attrs in contacts_only(rows)}
    assert categories == {"Mum": ("close", "family"), "Dad": ("family", "work"), "Pal": None}
    rows = await query(server, "desk", filter=equality("businessCategory", b"Family"), attributes=LDAP_FIELDS)
    assert {attrs["cn"][0] for _, attrs in rows} == {"Mum", "Dad"}


async def test_ldap_without_photo_is_unchanged(make_server):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    mum = manual_contact("mum", "Mum", "+9613111111", "+9613222222")
    dad = contact("src", "dad", "Dad", DAD)
    directory = make_directory(2, book_of([mum, dad], **{MANUAL_SOURCE: "all", "src": "all"}), [manual_row(mum)])
    plain = await make_server(directory)
    hooked = await make_server(directory, photo_uri=photo_link)
    assert await query(hooked, "desk", attributes=("*",)) == await query(plain, "desk", attributes=("*",))
    assert plain._directory_records == hooked._directory_records
    record = {attrs["cn"][0]: attrs for _, attrs in contacts_only(await query(plain, "desk", attributes=("*",)))}
    assert set(record["Dad"]) == {"objectclass", "uid", "cn", "displayname", "ou", "givenname", "sn",
                                  "telephonenumber", "labeleduri"}


def test_signature_changes_with_photo_and_categories():
    from custom_components.voip_stack.ha.contacts.projection import shared_set_signature

    def signature(**fields):
        return shared_set_signature(book_of([contact("src", "dad", "Dad", DAD, **fields)], src="all"), 8)

    base = signature()
    assert signature(photo=PHOTO) != base
    assert signature(photo="b" * 40) not in (base, signature(photo=PHOTO))
    assert signature(categories=frozenset({"family"})) != base
    assert signature(categories=frozenset({"a", "b"})) == signature(categories=frozenset({"b", "a"}))
    assert signature(remote_etag="changed") == base  # only what a phone sees counts


async def test_ldap_hides_caller_id_only_and_hidden(make_server):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    secret = manual_contact("secret", "Secret", "+9613000001", share_override="hide")
    pal = manual_contact("pal", "Pal", "+9613000002")
    items = [contact("src", "dad", "Dad", DAD), contact("quiet", "mom", "Mom", "+9613123456"), secret, pal]
    directory = make_directory(2, book_of(items, **{MANUAL_SOURCE: "all", "src": "all", "quiet": "caller_id_only"}),
                               [manual_row(secret), manual_row(pal)])
    server = await make_server(directory)
    for username in ("desk", "kitchen"):
        names = {attrs["cn"][0] for _, attrs in await query(server, username) if "cn" in attrs}
        assert {"Dad", "Pal"} <= names and not names & {"Mom", "Secret"}


async def test_remote_contact_name_with_control_characters_is_skipped(make_server):
    items = [contact("src", "bad", "Bad\nName", "+9613000009"), contact("src", "tab", "Tab\tName", "+9613000008"),
             contact("src", "good", "Good Name", "+9613000007")]
    rows = await query(await make_server(make_directory(2, book_of(items, src="all"))), "desk")
    assert {attrs["cn"][0] for _, attrs in contacts_only(rows)} == {"Good Name"}


async def test_oversized_contact_record_skipped(make_server):
    huge = "م" * 2200  # 4400 bytes: over the per-value limit and far over the entry budget
    items = [contact("src", "big", huge, "+9613000009"), *many(3)]
    directory = make_directory(2, book_of(items, src="all"))
    rows = await query(await make_server(directory), "desk")
    names = {attrs["cn"][0] for dn, attrs in contacts_only(rows)}
    assert names == {"Ann 00", "Ann 01", "Ann 02"}
    assert {"Desk", "Kitchen"} <= {attrs["cn"][0] for _, attrs in rows if "cn" in attrs}


# --- ESP budget -----------------------------------------------------------------------------


async def test_esp_budget_keeps_internal_and_trims_contacts(make_server):
    directory = make_directory(21, book_of(many(50), src="all"))  # kitchen + desk + 19 users
    rows = await query(await make_server(directory), "kitchen")
    contacts = contacts_only(rows)
    internal = [attrs for dn, attrs in rows if attrs.get("ou") not in {None, ("contact",)}]
    # Own row not counted: 21 other internal rows + 8 reserve leaves 35 contacts, the lowest ranks.
    assert len(internal) == 22 and "Kitchen" in {attrs["cn"][0] for attrs in internal}
    assert {attrs["cn"][0] for _, attrs in contacts} == {f"Ann {index:02d}" for index in range(35)}


async def test_esp_own_row_is_excluded_for_a_sip_account_kind_esp(make_server):
    """A managed ESP is a sip_account in the directory: still not counted (64 - 21 - 8 = 35)."""
    directory = make_directory(21, book_of(many(50), src="all"))
    rows = await query(await make_server(directory), "kitchen")
    own = [attrs for _, attrs in rows if attrs.get("uid") == ("kitchen",)]
    assert own and own[0]["ou"] == ("sip_account",)
    assert len(contacts_only(rows)) == 64 - 21 - 8 == 35


async def test_esp_budget_ignores_container_rows(make_server):
    directory = make_directory(21, book_of(many(50), src="all"))
    rows = await query(await make_server(directory), "kitchen", filter=tlv(0x87, b"ou"))
    assert any(dn.startswith("ou=") for dn, _ in rows)  # the containers match this filter
    assert len([1 for _, attrs in contacts_only(rows) if "uid" in attrs]) == 35


async def test_esp_budget_zero_when_internal_fills(make_server):
    directory = make_directory(61, book_of(many(10), src="all"))  # own row not counted: 61 others
    rows = await query(await make_server(directory), "kitchen")
    assert contacts_only(rows) == []
    assert len(rows) == 62 and "kitchen" in {attrs["uid"][0] for _, attrs in rows}


async def test_desk_phone_gets_full_shared_set(make_server):
    directory = make_directory(21, book_of(many(50), src="all"))
    rows = await query(await make_server(directory), "desk")
    assert len(contacts_only(rows)) == 50


@pytest.mark.parametrize(("view", "page_size", "size_limit", "pages", "final_code"), [
    ("desk", 100, 0, [100] * 9, 0),
    ("desk", 100, 900, [100] * 9, 0),
    ("desk", 512, 0, [256, 256, 256, 132], 0),
    ("desk", 100, 350, [100, 100, 100, 50], 4),
    ("desk", 100, 200, [100, 100], 4),
    ("desk", None, 0, [256], 4),
    ("esp", 20, 0, [20, 20, 16], 0),
])
async def test_large_ldap_directory_paging_respects_each_limit(
    make_server, view, page_size, size_limit, pages, final_code,
):
    """Walk one immutable shared set using an independent phone client."""
    import ldap3

    contacts = many(900)
    server = await make_server(make_directory(1, book_of(contacts, src="all")))
    principal = "uid=kitchen,ou=espbooks," if view == "esp" else "uid=desk,ou=accounts,"

    def read_pages():
        connection = ldap3.Connection(ldap3.Server("127.0.0.1", port=server.port, get_info=ldap3.NONE),
            user=principal + BASE, password=BIND_PASSWORD.decode(), receive_timeout=5)
        names = []
        cookie = None
        try:
            assert connection.bind()
            for index, count in enumerate(pages):
                connection.search(BASE, "(&(ou=contact)(uid=*))", ldap3.SUBTREE, attributes=["cn"],
                    size_limit=size_limit, paged_size=page_size, paged_cookie=cookie)
                last = index == len(pages) - 1
                assert len(connection.entries) == count
                assert connection.result["result"] == (final_code if last else 0)
                names.extend(entry.cn.value for entry in connection.entries)
                if page_size is not None:
                    cookie = connection.result["controls"]["1.2.840.113556.1.4.319"]["value"]["cookie"]
                    assert bool(cookie) == (not last)
            return names
        finally:
            connection.unbind()

    received = await asyncio.to_thread(read_pages)
    expected = {item.name for item in contacts}
    assert len(set(received)) == len(received)
    assert set(received) <= expected
    if view == "desk" and not final_code:
        assert set(received) == expected
    if view == "esp":
        # A filter matching only shared contacts leaves 64 slots less eight reserved.
        assert set(received) == set(sorted(expected)[:56])


async def test_esp_budget_order_is_stable(make_server):
    directory = make_directory(10, book_of(many(80), src="all"))
    server = await make_server(directory)
    first = [dn for dn, _ in await query(server, "kitchen")]
    second = [dn for dn, _ in await query(server, "kitchen")]
    assert first == second and len(contacts_only(await query(server, "kitchen"))) == 64 - 10 - 8


async def test_esp_budget_admits_manual_contacts_before_remote(make_server):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    mine = manual_contact("zed", "Zed", "+9613000003")
    items = [*many(80), mine]
    directory = make_directory(50, book_of(items, **{MANUAL_SOURCE: "all", "src": "all"}), [manual_row(mine)])
    rows = await query(await make_server(directory), "kitchen")
    names = [attrs["cn"][0] for _, attrs in contacts_only(rows)]
    assert len(names) == 64 - 50 - 8 and "Zed" in names  # manual outranks "Ann xx"


async def test_filters_apply_before_budget(make_server):
    items = [*many(50), contact("src", "dad", "Dad", DAD)]
    directory = make_directory(21, book_of(items, src="all"))
    server = await make_server(directory)
    unfiltered = {attrs["cn"][0] for _, attrs in contacts_only(await query(server, "kitchen"))}
    assert "Dad" not in unfiltered  # rank 50 is beyond the 35-entry budget
    prefix = tlv(0xA4, tlv(4, b"cn") + tlv(0x30, tlv(0x80, b"da")))
    rows = await query(server, "kitchen", filter=prefix)
    assert [attrs["cn"][0] for _, attrs in rows] == ["Dad"]


async def test_record_cache_follows_the_contact_generation(make_server):
    directory = make_directory(2, book_of([contact("src", "a", "Ann", DAD)], src="all"))
    server = await make_server(directory)
    assert {attrs["cn"][0] for _, attrs in contacts_only(await query(server, "desk"))} == {"Ann"}
    generation = directory.generation
    directory.set_contact_book(book_of([contact("src", "b", "Bob", DAD)], src="all"))
    assert directory.generation == generation
    assert {attrs["cn"][0] for _, attrs in contacts_only(await query(server, "desk"))} == {"Bob"}


# --- wiring ---------------------------------------------------------------------------------


async def test_phone_services_publishes_photo_links_at_the_advertised_host(managed, tmp_path):
    from homeassistant.components.http import ApiConfig

    from custom_components.voip_stack.ha.contacts.photos import PhotoStore
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    lab = managed
    lab.hass.config.config_dir = str(tmp_path)
    store = ContactStore(lab.hass, lab.entry.entry_id)
    await store.async_load()
    lab.runtime.contacts = store
    lab.runtime.contact_photos = PhotoStore(lab.hass, lab.entry.entry_id)
    lab.runtime.transport_config["advertise_host"] = "192.0.2.10"
    lab.hass.config.api = ApiConfig("192.0.2.10", "0.0.0.0", 8123, False)
    owner = await start(lab)
    try:
        assert lab.runtime.ldap_server.photo_uri(PHOTO) == (
            f"http://192.0.2.10:8123/api/voip_stack/contact_photo/{store.photo_token(PHOTO)}/{PHOTO}.jpg")
    finally:
        await owner.async_close()


async def test_phone_services_budget_only_managed_esp_accounts(managed):
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.ha.device.phone_auth import PhonePrincipal
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind

    lab = managed
    store = ContactStore(lab.hass, lab.entry.entry_id)
    await store.async_load()
    store.update_settings(esp_reserve=12)
    lab.runtime.contacts = store
    owner = await start(lab)
    try:
        phone = phone_record(lab)  # a managed ESP account: its registry kind stays sip_account
        endpoint = lab.runtime.endpoints.get(phone.endpoint_id)
        assert endpoint.kind is EndpointKind.SIP_ACCOUNT

        def principal(name):
            return PhonePrincipal(name, name, "generation")

        assert owner._esp_reserve_for(principal(phone.endpoint_id)) == 12
        assert owner._esp_reserve_for(None) is None
        assert owner._esp_reserve_for(principal("ghost")) is None
        for name, kind, expected in (("plain", EndpointKind.SIP_ACCOUNT, None), ("legacy", EndpointKind.ESPHOME, 12)):
            lab.runtime.endpoints.register(replace(endpoint, endpoint_id=name, username=name, name=name,
                                                    kind=kind, device_id=f"device-{name}",
                                                    account_device_id=f"account-{name}", entity_ids=frozenset()))
            assert owner._esp_reserve_for(principal(name)) == expected
        store.update_settings(esp_reserve=0)
        assert owner._esp_reserve_for(principal(phone.endpoint_id)) == 0
    finally:
        await owner.async_close()

async def test_same_account_desk_and_esp_have_distinct_ldap_views(make_server):
    directory = make_directory(1, book_of(many(80), src="all"))
    server = await make_server(directory)
    assert len(contacts_only(await query(server, "kitchen", managed=False))) == 80
    assert len(contacts_only(await query(server, "kitchen"))) == 55


async def test_long_optional_categories_do_not_drop_a_dialable_contact(make_server):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    mum = manual_contact("mum", "Mum", "+9613111111",
                         categories=frozenset(f"{i:02d}" + "ä" * 170 for i in range(64)))
    directory = make_directory(2, book_of([mum], **{MANUAL_SOURCE: "all"}), [manual_row(mum)])
    server = await make_server(directory)
    rows = contacts_only(await query(server, "desk", attributes=("*",)))
    assert [attrs["cn"][0] for _, attrs in rows] == ["Mum"]


@pytest.mark.parametrize("preferred", ["visible", "private", "missing", "ambiguous"])
async def test_esp_preferred_number_is_explicit_public_and_unique(make_server, preferred):
    from dataclasses import replace
    from custom_components.voip_stack.pbx.contacts.model import ContactNumber

    record = replace(contact("src", "test", "Desk Contact"), numbers=(
        ContactNumber("03111111", label="work", preferred=preferred == "ambiguous"),
        ContactNumber("03222222", label="cell", preferred=preferred in {"visible", "ambiguous"}),
        ContactNumber("03333333", label="home", preferred=preferred == "private", private=True)))
    server = await make_server(make_directory(0, book_of([record], src="all")))
    attrs = ("cn", "telephoneNumber", "voipSipAccount", "voipNumberLabel", "voipPreferredNumber")
    rows = await query(server, "desk", attributes=attrs)
    entry, = [v for _, v in rows if v.get("cn") == ("Desk Contact",)]
    assert "03333333" not in repr(rows)
    assert set(entry["voipnumberlabel"]) == {"work 03111111", "cell 03222222"}
    if preferred == "visible":
        assert entry["voippreferrednumber"] == ("03222222",)
    else:
        assert "voippreferrednumber" not in entry
    assert "voippreferrednumber" not in repr(await query(server, "desk"))
