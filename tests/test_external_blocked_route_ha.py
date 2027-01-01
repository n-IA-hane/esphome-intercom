"""An account that may not call outside can be connected to an internal destination instead."""

import asyncio

from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers.trigger import TriggerConfig
import probatio
import pytest

from custom_components.voip_stack.drivers.sip.sip_client import SipDatagramQueueProtocol
from custom_components.voip_stack import trigger
from custom_components.voip_stack.ha.configuration.const import DOMAIN
from custom_components.voip_stack.ha.services import browser_originate
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.pbx.account.phone_policy import PhoneDestination, PhonePolicy
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.plan.routing import RouteAction

from .plan_test_inputs import close_plan, plan_runtime
from .test_automation_originate_ha import assert_call_resources_released, lab as lab, tts_fixture
from .test_browser_origination_plan_ha import caller, command
from .test_external_call_account_setting_ha import _custom_integrations as _custom_integrations, phones as phones
from .test_peer_trunk_ingress_ha import peer_client
from .test_trunk_calls_ha import sip_test_account, trunks as trunks

pytestmark = pytest.mark.ha
RULE = PhoneDestination("contact", "reception")


def account_entry(identity):
    return RosterEntry(identity, name=identity.title(), metadata={
        "local_ha": True, "endpoint_id": identity, "endpoint_kind": "browser"})


async def resolve(lab, user, endpoint, destination):
    return await browser_originate._async_resolve_browser_call_route(
        command(lab.hass, user, destination), endpoint_id=endpoint.endpoint_id,
        browser_endpoint=endpoint, routing_scope={})


def desk(lab, user, rule, **accounts):
    lab.runtime.trunk_config["trunk_allowed_ips"] = ["127.0.0.1/32"]
    endpoint = caller(lab, user)
    endpoint = lab.runtime.endpoints.update(endpoint.endpoint_id, policy=PhonePolicy(external_blocked=rule))
    for identity, policy in accounts.items():
        lab.runtime.endpoints.register(PhoneEndpoint(
            identity, identity.title(), "browser", username=identity, availability="available", policy=policy))
    return endpoint


@pytest.mark.parametrize("destination", ["441234567890", "sip:441234567890@provider.example"])
async def test_a_barred_card_call_continues_to_the_chosen_account(hass, hass_admin_user, destination):
    lab = plan_runtime(hass, [account_entry("reception")], blocked=True)
    endpoint = desk(lab, hass_admin_user, RULE, reception=PhonePolicy())
    try:
        resolved = await resolve(lab, hass_admin_user, endpoint, destination)
        assert resolved.route.action is not RouteAction.TRUNK
        assert resolved.route.entry.id == "reception"
        # The number the person dialed stays in the call, the restriction stays on the caller.
        assert resolved.dialed_target == destination
        lab.runtime.transport_config["external_call_allowed_numbers"] = {endpoint.endpoint_id: ["441234567890"]}
        assert (await resolve(lab, hass_admin_user, endpoint, destination)).route.target == destination
    finally:
        await close_plan(lab)


async def test_the_alternative_cannot_leave_the_pbx_or_loop(hass, hass_admin_user):
    lab = plan_runtime(hass, [account_entry("reception"), account_entry("restricted")], blocked=True)
    outside = PhonePolicy(always=PhoneDestination("contact", "441234567890"))
    endpoint = desk(lab, hass_admin_user, RULE, reception=outside)
    try:
        with pytest.raises(ServiceValidationError) as raised:
            await resolve(lab, hass_admin_user, endpoint, "449999999999")
        assert raised.value.translation_key == "external_calls_disabled"
    finally:
        await close_plan(lab)


async def test_only_the_callers_own_rule_applies(hass, hass_admin_user):
    """A restricted phone that forwards outside refuses the caller as before."""
    lab = plan_runtime(hass, [account_entry("reception"), account_entry("barred")])
    lab.runtime.transport_config["external_call_blocked_endpoints"] = ["barred"]
    endpoint = desk(lab, hass_admin_user, RULE, reception=PhonePolicy(), barred=PhonePolicy(
        always=PhoneDestination("contact", "441234567890"), external_blocked=RULE))
    try:
        assert (await resolve(lab, hass_admin_user, endpoint, "441234567890")).route.action is RouteAction.TRUNK
        with pytest.raises(ServiceValidationError) as raised:
            await resolve(lab, hass_admin_user, endpoint, "Barred")
        assert raised.value.translation_key == "external_calls_disabled"
    finally:
        await close_plan(lab)


@pytest.mark.parametrize("destination", ["External", "+12025550123"])
@pytest.mark.parametrize("rule", [None, PhoneDestination("contact", "Wakeup-Caller")])
async def test_a_barred_sip_phone_hears_why_from_an_automation(trunks, monkeypatch, rule, destination):
    """A digest phone calls through the real listener; no provider may receive the call."""
    lab = trunks
    account = sip_test_account(lab, "bedroom1")
    lab.runtime.transport_config["external_call_blocked_endpoints"] = ["bedroom1"]
    lab.runtime.endpoints.update("bedroom1", policy=PhonePolicy(external_blocked=rule))
    speech = tts_fixture(monkeypatch, lab)
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA([
        {"action": "voip_stack.tts_say", "data": {
            "tts_entity_id": "tts.test", "message": "Wake up"}},
        {"action": "voip_stack.hangup"}])), "Say why", DOMAIN)
    runs, seen = [], []

    def runner(variables, _description, context):
        seen.append(variables)
        runs.append(lab.hass.async_create_task(script.async_run({"trigger": variables}, context=context)))
        return runs[-1]

    detach = await trigger.VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received", options={
        "destination": "Wakeup-Caller", "ingress": "extension"})).async_attach_runner(runner)
    client = peer_client("UDP", caller=account.username, username=account.username, password=account.password)
    client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.7", 0))
    client.local_sip_port = client.transport.get_extra_info("sockname")[1]
    try:
        result = await client.invite(target=destination, remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if rule is None:
            assert client.last_sip_status_code == 403 and not lab.calls.sessions and not runs
            return
        if result == "ringing":
            result = await client.wait_for_final(timeout=3)
        assert result == "in_call", client.last_sip_status_code
        session = lab.calls.get_session(client.dialog_ids.call_id)
        assert session.owner == "automation" and session.metadata["source_endpoint_id"] == "bedroom1"
        assert not seen[0]["call"].get("outbound_trunk_id")
        await asyncio.wait_for(asyncio.gather(*runs), 3)
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert len(speech.calls) == 1
        assert_call_resources_released(lab)
    finally:
        assert not any(phone.invites for phone in lab.phones)
        detach()
        await client.close()


async def test_the_account_form_saves_internal_destinations_only(hass, phones):
    entry, _ = phones
    flow = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"), context={"source": SOURCE_USER})
    fields = probatio.to_field_list(flow["data_schema"], custom_serializer=cv.custom_serializer)
    identity = next(row for row in fields if row["name"] == "identity")["schema"]
    choices = next(row for row in identity if row["name"] == "external_blocked_route")["selector"]["choose"]["choices"]
    assert list(choices) == ["action", "manual"]
    assert [row["label"] for row in choices["action"]["selector"]["select"]["options"]] == ["No rule", "Voicemail"]
    saved = await hass.config_entries.subentries.async_configure(flow["flow_id"], {
        "name": "Garage", "username": "garage", "password": "isolated-editor-password",
        "identity": {"allow_external_calls": False,
                     "external_blocked_route": {"active_choice": "manual", "manual": "Reception message"}}})
    assert saved["type"] == "create_entry", saved
    (row,) = entry.subentries.values()
    assert row.data["call_policy"] == {"external_blocked": {"kind": "contact", "target": "Reception message"}}
    again = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id})
    untouched = again["data_schema"]({"identity": {}})
    await hass.config_entries.subentries.async_configure(again["flow_id"], {
        "name": "Garage", "username": "garage", "password": "", "identity": {
            "external_blocked_route": untouched["external_blocked_route"]}})
    assert entry.subentries[row.subentry_id].data["call_policy"] == row.data["call_policy"]
