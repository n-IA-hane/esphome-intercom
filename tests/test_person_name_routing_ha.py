"""A person's name calls their SIP account, their chosen number or nothing, but never a guess."""

from dataclasses import replace

import pytest

from .test_contacts_websocket_ha import book_lab as book_lab, lab as lab, manual, ok, ws as ws
from .test_linked_contacts_ha import account
from .test_trunk_access_ha import _custom_integrations as _custom_integrations

pytestmark = pytest.mark.ha
MOBILE, HOME, OFFICE = "+9613222222", "+9611555501", "+9611555502"


def number(raw, label, **options):
    from custom_components.voip_stack.pbx.contacts.model import ContactNumber

    return ContactNumber(raw, label=label, **options)


def person(identity, name, *numbers, links=(), **options):
    from custom_components.voip_stack.pbx.contacts.model import AccountLink

    return replace(manual(identity, name), numbers=numbers,
                   account_links=tuple(AccountLink(**link) for link in links), **options)


@pytest.fixture
async def calls(ws):
    """Publish contacts and accounts, then resolve a dialed target without placing a call."""
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.configuration.destination_visibility import contact_lookup
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.plan.router import explicit_trunk_route, resolve_ha_router

    async def publish(*contacts):
        if contacts:
            ws.store.upsert_manual(list(contacts))
        sync_registry_from_entry(ws.hass, ws.entry)
        await async_refresh_directory(ws.hass, peers=[])

    def route(target, source="", line=""):
        rows = list(ws.runtime.directory.snapshot())
        contacts = contact_lookup(ws.hass, source)
        if line:
            return explicit_trunk_route(target, rows, line, trunk_ready=True, contacts=contacts)
        return resolve_ha_router(target, rows, trunk_ready=True, contacts=contacts)

    ws.publish, ws.route = publish, route
    return ws


def called(route):
    """The account login or the outside number that would ring."""
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteReason

    if route.action is RouteAction.TRUNK:
        return route.target
    if route.action is RouteAction.REJECT and route.reason is not RouteReason.TARGET_UNREACHABLE:
        return route.reason.value
    return route.entry.account_username  # No phone is registered here. The selected account is what counts.


BOTH = (number(MOBILE, "cell"), number(HOME, "home"))


@pytest.mark.parametrize("imported", [False, True])
@pytest.mark.parametrize("label", ["Dan Example", "Office desk"])
async def test_a_linked_person_answers_on_the_account(calls, imported, label):
    desk = account(calls, "dan", "418", label)
    await calls.publish(person("dan-example", "Dan Example", *BOTH, links=[desk], directory_only=imported))
    for target in ("Dan Example", "dan example", "Dan-Example", "dan", "418", "extension+Dan Example"):
        assert called(calls.route(target)) == "dan", target
    assert called(calls.route("mobile+Dan Example")) == MOBILE
    assert called(calls.route("home+dan example")) == HOME
    assert called(calls.route("work+Dan Example")) == "route_not_found"
    assert calls.runtime.directory.resolve("Dan Example").account_username == "dan"


@pytest.mark.parametrize("imported", [False, True])
async def test_a_chosen_outside_number_wins_and_the_extension_stays_reachable(calls, imported):
    desk = account(calls, "dan", "418", "Dan Example")
    await calls.publish(person("dan-example", "Dan Example", number(HOME, "home"),
                               number(MOBILE, "cell", preferred=True), links=[desk], directory_only=imported))
    assert called(calls.route("Dan Example")) == MOBILE
    for target in ("extension+Dan Example", "418", "dan"):
        assert called(calls.route(target)) == "dan", target


async def test_choosing_the_linked_extension_as_a_number_still_means_the_account(calls):
    first, second = account(calls, "dan", "418", "Desk"), account(calls, "dan-app", "419", "App")
    await calls.publish(person("d", "Dan Example", number("419", "work", preferred=True), number(MOBILE, "cell"),
                               links=[first, second]))
    assert called(calls.route("Dan Example")) == "dan-app"
    assert called(calls.route("mobile+Dan Example")) == MOBILE
    assert called(calls.route("work+Dan Example")) == "route_not_found"


async def test_the_first_enabled_account_is_the_main_one(calls):
    first, second = account(calls, "dan", "405", "Dan Example"), account(calls, "dan-app", "401", "Dan Example")
    await calls.publish(person("d", "Dan Example", *BOTH, links=[first, second]))
    for target in ("Dan Example", "Dan-Example", "extension+Dan Example"):
        assert called(calls.route(target)) == "dan", target
    assert called(calls.route("401")) == "dan-app"
    row = calls.entry.subentries[first["subentry_id"]]
    calls.hass.config_entries.async_update_subentry(calls.entry, row, data={**row.data, "enabled": False})
    await calls.publish()
    assert called(calls.route("Dan Example")) == "dan-app"


@pytest.mark.parametrize("imported", [False, True])
async def test_an_outside_contact_uses_its_only_number_or_the_chosen_one(calls, imported):
    options = {"directory_only": imported}
    await calls.publish(
        person("a", "Only Office", number(OFFICE, "work"), **options),
        person("b", "Many Numbers", *BOTH, **options),
        person("c", "Chosen Home", number(MOBILE, "cell"), number(HOME, "home", preferred=True), **options),
        person("d", "Two Mobiles", number(MOBILE, "cell"), number("+9613222223", "cell"), **options),
        person("e", "Custom", number(HOME, "Boat"), number(OFFICE, "fax"), **options))
    assert called(calls.route("Only Office")) == OFFICE
    assert called(calls.route("Chosen Home")) == HOME
    assert called(calls.route("Many Numbers")) == "ambiguous_destination"
    assert called(calls.route("home+Many Numbers")) == HOME
    assert called(calls.route("mobile+Two Mobiles")) == "ambiguous_destination"
    assert called(calls.route("extension+Only Office")) == "route_not_found"
    assert (called(calls.route("other+Custom")), called(calls.route("fax+Custom"))) == (HOME, OFFICE)
    assert called(calls.route(MOBILE)) == MOBILE


async def test_two_people_with_one_name_are_never_guessed(calls):
    desk, other = account(calls, "dan", "418", "Desk"), account(calls, "alex-500", "500", "Alex")
    await calls.publish(person("d", "Alex", number(MOBILE, "cell"), links=[desk]))
    assert called(calls.route("Alex")) == "dan"  # Another account only carries the same label.
    assert called(calls.route("500")) == "alex-500"
    await calls.publish(person("x", "Alex", number(HOME, "home")))
    assert {called(calls.route(t)) for t in ("Alex", "mobile+Alex", "home+Alex")} == {"ambiguous_destination"}
    calls.store.remove_manual(["x"])
    await calls.publish(person("d", "Alex", number(MOBILE, "cell"), links=[desk]),
                        person("y", "Alex", number(HOME, "home"), links=[other]))
    assert called(calls.route("Alex")) == "ambiguous_destination"
    assert called(calls.route("418")) == "dan"


async def test_a_type_before_the_name_means_the_person_the_name_calls(calls):
    """``mobile+Alex`` never falls back to another Alex who happens to have a mobile."""
    desk = account(calls, "dan", "418", "Desk")
    alex = lambda identity, *numbers, **options: person(identity, "Alex", *numbers, **options)  # noqa: E731
    home, mobile = number(HOME, "home"), number(MOBILE, "cell")

    await calls.publish(alex("linked", home, links=[desk]), alex("listed", mobile, directory_only=True))
    assert [called(calls.route(t)) for t in ("Alex", "home+Alex", "mobile+Alex")] == ["dan", HOME, "route_not_found"]

    calls.store.remove_manual(["linked", "listed"])
    await calls.publish(alex("saved", home), alex("listed", mobile, directory_only=True))
    assert [called(calls.route(t)) for t in ("Alex", "home+Alex", "mobile+Alex")] == [HOME, HOME, "route_not_found"]

    calls.store.remove_manual(["saved", "listed"])
    await calls.publish(alex("one", home, directory_only=True), alex("two", mobile, directory_only=True))
    assert {called(calls.route(t)) for t in ("Alex", "home+Alex", "mobile+Alex")} == {"ambiguous_destination"}

    # The same person saved twice with one number is still a single destination.
    calls.store.remove_manual(["one", "two"])
    await calls.publish(alex("one", mobile, directory_only=True), alex("two", mobile, directory_only=True))
    assert {called(calls.route(t)) for t in ("Alex", "mobile+Alex")} == {MOBILE}


async def test_an_extension_on_a_contact_does_not_choose_between_its_numbers(calls):
    await calls.publish(person("e", "Extra", number(OFFICE, "work"), number(MOBILE, "cell"), extension="733"))
    assert called(calls.route("Extra")) == "ambiguous_destination"
    assert called(calls.route("mobile+Extra")) == MOBILE


async def test_a_login_keeps_its_own_meaning_when_a_person_has_that_name(calls):
    desk = account(calls, "dan", "418", "Desk")
    account(calls, "alex", "500", "Reception")
    await calls.publish(person("d", "Alex", *BOTH, links=[desk]))
    assert called(calls.route("alex")) == "alex"
    assert called(calls.route("extension+Alex")) == "dan"


async def test_an_outside_line_only_calls_a_number(calls):
    desk = account(calls, "dan", "418", "Dan Example")
    await calls.publish(person("d", "Dan Example", *BOTH, links=[desk]),
                        person("s", "Solo", number(OFFICE, "work"), links=[account(calls, "solo", "419", "Solo")]),
                        person("n", "No Numbers", links=[account(calls, "none", "420", "Desk 3")]))
    assert called(calls.route("Solo", line="line")) == OFFICE
    assert called(calls.route("mobile+Dan Example", line="line")) == MOBILE
    assert called(calls.route("Dan Example", line="line")) == "ambiguous_destination"
    assert called(calls.route("work+Dan Example", line="line")) == "route_not_found"
    assert called(calls.route("extension+Dan Example", line="line")) == "route_not_found"
    assert called(calls.route("0123", line="line")) == "0123"


async def test_private_and_restricted_numbers_are_not_dialable_by_name(calls):
    desk = account(calls, "dan", "418", "Desk")
    friend, stranger = (account(calls, login, extension)["subentry_id"]
                        for login, extension in (("friend", "501"), ("stranger", "502")))
    await calls.publish(
        person("d", "Dan Example", number(MOBILE, "cell", private=True), links=[desk]),
        person("r", "Restricted", number(HOME, "home"), directory_only=True, share_override="share",
               visible_to=(friend,)),
        person("h", "Hidden", number(OFFICE, "work"), directory_only=True, share_override="hide"))
    endpoints = {login: calls.runtime.directory.resolve(login).reference.endpoint_id
                 for login in ("friend", "stranger")}
    assert called(calls.route("Dan Example")) == "dan"
    assert called(calls.route("mobile+Dan Example")) == "route_not_found"
    for target in ("Restricted", "home+Restricted"):
        assert called(calls.route(target, endpoints["friend"])) == HOME
        for source in (endpoints["stranger"], ""):
            assert called(calls.route(target, source)) == "route_not_found"
    assert called(calls.route("Hidden", endpoints["friend"])) == "route_not_found"
    assert stranger and friend


async def test_a_group_named_like_a_number_type_or_a_person_keeps_its_name(calls):
    from custom_components.voip_stack.pbx.plan.directory import GroupDestination, GroupKind
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router

    desk = account(calls, "dan", "418", "Desk")
    await calls.publish(person("d", "Home", *BOTH, links=[desk]))
    group = RosterEntry(id="g1", name="Home", group=GroupDestination(GroupKind.RING, ("dan",), ("dan",)),
                        metadata={"endpoint_kind": "group", "endpoint_id": "group:home"})
    rows = [*calls.runtime.directory.snapshot(), group]
    assert resolve_ha_router("Home", rows, trunk_ready=True).entry.id == "g1"


@pytest.mark.parametrize("linked", [False, True])
async def test_saving_never_invents_a_default(calls, linked):
    links = [account(calls, "dan", "418", "Desk")] if linked else []
    saved = ok(await calls.call("save", contact={"name": "Dan Example", "account_links": links, "numbers": [
        {"raw": MOBILE, "label": "cell", "private": False}, {"raw": HOME, "label": "home", "preferred": False}]}))["contact"]
    assert not any(item["preferred"] for item in saved["numbers"])
    await calls.publish()
    assert called(calls.route("Dan Example")) == ("dan" if linked else "ambiguous_destination")


async def test_adding_an_unrelated_contact_keeps_every_choice(calls):
    """The service rewrites the whole manual phonebook. It must not choose for other people."""
    from custom_components.voip_stack.ha.configuration.store import manual_roster_entries, store_manual_roster_entries
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    await calls.publish(person("m", "Many Numbers", *BOTH),
                        person("c", "Chosen Home", number(MOBILE, "cell"), number(HOME, "home", preferred=True)))
    store_manual_roster_entries(calls.hass, [*manual_roster_entries(calls.hass),
                                             RosterEntry(id="new", name="New", number=OFFICE)])
    await calls.publish()
    assert called(calls.route("Many Numbers")) == "ambiguous_destination"
    assert called(calls.route("Chosen Home")) == HOME
    assert called(calls.route("New")) == OFFICE
    assert {n.label for n in calls.store.manual_contact("m").numbers} == {"cell", "home"}


async def test_a_number_shared_by_two_people_is_one_destination(calls):
    await calls.publish(person("a", "Alex", number(HOME, "home")), person("b", "Dan", number(HOME, "home")))
    assert called(calls.route(HOME)) == HOME
    assert (called(calls.route("Alex")), called(calls.route("Dan"))) == (HOME, HOME)
