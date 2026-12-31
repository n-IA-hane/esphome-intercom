"""Find and change contacts through Home Assistant actions, with the checks of the Contacts panel."""

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized

from .test_contacts_websocket_ha import book_lab as book_lab, lab as lab, remote, ws as ws
from .test_linked_contacts_ha import account
from .test_person_name_routing_ha import HOME, MOBILE, OFFICE, called, calls as calls, number, person
from .test_trunk_access_ha import _custom_integrations as _custom_integrations

pytestmark = pytest.mark.ha
SECRET = "+9613999999"


@pytest.fixture
async def actions(calls):
    """Register the real schemas, permissions and handlers of the two actions."""
    from custom_components.voip_stack.ha.configuration.const import DOMAIN
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.ha.services.contact_services import build_contact_service_handlers
    from custom_components.voip_stack.ha.services.service_dispatch import bind_service_handlers
    from custom_components.voip_stack.ha.services.services import _register_contact_services

    async def refresh(hass):
        await async_refresh_directory(hass, peers=[])

    handlers = build_contact_service_handlers(refresh)
    _register_contact_services(calls.hass, bind_service_handlers(calls.hass, handlers))

    async def find(query, **options):
        return await calls.hass.services.async_call(
            DOMAIN, "find_contacts", {"query": query}, blocking=True, return_response=True, **options)

    async def update(contact, context=None, **changes):
        await calls.hass.services.async_call(
            DOMAIN, "update_contact", {"contact": contact, **changes}, blocking=True, context=context)

    calls.find, calls.update = find, update
    return calls


async def names(actions, query):
    return [row["name"] for row in (await actions.find(query))["contacts"]]


async def test_a_linked_person_is_one_result_with_every_visible_number(actions):
    desk = account(actions, "dan", "418", "Dan desk")
    await actions.publish(person("d", "Dan Example", number(MOBILE, "cell"), number(OFFICE, "work"),
                                 number(SECRET, "home", private=True), links=[desk], email="dan@example.com",
                                 organization="Example Ltd"))
    expected = {"name": "Dan Example", "default": "extension", "default_number": "418", "organization": "Example Ltd",
                "email": "dan@example.com",
                "numbers": [{"type": "extension", "number": "418"}, {"type": "mobile", "number": MOBILE},
                            {"type": "work", "number": OFFICE}]}
    for query in ("dan", "Example Dan", "418", "Dan desk", MOBILE[4:9], "example ltd"):
        found = await actions.find(query)
        assert found == {"contacts": [expected], "total": 1}, query
    assert (await actions.find(SECRET))["total"] == 0


async def test_the_default_follows_the_name_rule(actions):
    desk, plain = account(actions, "dan", "418", "Dan desk"), account(actions, "kitchen", "", "Kitchen")
    await actions.publish(
        person("d", "Dan Example", number(HOME, "home"), number(MOBILE, "cell", preferred=True), links=[desk]),
        person("one", "One Number", number("+9611555510", "work")),
        person("two", "Two Numbers", number("+9611555511", "work"), number("+9611555512", "work")),
        person("odd", "Odd Label", number("+9611555513", "pager")))
    assert plain
    found = {row["name"]: row for row in (await actions.find(""))["contacts"]}
    assert {name: found[name]["default"] for name in ("Dan Example", "One Number", "Two Numbers", "Odd Label", "Kitchen")} == {
        "Dan Example": "mobile", "One Number": "work", "Two Numbers": "", "Odd Label": "other", "Kitchen": "extension"}
    # An account without an extension is called by its login.
    assert found["Kitchen"]["numbers"] == [{"type": "extension", "number": "kitchen"}]
    assert [row["type"] for row in found["Two Numbers"]["numbers"]] == ["work", "work"]


async def test_restricted_and_hidden_people_are_never_found(actions):
    desk = account(actions, "dan", "418", "Dan desk")
    await actions.publish(
        person("r", "Restricted Person", number(MOBILE, "cell"), share_override="share", visible_to=(desk["subentry_id"],)),
        person("h", "Hidden Person", number(HOME, "home"), share_override="hide"))
    assert await names(actions, "person") == []


async def test_a_digit_in_a_name_does_not_match_unrelated_numbers(actions):
    await actions.publish(person("s", "Studio 2", number("+9611555510", "work")), person("d", "Dan", number(MOBILE, "cell")))
    assert await names(actions, "studio 2") == ["Studio 2"]


async def test_changing_one_type_keeps_everything_else(actions):
    desk = account(actions, "dan", "418", "Dan desk")
    await actions.publish(person("d", "Dan Example", number(MOBILE, "cell"), number(SECRET, "home", private=True),
                                 links=[desk], email="dan@example.com"))
    before = actions.store.manual_contact("d")
    await actions.update("dan example", mobile="+9613111111", work=OFFICE, organization="Example Ltd")
    after = actions.store.manual_contact("d")
    mobile, private, work = after.numbers
    assert (mobile.raw, mobile.number_id) == ("+9613111111", before.numbers[0].number_id)
    assert (private.raw, private.private, private.number_id) == (SECRET, True, before.numbers[1].number_id)
    assert (work.raw, work.label, work.private, bool(work.number_id)) == (OFFICE, "work", False, True)
    assert (after.email, after.organization, after.account_links) == ("dan@example.com", "Example Ltd", before.account_links)
    assert called(actions.route("mobile+Dan Example")) == "+9613111111"
    await actions.update("Dan Example", mobile="", email="")
    assert [n.label for n in actions.store.manual_contact("d").numbers] == ["home", "work"]
    assert actions.store.manual_contact("d").email == ""


async def test_choosing_the_default_changes_what_the_name_calls(actions):
    desk = account(actions, "dan", "418", "Dan desk")
    await actions.publish(person("d", "Dan Example", number(MOBILE, "cell"), number(OFFICE, "work"),
                                 number(HOME, "work"), links=[desk]))
    for wanted, reached in (("mobile", MOBILE), (HOME, HOME), ("extension", "dan")):
        await actions.update("Dan Example", default_number=wanted)
        assert called(actions.route("Dan Example")) == reached, wanted


@pytest.mark.parametrize("changes,code", [
    ({"work": "+9611000000"}, "contact_number_ambiguous"),
    ({"default_number": "work"}, "contact_number_ambiguous"),
    ({"default_number": "fax"}, "contact_number_missing"),
    ({"default_number": "home"}, "contact_number_missing"),  # The home number is private.
    ({"default_number": "extension"}, "contact_number_missing"),
    ({"email": "not an address"}, None),
    ({"mobile": "no digits"}, None),
    ({"home": SECRET}, None),  # It must not publish a private number.
])
async def test_an_impossible_change_is_refused_and_saves_nothing(actions, changes, code):
    await actions.publish(person("d", "Dan Example", number(OFFICE, "work"), number(HOME, "work"),
                                 number(SECRET, "home", private=True)))
    before = actions.store.manual_contact("d")
    with pytest.raises(ServiceValidationError) as error:
        await actions.update("Dan Example", organization="Changed", **changes)
    assert error.value.translation_key == code
    assert actions.store.manual_contact("d") is before


async def test_a_taken_name_a_synced_contact_and_an_unknown_one_are_refused(actions):
    await actions.publish(person("a", "Alex", number(MOBILE, "cell")), person("b", "Blair", number(HOME, "home")))
    actions.store.replace_partition("book", [remote("book", "1", "Casey", OFFICE)])
    for contact, changes, code in (("Alex", {"name": "Blair"}, "contact_route_conflict"),
                                   ("Casey", {"name": "Cass"}, "contact_read_only"),
                                   ("Nobody", {"name": "Somebody"}, "contact_not_found")):
        with pytest.raises(ServiceValidationError) as error:
            await actions.update(contact, **changes)
        assert error.value.translation_key == code, contact
    assert {c.name for c in actions.store.contacts()} == {"Alex", "Blair", "Casey"}


async def test_only_an_administrator_changes_a_contact(actions, hass_read_only_user):
    await actions.publish(person("a", "Alex", number(MOBILE, "cell")))
    with pytest.raises(Unauthorized):
        await actions.update("Alex", context=Context(user_id=hass_read_only_user.id), name="Changed")
    assert actions.store.manual_contact("a").name == "Alex"
