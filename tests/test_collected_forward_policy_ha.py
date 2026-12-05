"""Caller-selected keypad destinations cannot silently select an outgoing trunk."""

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.terminal_test_inputs import legacy_intent_from

import asyncio

import pytest
import voluptuous as vol
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack.ha.automation import automation_call
from custom_components.voip_stack import trigger
from custom_components.voip_stack.ha.configuration.const import DOMAIN
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection, DestinationScope
from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.plan.route_precedence import RouteProposalWindow
from custom_components.voip_stack.drivers.sip.sip_client import SipDatagramQueueProtocol

from .test_automation_originate_ha import lab as lab, assert_call_resources_released
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_trunk_calls_ha import trunks as trunks, sip_test_account

pytestmark = pytest.mark.ha


def route_execution(session, pending, digits):
    """Use the production proposal window owned by a native route trigger."""
    from custom_components.voip_stack.ha.automation.automation_context import CallExecution

    actor = object()
    window = RouteProposalWindow({actor: {}}, valid=lambda: session.live,
        ambiguous=lambda: pytest.fail("A single routing execution cannot be ambiguous"))
    pending.proposals = window
    return CallExecution(session.token, {}, route_actor=actor, route_window=window,
        dtmf_result={"status": "received", "digits": digits})


@pytest.mark.parametrize("digits", ["12025550123", "*21*12345#"])
@pytest.mark.parametrize(("allow_external", "blocked_account"), [
    (None, False), (False, False), (True, False), (True, True),
])
async def test_collected_digits_require_permission_and_preserve_phone_restrictions(
    trunks, digits, allow_external, blocked_account,
):
    """Digest ingress, native HA Script, SIP INFO digits and real provider socket."""
    lab = trunks
    if blocked_account:
        account = sip_test_account(lab, "bedroom1")
        lab.runtime.transport_config["external_call_blocked_endpoints"] = ["bedroom1"]
    else:
        bind_peer(lab)
        lab.runtime.trunk_configs["remote"]["trunk_inbound_default_target"] = "Wakeup-Caller"
    actions = [
        {"action": "voip_stack.wait_for_dtmf", "data": {
            "timeout": 3, "max_digits": len(digits), "terminator": ""}},
        {"action": "voip_stack.forward", "data": {
            "use_collected_digits": True, "on_failure": "terminate"}},
    ]
    if allow_external is not None:
        actions[1]["data"]["allow_external_numbers"] = allow_external
    actions = await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(actions))
    script = Script(lab.hass, actions, "Collected input boundary", DOMAIN)
    runs = []

    def runner(variables, _description, context):
        task = lab.hass.async_create_task(script.async_run(variables, context=context))
        runs.append(task)
        return task

    subject = trigger.VoipCallTrigger(lab.hass, TriggerConfig(
        "voip_stack.call_received", options={"destination": "Wakeup-Caller",
            "ingress": "extension" if blocked_account else "trunk"}))
    detach = await subject.async_attach_runner(runner)
    caller = (peer_client("UDP", caller=account.username,
        username=account.username, password=account.password)
        if blocked_account else peer_client("UDP"))
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    try:
        result = await caller.invite(target="Wakeup-Caller" if blocked_account else "450", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call", (result, caller.last_sip_status_code)
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert session is not None and session.owner == "automation"
        if blocked_account:
            assert session.metadata["source_endpoint_id"] == "bedroom1"
        else:
            assert session.metadata["inbound_trunk_id"] == "remote"
            assert session.metadata["origin"] == "trunk"
            assert not session.metadata.get("source_endpoint_id")
        application = automation_call.automation_call(lab.hass, session.call_id)
        async with asyncio.timeout(3):
            while application.operation is None or application.operation.get_name() != "automation-wait_for_dtmf":
                await asyncio.sleep(0)
        for digit in digits:
            assert await caller.send_dtmf_info(digit)
        outcomes = await asyncio.wait_for(asyncio.gather(*runs, return_exceptions=True), 3)
        # If this regresses, retain proof of the real INVITE, not just a route
        # decision or mocked dispatch that never reached the provider socket.
        if not any(isinstance(outcome, BaseException) for outcome in outcomes):
            await asyncio.wait_for(lab.phones[0].invited.wait(), 3)
        assert len(outcomes) == 1
        if allow_external and not blocked_account:
            assert not isinstance(outcomes[0], BaseException), outcomes
            assert len(lab.phones[0].invites) == 1
            assert not lab.phones[1].invites
            await caller.terminate()
        else:
            assert isinstance(outcomes[0], ServiceValidationError), (
                outcomes, [request.uri for phone in lab.phones for request in phone.invites])
            assert outcomes[0].translation_key == (
                "external_calls_disabled" if blocked_account else "collected_external_destination_denied")
            assert not any(phone.invites for phone in lab.phones)
            assert lab.calls.task_for(session.call_id, "forward") is None
            assert not session.artifacts.forward_claim
            # An unhandled error ends this controlling Script normally. The
            # admission error itself does not start an outgoing call.
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_call_resources_released(lab)
    finally:
        detach()
        for task in runs:
            if not task.done():
                task.cancel()
        await asyncio.gather(*runs, return_exceptions=True)
        for session in tuple(lab.calls.sessions.values()):
            barrier = lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
            if barrier is not None:
                await barrier
        await caller.close()


@pytest.mark.parametrize("target", ["public", "service", "number_alias", "uri_alias", "domain_alias"])
@pytest.mark.parametrize("pending_kind", ["ordinary", "ring_group", "outgoing_automation"])
async def test_collected_pending_route_rejects_before_mutating_call(trunks, target, pending_kind, monkeypatch):
    from custom_components.voip_stack.ha.automation.automation_context import CallExecution, current_execution
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    lab = trunks
    first = lab.runtime.trunk_configs["home"]
    first["trunk_domain"] = "provider.example"
    choices = {"public": "12025550123", "service": "*21*12345#",
               "number_alias": "123", "uri_alias": "124", "domain_alias": "125"}
    lab.runtime.directory.replace([*lab.roster,
        RosterEntry("123", number="12025550123"),
        RosterEntry("124", sip_uri=f"sip:12025550123@127.0.0.1:{first['trunk_port']}"),
        RosterEntry("125", sip_uri=f"sip:12025550123@provider.example:{first['trunk_port']}"),
    ])
    session = lab.calls.upsert("pending-collected", owner="router", state="ringing",
        caller="Caller", callee="Original")
    future = lab.hass.loop.create_future()
    pending = PendingRoute(future=future)
    source = None
    if pending_kind == "ring_group":
        from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
        from tests.support.reference_driver import PortDriver

        pending.ring_group_endpoint_ids = ("bedroom0",)
        with monkeypatch.context() as composition:
            composition.setattr(lab.calls, "leg_driver_factory",
                lambda owner, leg: PortDriver(lab.calls, owner, leg))
            lab.calls.add_leg(session.call_id, "caller", kind=LegKind.SIP, role="caller", state="ringing")
        leg = session.legs["caller"]
        source = leg.driver
        lab.calls.attach_leg_media(session.call_id, leg.leg_id, "audio", source.port)
        dial = DialAttempt(session, offers=DocumentOffers(current=lambda *_: True))
    elif pending_kind == "outgoing_automation":
        pending.outgoing_automation = True
    pending.publish(lab.calls, session.call_id)
    before = (session.owner, session.state, session.callee, session.revision, dict(session.metadata))
    execution = (route_execution(session, pending, choices[target]) if pending_kind == "ordinary"
        else CallExecution(session.token, {},
            dtmf_result={"status": "received", "digits": choices[target]}))
    token = current_execution.set(execution)
    try:
        if pending_kind == "ordinary":
            action = lab.hass.services.async_call(DOMAIN, "forward",
                {"use_collected_digits": True}, blocking=True)
        else:
            # These internal owners can bypass the service's early pending
            # branch. Verify their real canonical dispatcher retains the original selection.
            action = lab.runtime.forwarding.forward(call_id=session.call_id,
                destination=choices[target], selection=DestinationSelection.collected(choices[target]))
        with pytest.raises(ServiceValidationError if pending_kind == "ordinary" else PlanAdmissionError) as caught:
            await action
        assert (caught.value.translation_key if pending_kind == "ordinary" else caught.value.code
            ) == "collected_external_destination_denied"
        assert (session.owner, session.state, session.callee, session.revision, dict(session.metadata)) == before
        assert not future.done()
        assert not pending.forward_handoff
        assert not any(phone.invites for phone in lab.phones)
        if source is not None:
            assert dial.accepting and session.artifacts.dial_attempt is dial
            assert session.legs[source.leg_id].driver is source and not source.port.closed
    finally:
        current_execution.reset(token)


@pytest.mark.parametrize("data", [
    {"use_collected_digits": True, "_collected_local_only": False},
    {"use_collected_digits": True, "_collected_local_only": True},
    {"destination": "111", "allow_external_numbers": True},
])
async def test_forward_schema_rejects_private_marker_and_unrelated_permission(lab, data):
    with pytest.raises(vol.Invalid):
        await lab.hass.services.async_call(DOMAIN, "forward", data, blocking=True)


async def test_local_collected_pending_decision_keeps_restriction_for_its_consumer(trunks):
    from custom_components.voip_stack.ha.automation.automation_context import current_execution
    from custom_components.voip_stack.ha.automation.inbound import AutomationRoute
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    lab = trunks
    lab.runtime.directory.replace([*lab.roster, RosterEntry("111",
        metadata={"virtual_endpoint": "automation", "automation_timeout": 30})])
    session = lab.calls.upsert("local-pending-selection", owner="router", state="ringing",
        caller="Caller", callee="Original")
    future = lab.hass.loop.create_future()
    pending = PendingRoute(future=future)
    pending.publish(lab.calls, session.call_id)
    token = current_execution.set(route_execution(session, pending, "111"))
    try:
        await lab.hass.services.async_call(DOMAIN, "forward",
            {"use_collected_digits": True}, blocking=True)
        decision = AutomationRoute.from_payload(future.result())
        assert decision.action == "forward" and decision.destination == "111"
        assert decision.selection.scope is DestinationScope.LOCAL_DESTINATIONS
        assert not any(phone.invites for phone in lab.phones)
    finally:
        current_execution.reset(token)
