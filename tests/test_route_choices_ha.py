"""One destination list feeds the card and the account page, with the same permissions as the saved rule."""

import pytest
from homeassistant.components import websocket_api
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.configuration.phone_config import persisted_phone_policy, update_phone_subentry
from custom_components.voip_stack.ha.configuration.route_choices import route_choices, route_rule
from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
from custom_components.voip_stack.pbx.account.phone_policy import PhoneDestination

from .test_contact_book_directory_ha import book_lab as book_lab
from .test_contacts_websocket_ha import failed, ok, ws as ws
from .test_group_configuration_native_ha import add_account
from .test_trunk_calls_ha import lab as lab, trunks as trunks

pytestmark = pytest.mark.ha

NUMBERS = [
    {"raw": "+39 333 555 0101", "label": "cell", "private": True},
    {"raw": "+39 055 555 0102", "label": "home"},
    {"raw": "+39 055 555 0103", "label": "work"},
    {"raw": "+39 055 555 0104", "label": "fax"},
    {"raw": "+39 055 555 0105", "label": "other"},
]


@pytest.fixture
async def office(ws):
    """Two accounts of one person, one of them hidden, and a colleague with voicemail."""
    from custom_components.voip_stack.ha.web.route_choices import websocket_route_choices

    websocket_api.async_register_command(ws.hass, websocket_route_choices)
    ws.accounts = {}
    for name, extension in (("desk", "101"), ("laptop", "102"), ("anna", "103")):
        row, _ = add_account(ws, name, extension=extension)
        ws.runtime.endpoints.update(name, entity_ids=(f"event.test_{name}",))
        ws.accounts[name] = {"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id}
    ws.contact = ok(await ws.call("save", contact={
        "name": "Sample", "account_links": [ws.accounts["desk"], ws.accounts["laptop"]], "numbers": NUMBERS}))["contact"]
    update_phone_subentry(ws.hass, ws.entry, "anna", {"voicemail": {"enabled": True}})
    await async_refresh_directory(ws.hass, peers=[])
    return ws


async def ask(client, device="desk"):
    await client.send_json_auto_id({"type": "voip_stack/phonebook/route_choices", "device_id": device})
    return await client.receive_json()


def pick(rows, section, **match):
    return [row for row in rows if row["section"] == section and all(row.get(k) == v for k, v in match.items())]


async def test_card_lists_every_extension_the_own_numbers_and_the_own_mailbox_first(office):
    client = office.client
    ok(await office.call("set_destination_visibility", subentry_id=office.accounts["anna"]["subentry_id"],
                         visibility="visible", previous="visible"))
    await async_refresh_directory(office.hass, peers=[])
    answer = ok(await ask(client))
    rows = answer["choices"]
    # Leaving the favorites does not remove an extension, and the phone itself is not offered.
    assert {row["endpoint_id"] for row in pick(rows, "accounts", kind="sip_account")} >= {"anna", "laptop"}
    assert not pick(rows, "accounts", endpoint_id="desk")
    assert [(row["kind"], row["detail"]) for row in pick(rows, "numbers")] == [
        ("mobile", "+39 333 555 0101"), ("home", "+39 055 555 0102"), ("work", "+39 055 555 0103"),
        ("fax", "+39 055 555 0104"), ("other", "+39 055 555 0105")]
    own, *others = pick(rows, "voicemail")
    assert own["own"] and own["disabled"] and own["target"] == ""
    assert [(row["name"], row["target"]) for row in others] == [("anna", "anna")]
    assert answer["rules"] == dict.fromkeys(("forward", "busy", "unavailable", "no_answer"))


async def test_a_hidden_account_is_offered_only_to_the_same_person_and_the_administrator(office):
    ok(await office.call("set_destination_visibility", subentry_id=office.accounts["laptop"]["subentry_id"],
                         visibility="hidden", previous="visible"))
    await async_refresh_directory(office.hass, peers=[])

    def names(account, **options):
        rows = route_choices(office.entry, office.accounts[account]["subentry_id"], **options)
        return {row.get("endpoint_id") for row in pick(rows, "accounts")}

    assert "laptop" in names("desk")
    assert "laptop" not in names("anna")
    assert "laptop" in names("anna", admin=True)


async def test_other_users_see_only_the_end_of_a_private_number(
        hass, office, hass_ws_client, hass_read_only_access_token):
    user = await hass.auth.async_create_user("Guest", group_ids=["system-users"])
    token = hass.auth.async_create_access_token(await hass.auth.async_create_refresh_token(user, "https://example.org"))
    guest = await hass_ws_client(hass, token)
    answer = ok(await ask(guest))
    numbers = pick(answer["choices"], "numbers")
    assert [row["detail"] for row in numbers][:2] == ["··· 101", "+39 055 555 0102"]
    assert "3335550101" not in str(answer).replace(" ", "")
    visitor = await hass_ws_client(hass, hass_read_only_access_token)
    failed(await ask(visitor), "unauthorized")
    failed(await ask(office.client, "nobody"), "not_found")


@pytest.mark.parametrize("field,slot", [
    ("forward", "always"), ("busy", "busy"), ("unavailable", "unavailable"), ("no_answer", "no_answer")])
async def test_every_rule_accepts_the_same_actions_and_reports_what_it_saved(hass, office, field, slot):
    from custom_components.voip_stack.ha.services import service_handlers, services

    await services.async_register_services(hass, {
        "set_phone_settings": service_handlers._handle_set_phone_settings_service})

    async def save(**values):
        await hass.services.async_call("voip_stack", "set_phone_settings", {
            "device_id": "desk", **{f"{field}_{key}": value for key, value in values.items()}}, blocking=True)
        record = office.entry.subentries[office.accounts["desk"]["subentry_id"]]
        return getattr(persisted_phone_policy(record.data), slot), ok(await ask(office.client))["rules"][field]

    for row in pick(ok(await ask(office.client))["choices"], "numbers"):
        saved, shown = await save(action="number", to=row["target"])
        assert saved == PhoneDestination("mobile", row["target"])
        assert (shown["id"], shown["kind"], shown["detail"]) == (row["id"], row["kind"], row["detail"])
        # An automation can name the type instead of the private identity.
        assert (await save(action="number", to=row["kind"]))[0] == saved
    saved, shown = await save(action="voicemail", to="anna")
    assert saved == PhoneDestination("voicemail", "anna") and shown["name"] == "anna"
    saved, shown = await save(action="forward", to="103")
    assert saved == PhoneDestination("contact", "anna") and shown["endpoint_id"] == "anna"
    saved, shown = await save(action="forward", to="+39 055 555 0199")
    assert saved == PhoneDestination("contact", "+39 055 555 0199") and shown["kind"] == "manual"
    saved, shown = await save(action="hangup")
    assert saved == PhoneDestination("hangup") and shown["kind"] == "hangup"
    for values in ({"action": "number", "to": "0" * 32}, {"action": "number"}, {"action": "voicemail"},
                   {"action": "forward", "to": "desk"}, {"action": "forward"}):
        with pytest.raises(ServiceValidationError):
            await save(**values)
    assert ok(await ask(office.client))["rules"][field]["kind"] == "hangup"
    assert await save(action="none") == (None, None)


async def test_a_deleted_number_is_reported_and_never_replaced(office):
    record = office.entry.subentries[office.accounts["desk"]["subentry_id"]]
    home = office.contact["numbers"][1]
    update_phone_subentry(office.hass, office.entry, "desk", {
        "call_policy": {"busy": {"kind": "mobile", "target": home["number_id"]}}})
    assert ok(await ask(office.client))["rules"]["busy"]["kind"] == "home"
    ok(await office.call("save", contact={**office.contact, "numbers": [
        row for row in office.contact["numbers"] if row["label"] != "home"]}))
    answer = ok(await ask(office.client))
    assert answer["rules"]["busy"] == {"id": f'voip_stack:route:["mobile","{home["number_id"]}"]',
                                       "kind": "missing_number", "name": "", "detail": ""}
    assert len(pick(answer["choices"], "numbers")) == 4
    assert persisted_phone_policy(office.entry.subentries[record.subentry_id].data).busy.target == home["number_id"]


async def test_rules_saved_before_this_list_keep_their_meaning(office):
    """An older rule can hold an extension, a login or a public number instead of an identity."""
    subentry_id = office.accounts["desk"]["subentry_id"]
    rows = route_choices(office.entry, subentry_id)
    for target in ("anna", "103"):
        rule = route_rule(office.entry, ("desk",), PhoneDestination("contact", target), rows)
        assert rule["endpoint_id"] == "anna"
    ok(await office.call("save", contact={"name": "Supplier", "numbers": [{"raw": "+39 055 555 0177"}]}))
    rule = route_rule(office.entry, ("desk",), PhoneDestination("contact", "+390555550177"), rows)
    assert (rule["kind"], rule["name"]) == ("contact", "Supplier")
    rule = route_rule(office.entry, ("desk",), PhoneDestination("contact", "sip:door@example.org"), rows)
    assert (rule["kind"], rule["name"]) == ("sip", "sip:door@example.org")
