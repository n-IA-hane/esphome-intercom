"""Card transfers preserve their Call generation through HA authorization.

The registered schema, permissions, Call registry and service adapter are real.
Only the admitted transfer entry records the request and returns an unavailable
destination; this boundary selection opens no socket and claims no media or
topology qualification. Native transfer suites cover those separate behaviors.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.services import phone_control
from custom_components.voip_stack.ha.services import transfer
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.session import CallSession
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.transfer import TransferOutcome

from .test_browser_decline_occurrence_ha import DeclineRig
from .test_browser_decline_occurrence_ha import decline_rig as decline_rig
from .test_managed_phones_ha import custom_integration_path as custom_integration_path

pytestmark = pytest.mark.ha


def established_call(rig: DeclineRig) -> CallSession:
    """Provide authoritative established inputs without simulating transfer."""
    with rig.calls.state_operation():
        session = rig.calls.upsert(
            "transfer-occurrence", state="in_call", owner="browser",
            source_endpoint_id=rig.endpoint.endpoint_id,
            dest_endpoint_id=rig.other.endpoint_id,
        )
        for endpoint, role in ((rig.endpoint, "caller"), (rig.other, "callee")):
            rig.calls.claim_endpoint(session.call_id, endpoint.endpoint_id, role=role)
            rig.calls.observe_leg(session.call_id, f"participant:{endpoint.endpoint_id}",
                kind=LegKind.SIP, role=role, state="in_call", endpoint_id=endpoint.endpoint_id)
    return session


def command_data(
    rig: DeclineRig, session: CallSession, kind: str, selector: str,
) -> dict[str, Any]:
    """Match the card's public payload, including the selected generation."""
    rig.runtime.preferred_phone_device_id = rig.endpoint.device_id
    return {
        **({"device_id": rig.endpoint.device_id} if selector == "explicit" else {}),
        "call_id": session.call_id,
        "expected_generation": session.generation,
        **({"destination": "destination-account"} if kind == "blind"
           else {"replaces_call_id": "consultation-call"}),
    }


async def invoke(rig: DeclineRig, data: dict[str, Any]) -> dict[str, Any]:
    """Cross HA's registered validation and authenticated command boundary."""
    return await rig.hass.services.async_call(
        "voip_stack", "transfer", data, blocking=True, return_response=True,
        context=Context(user_id=rig.user.id),
    )


@pytest.fixture
def admitted_transfers(monkeypatch: pytest.MonkeyPatch):
    requests = []

    async def unavailable_destination(runtime, request, *, hass=None):
        requests.append((runtime.sip.control_session(request.call_id), request))
        return TransferOutcome(False, TerminalReason.UNAVAILABLE,
                               detail="controlled_destination_unavailable")

    monkeypatch.setattr(transfer, "async_transfer_call", unavailable_destination)
    return requests


@pytest.mark.parametrize("kind", ["blind", "attended"])
@pytest.mark.parametrize("scope", ["legacy", "exact"])
@pytest.mark.parametrize("selector", ["explicit", "preferred"])
async def test_current_card_transfer_reaches_authorized_adapter(
    decline_rig: DeclineRig, admitted_transfers, kind: str, scope: str, selector: str,
):
    rig = decline_rig
    session = established_call(rig)
    data = command_data(rig, session, kind, selector)
    if scope == "legacy":
        data.pop("expected_generation")
    participants, claims = dict(session.legs), dict(session.endpoint_claims)
    result = await invoke(rig, data)
    assert result["success"] is False and result["status"] == 480
    assert result["call_id"] == session.call_id
    assert len(admitted_transfers) == 1
    selected, request = admitted_transfers[0]
    assert selected is session and request.endpoint_id == rig.endpoint.endpoint_id
    assert request.destination == data.get("destination", "")
    assert request.replaces_call_id == data.get("replaces_call_id", "")
    assert session.live and session.legs == participants and session.endpoint_claims == claims


@pytest.mark.parametrize("kind", ["blind", "attended"])
@pytest.mark.parametrize("timing", ["before_command", "during_authorization"])
@pytest.mark.parametrize("selector", ["explicit", "preferred"])
async def test_old_card_transfer_cannot_enter_replacement(
    decline_rig: DeclineRig, admitted_transfers, monkeypatch: pytest.MonkeyPatch,
    kind: str, timing: str, selector: str,
):
    rig = decline_rig
    previous = established_call(rig)
    data = command_data(rig, previous, kind, selector)
    authorized, release = asyncio.Event(), asyncio.Event()
    native_authorize = phone_control.async_require_phone_service_control

    async def authorize(*args: Any, **kwargs: Any) -> None:
        await native_authorize(*args, **kwargs)
        authorized.set()
        await release.wait()

    command = None
    if timing == "during_authorization":
        monkeypatch.setattr(phone_control, "async_require_phone_service_control", authorize)
        command = asyncio.create_task(invoke(rig, data))
        rig.tasks.append(command)
        # A schema rejection is an immediate failure, never an indefinite wait
        # for authorization that the rejected command cannot enter.
        reached = asyncio.create_task(authorized.wait())
        try:
            done, _ = await asyncio.wait((command, reached), return_when=asyncio.FIRST_COMPLETED)
            if command in done:
                await command
            assert authorized.is_set()
        finally:
            reached.cancel()
            await asyncio.gather(reached, return_exceptions=True)
    await rig.calls.terminate_call_wait(previous.call_id,
        intent=TerminationIntent(TerminalReason.CANCELLED))
    current = established_call(rig)
    assert current is not previous and current.generation != previous.generation
    participants, claims = dict(current.legs), dict(current.endpoint_claims)
    records = []
    unsubscribe = rig.calls.subscribe_state(records.append)
    release.set()
    try:
        with pytest.raises(ServiceValidationError, match="generation"):
            if command is None:
                await invoke(rig, data)
            else:
                await command
        assert not admitted_transfers
        assert rig.calls.get_session(current.call_id) is current and current.live
        assert current.legs == participants and current.endpoint_claims == claims
        assert all(not leg.closed for leg in participants.values())
        assert not records
    finally:
        release.set()
        unsubscribe()


@pytest.mark.parametrize("selector", ["explicit", "preferred"])
async def test_zero_generation_is_not_an_unfenced_transfer(
    decline_rig: DeclineRig, admitted_transfers, selector: str,
):
    rig = decline_rig
    session = established_call(rig)
    data = command_data(rig, session, "blind", selector)
    data["expected_generation"] = 0
    with pytest.raises(ServiceValidationError, match="generation"):
        await invoke(rig, data)
    assert not admitted_transfers and session.live


@pytest.mark.parametrize("replacement", [False, True])
async def test_automation_transfer_keeps_its_trigger_generation_after_authorization(
    decline_rig: DeclineRig, admitted_transfers, monkeypatch: pytest.MonkeyPatch,
    replacement: bool,
):
    from custom_components.voip_stack.ha.automation.automation_context import CallExecution, current_execution

    rig = decline_rig
    previous = established_call(rig)
    authorized, release = asyncio.Event(), asyncio.Event()
    native_authorize = phone_control.async_require_phone_service_control

    async def authorize(*args: Any, **kwargs: Any) -> None:
        await native_authorize(*args, **kwargs)
        authorized.set()
        await release.wait()

    monkeypatch.setattr(phone_control, "async_require_phone_service_control", authorize)
    context = current_execution.set(CallExecution(previous.token,
        {"device_id": rig.endpoint.device_id, "automation_control": "routable"}))
    try:
        command = asyncio.create_task(invoke(rig, {"destination": "destination-account"}))
        rig.tasks.append(command)
    finally:
        current_execution.reset(context)
    reached = asyncio.create_task(authorized.wait())
    try:
        done, _ = await asyncio.wait((command, reached), return_when=asyncio.FIRST_COMPLETED)
        if command in done:
            await command
        assert authorized.is_set()
    finally:
        reached.cancel()
        await asyncio.gather(reached, return_exceptions=True)
    current = previous
    if replacement:
        await rig.calls.terminate_call_wait(previous.call_id,
            intent=TerminationIntent(TerminalReason.CANCELLED))
        current = established_call(rig)
        assert current.generation != previous.generation
    participants, claims = dict(current.legs), dict(current.endpoint_claims)
    records = []
    unsubscribe = rig.calls.subscribe_state(records.append)
    release.set()
    try:
        if replacement:
            with pytest.raises(ServiceValidationError, match="generation"):
                await command
            assert not admitted_transfers
        else:
            result = await command
            assert result["success"] is False and result["status"] == 480
            assert len(admitted_transfers) == 1 and admitted_transfers[0][0] is previous
        assert rig.calls.get_session(current.call_id) is current and current.live
        assert current.legs == participants and current.endpoint_claims == claims
        assert not records
    finally:
        release.set()
        unsubscribe()
