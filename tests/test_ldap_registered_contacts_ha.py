"""A desk phone can look up an account and its linked mobile throughout registration."""

from unittest.mock import AsyncMock, Mock

from homeassistant.config_entries import ConfigSubentry
import pytest

from custom_components.voip_stack.core.utilities.ldap_codec import decode_request
from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id
from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
from custom_components.voip_stack.ha.configuration.store import sip_accounts
from custom_components.voip_stack.ha.contacts.runtime import async_attach_contacts
from custom_components.voip_stack.ha.contacts.store import ContactStore
from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer, _Connection
from custom_components.voip_stack.ha.device.phone_auth import PhoneAccountAuthenticator
from custom_components.voip_stack.ha.directory.directory_runtime import (
    async_refresh_directory, directory_number_uri, directory_uri,
)
from custom_components.voip_stack.pbx.contacts.model import AccountLink, Contact, ContactNumber
from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
from custom_components.voip_stack.pbx.plan.routing import RouteAction

from .test_ldap_directory_ha import bind, equality, response, search, tlv
from .test_ldap_photos_ha import attributes
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab
from .test_sip_capabilities_ha import authorized_register

pytestmark = pytest.mark.ha
NUMBER = "3205550100"


async def desk(server, username, *, favorites=False):
    """Use the production BER and bind/search handlers over a memory transport."""
    frames = []
    connection = _Connection(server, None, Mock(write=frames.append, drain=AsyncMock()))
    packet = bind(username=username, password=b"fixture-only")
    if favorites:
        packet = packet.replace(b"ou=accounts,", b"ou=espbooks,")
    await connection._bind(decode_request(packet))
    assert response(frames.pop()) == (1, 0x61, 0)

    async def lookup(filter, *extra):
        frames.clear()
        request = search(filter=filter, attributes=("cn", "telephoneNumber", "mobile", "ou", *extra))
        await connection._search(decode_request(request), connection._generation)
        assert response(frames.pop()) == (2, 0x65, 0)
        return [attributes(frame) for frame in frames]

    return lookup


@pytest.mark.parametrize(("username", "name", "identity", "mode"), [
    ("418", "Avery Example", "avery-example", "inherit"),
    ("418", "Avery Example", "avery-example", "share"),
    ("418", "Avery Example", "avery-example", "private"),
    ("418", "Avery Example", "avery-example", "hide"),
    ("418", "Avery Example", "avery-example", "selected"),
    ("418", "Avery Example", "avery-example", "imported"),
    # A legacy contact id can also collide after the linked login has reserved the name.
    ("desk", "Desk", "desk", "inherit"),
])
async def test_public_mobile_survives_peer_refresh_without_changing_its_audience(phone_lab, username, name, identity, mode):
    hass, entry, runtime = phone_lab.hass, phone_lab.entry, phone_lab.runtime
    for login, title, extension in (("400", "Reception", "400"), (username, name, "418")):
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="phone", title=title, unique_id=f"phone:sip:{login}",
            data={"kind": "sip_account", "name": title, "username": login, "password": "fixture-only",
                  "extension": extension, "username_source": "user", "enabled": True}))
    sync_registry_from_entry(hass, entry)
    registrar = phone_lab.registrar
    registrar.enabled = True
    registrar.update_accounts(sip_accounts(hass))

    store = runtime.contacts = ContactStore(hass, entry.entry_id)
    await store.async_load()
    store.update_settings(home_region="IT")
    link = AccountLink(entry.entry_id, viewer_id(entry, f"sip:{username}"))
    card = Contact(identity, "manual", name, account_links=(link,),
        share_override={"private": "inherit", "selected": "share", "imported": "share"}.get(mode, mode),
        visible_to=(viewer_id(entry, "sip:400"),) if mode == "selected" else (),
        directory_only=mode == "imported",
        numbers=(ContactNumber(NUMBER, "+39" + NUMBER, "cell", number_id="cell-1", private=mode == "private"),))
    store.upsert_manual([card], person="person.avery")
    await store.async_flush()
    store = runtime.contacts = ContactStore(hass, entry.entry_id)
    await store.async_load()
    unsubscribe = async_attach_contacts(hass, entry, runtime)
    try:
        directory = runtime.directory
        auth = PhoneAccountAuthenticator(hass, entry)
        server = LdapDirectoryServer(directory, auth.authenticate, authorize_callback=auth.valid,
            contact_book=lambda: directory.contact_book, viewer_for=lambda endpoint_id: viewer_id(entry, endpoint_id),
            uri_for=lambda row: directory_uri(hass, row), number_uri=lambda num: directory_number_uri(hass, num))
        phones = {login: await desk(server, login) for login in (username, "400")}
        number_filter = tlv(0xa1, equality("telephonenumber", NUMBER.encode()) + equality("mobile", NUMBER.encode()))
        for count in (0, 1, 2, 0):
            if count:
                port = 41000 + count
                request = authorized_register(registrar, username=username, call_id=f"reg-{count}",
                    contact=f"sip:{username}@127.0.0.1:{port}")
                assert (await registrar.handle_register(request, ("127.0.0.1", port), "UDP")).status == 200
            else:
                registrar.remove_registration(username)
            assert len(registrar.registered_contacts(username)) == count
            await async_refresh_directory(hass)
            assert directory.resolve(username).reference.endpoint_id == f"sip:{username}"
            for login, lookup in phones.items():
                listed = mode not in {"hide", "private"} and (mode != "selected" or login == "400")
                mobile = await lookup(number_filter)
                assert [row["telephonenumber"] for row in mobile] == ([(NUMBER.encode(),)] if listed else [])
                for prefix in ("+39", "0039"):
                    international = (prefix + NUMBER).encode()
                    assert await lookup(tlv(0xa1, equality("telephonenumber", international)
                                            + equality("mobile", international))) == mobile
                assert await lookup(equality("telephonenumber", b"3205550101")) == []
                matches = await lookup(equality("cn", name.encode()))
                assert sorted(row["ou"] for row in matches) == ([(b"contact",), (b"sip_account",)]
                    if listed else [(b"sip_account",)])
                account, = [row for row in matches if row["ou"] == (b"sip_account",)]
                assert account["telephonenumber"] == (b"418",)
            if mode not in {"private", "imported"}:
                route = resolve_ha_router(NUMBER, list(directory.snapshot()), trunk_ready=True)
                assert route.action == RouteAction.TRUNK and route.entry.id == identity
        assert store.manual_contact(identity) == card
    finally:
        unsubscribe()


@pytest.mark.parametrize("mode", ["shared", "private_number", "hidden_line", "selected", "hidden_card"])
async def test_imported_contact_groups_only_the_viewers_visible_lines_and_numbers(phone_lab, mode):
    from custom_components.voip_stack.ha.configuration.quick_contacts import esp_quick_items

    hass, entry, runtime = phone_lab.hass, phone_lab.entry, phone_lab.runtime
    name = "Marco Fittizio"
    for login, title in (("400", "Reception"), ("205", name), ("206", "Portatile studio")):
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="phone", title=title, unique_id=f"phone:sip:{login}",
            data={"kind": "sip_account", "name": title, "username": login, "password": "fixture-only",
                  "extension": login, "username_source": "user", "enabled": True}))
    sync_registry_from_entry(hass, entry)
    phone_lab.registrar.enabled = True
    phone_lab.registrar.update_accounts(sip_accounts(hass))
    store = runtime.contacts = ContactStore(hass, entry.entry_id)
    await store.async_load()
    store.update_settings(home_region="IT")
    links = tuple(AccountLink(entry.entry_id, viewer_id(entry, f"sip:{login}")) for login in ("205", "206"))
    if mode == "hidden_line":
        store.set_destination_visibility(links[1].subentry_id, "hidden")
    store.upsert_manual([Contact("marco", "manual", name, directory_only=True,
        share_override="hide" if mode == "hidden_card" else "share", account_links=links,
        visible_to=(viewer_id(entry, "sip:400"),) if mode == "selected" else (),
        numbers=(ContactNumber(NUMBER, label="cell"), ContactNumber("0212345678", label="home",
            preferred=True, private=mode == "private_number")))])
    unsubscribe = async_attach_contacts(hass, entry, runtime)
    try:
        await async_refresh_directory(hass)
        directory = runtime.directory
        auth = PhoneAccountAuthenticator(hass, entry)
        server = LdapDirectoryServer(directory, auth.authenticate, authorize_callback=auth.valid,
            contact_book=lambda: directory.contact_book, viewer_for=lambda endpoint_id: viewer_id(entry, endpoint_id),
            number_uri=lambda num: directory_number_uri(hass, num), esp_reserve_for=lambda principal: 0,
            quick_for=lambda viewer: esp_quick_items(hass, viewer))
        by_name = equality("cn", name.encode())
        choices = ("voipSipAccount", "voipNumberLabel", "voipPreferredNumber")
        for login in ("400", "205"):
            lookup = await desk(server, login)
            listed = mode != "hidden_card" and (mode != "selected" or login == "400")
            # Standard LDAP preserves separate entries for a single-number phone.
            assert len(await lookup(by_name)) == (2 if listed else 1)
            grouped, = await lookup(by_name, *choices)
            quick = await desk(server, login, favorites=True)
            favorites = await quick(by_name, *choices, "voipQuickDialPosition")
            # The extension is a favorite of everybody else. The numbers of the person need their own star.
            assert [row["telephonenumber"] for row in favorites] == ([(b"205",)] if login == "400" else [])
            if not listed:
                assert grouped["telephonenumber"] == (b"205",)
                assert not await lookup(equality("telephonenumber", NUMBER.encode()), *choices)
                for row in (grouped, *favorites):
                    assert not {"voipsipaccount", "voipnumberlabel", "voippreferrednumber"} & row.keys()
                continue
            routes = {b"205 205", b"206 206"}
            if login == "205":
                routes.remove(b"205 205")
            if mode == "hidden_line":
                routes.remove(b"206 206")
            numbers = (NUMBER.encode(),) if mode == "private_number" else (b"0212345678", NUMBER.encode())
            assert grouped["telephonenumber"] == numbers
            assert await lookup(equality("telephonenumber", b"+39" + NUMBER.encode()), *choices) == [grouped]
            # Browsing the whole book must not return a second row for the portable line.
            assert not any(row["cn"] == (b"Portatile studio",) for row in await lookup(None, *choices))
            for row in (grouped, *favorites):
                assert set(row.get("voipsipaccount", ())) == routes
                labels = (b"cell " + NUMBER.encode(),)
                assert row["voipnumberlabel"] == (labels if mode == "private_number" else (b"home 0212345678", *labels))
                assert row.get("voippreferrednumber") == (None if mode == "private_number" else (b"0212345678",))
    finally:
        unsubscribe()
