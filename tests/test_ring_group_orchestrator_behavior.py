"""Startup guards exercise the shared route owner and canonical source leg."""

from dataclasses import replace

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.configuration.group_config import materialize_ring_step
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from .route_test_inputs import dial_group
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

from .route_test_inputs import route_runtime
from .routing_test_inputs import _invite, routing as routing


pytestmark = pytest.mark.ha


def _admit_source(runtime, target):
    invite = replace(_invite(), target=target)
    registry = runtime.sip
    session = registry.upsert(invite.call_id, state="ringing", owner="router",
        caller=invite.caller, callee=target, source_endpoint_id="esp")
    registry.claim_endpoint(session.call_id, "esp", role="source")
    registry.observe_leg(session.call_id, invite.call_id, kind=LegKind.SIP, role="caller",
        endpoint_id="esp", sip_call_id=invite.call_id, state="ringing")
    registry.set_pending_invite(session.call_id, invite)
    return session, invite


def _unreachable(*_args, **_kwargs):
    raise AssertionError("This startup condition must not prepare a candidate")


async def test_invalid_ring_policy_terminates_source_once(hass, routing):
    runtime, events = routing
    route = route_runtime(hass, runtime, browser_legs_for_member=_unreachable,
        prepare_outbound_leg=_unreachable)
    session, invite = _admit_source(runtime, "Invalid group")
    entry = RosterEntry("invalid", name=invite.target,
        metadata={"members": ["Casa"], "ring_timeout": -1})

    result = await dial_group(route, session, session.legs[invite.call_id], entry)
    await hass.async_block_till_done()

    assert result.status == "ended"
    assert session.termination_intent.reason is TerminalReason.PROTOCOL_ERROR
    assert result.sip_status == 0, "A PBX cause is not proof of a transmitted response"
    assert session.terminated.is_set()
    terminal = [event for event in events if event.get("call_id") == session.call_id
        and event.get("terminal_reason") == TerminalReason.PROTOCOL_ERROR.value]
    assert len(terminal) == 1


async def test_terminated_source_never_starts_group_candidates(hass, routing):
    runtime, _events = routing
    route = route_runtime(hass, runtime, browser_legs_for_member=_unreachable,
        prepare_outbound_leg=_unreachable)
    from custom_components.voip_stack.ha.composition.routing.call_forwarder import bind_forward_admission
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError

    with pytest.raises(PlanAdmissionError) as refused:
        await bind_forward_admission(route, runtime.sip).forward(call_id=_invite().call_id, destination="group")
    assert refused.value.code == "call_inactive"
    assert not runtime.sip.sessions


async def test_ring_group_without_candidates_terminates_cleanly(hass, routing, socket_enabled):
    runtime, _events = routing
    route = route_runtime(hass, runtime, browser_legs_for_member=_unreachable,
        prepare_outbound_leg=_unreachable)
    session, invite = _admit_source(runtime, "Empty group")
    entry = RosterEntry("empty", name=invite.target,
        metadata=materialize_ring_step({"members": [], "ring_timeout": 30}))

    result = await dial_group(route, session, session.legs[invite.call_id], entry)

    assert result.status == "ended"
    assert session.termination_intent.reason is TerminalReason.TRANSPORT_UNREACHABLE
    assert result.sip_status == 0, "An empty plan has no remote wire result"
    assert session.terminated.is_set()
    assert not runtime.endpoints.require("esp").active_call_id
