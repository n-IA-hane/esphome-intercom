"""An admitted browser Answer cannot outlive a valid Hangup of its preparation."""

import asyncio
import json

from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.pending_route import PendingRoute
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call.route_selection import RouteChoice
from tests.command_test_inputs import command_runtime as command_runtime
from tests.support.reference_driver import DocumentPortDriver
from tests.support.shared_codec_browser import Card
from tests.test_browser_logical_availability_ha import resources
from tests.test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser, logical_browser as logical_browser,
    registered_phones as registered_phones, trunks as trunks, lab as lab,
)
from tests.terminal_test_inputs import legacy_intent_for

pytestmark = pytest.mark.ha


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)


@pytest.mark.browser_real
@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 30}], indirect=True)
async def test_public_hangup_retires_browser_answer_during_connection_preparation(
    canonical_browser, registered_phones, hass_ws_client, hass_admin_user, tmp_path, monkeypatch,
):
    current = canonical_browser
    card = Card()
    entered, release = asyncio.Event(), asyncio.Event()
    captured = []
    native_factory = current.calls.connection_factory
    evidence = {"route": "registered SIP caller -> actual Chromium account",
                "gate": "existing asynchronous connection backend, before conversation commit"}

    async def hold_preparation(session, *args, **kwargs):
        backend = await native_factory(session, *args, **kwargs)
        captured.append(session)
        entered.set()
        await release.wait()
        return backend

    monkeypatch.setattr(current.calls, "connection_factory", hold_preparation)
    hangup = None
    try:
        await card.start(current, hass_ws_client, tmp_path / "card", hass_admin_user)
        await asyncio.to_thread(registered_phones[2].command, "/dial 221")
        await card.command("wait-answer")
        await card.command("answer")
        await asyncio.wait_for(entered.wait(), 3)
        session = captured[0]
        dial = session.artifacts.dial_attempt
        assert session.live and not session.answer_committed and not dial.adoptions
        context = Context(user_id=hass_admin_user.id)
        with pytest.raises(ServiceValidationError):
            await current.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "browser-casa", "call_id": session.call_id,
                "expected_generation": session.generation - 1,
            }, blocking=True, context=context)
        assert session.live and dial.operation.current
        evidence["old_generation_rejected"] = True
        hangup = asyncio.create_task(current.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "browser-casa", "call_id": session.call_id,
            "expected_generation": session.generation,
        }, blocking=True, context=context))
        await until(lambda: hangup.done() or not session.live)
        evidence["hangup_returned"] = hangup.done()
        evidence["live_before_preparation_release"] = session.live
        offers = [offer for offer in dial.offers.pending.values()
                  if offer.leg.endpoint_id == current.browser_endpoint_id]
        assert not session.live or not dial.operation.current or all(offer.closed for offer in offers)
        release.set()
        await hangup
        await until(lambda: not current.calls.sessions)
        await until(lambda: resources(current)["call_scoped_quiescent"])
        assert session.terminated.is_set() and not session.live
        assert session.termination_intent.reason is TerminalReason.LOCAL_HANGUP
        assert not current.runtime.endpoints.require(current.browser_endpoint_id).active_call_id
        evidence["terminal_without_resurrection"] = True
    finally:
        release.set()
        if hangup is not None:
            await asyncio.gather(hangup, return_exceptions=True)
        for session in list(current.calls.sessions.values()):
            await current.calls.terminate_call_wait(session.call_id,
                intent=legacy_intent_for(current.calls.terminate_call_wait, "test_done"))
        await card.close()
        (tmp_path / "ANSWER-HANGUP-PREPARATION.json").write_text(json.dumps(evidence, indent=2) + "\n")


async def test_pending_shared_fanout_hangup_cannot_end_another_adopted_output(command_runtime):
    from custom_components.voip_stack.ha.services import softphone_termination
    from tests.test_softphone_termination_ha import command

    lab = command_runtime
    session, winner = lab.create("shared-output", state="in_call")
    lab.calls.claim_endpoint(session.call_id, "bedroom", role="destination")
    lab.calls.observe_leg(session.call_id, "browser:bedroom", kind=LegKind.BROWSER,
        role="ha_softphone", state="connecting", endpoint_id="bedroom")
    pending = session.legs["browser:bedroom"]
    pending.bind_driver(DocumentPortDriver(lab.calls, session, pending))
    dial = lab.offer(session, "kitchen", "bedroom")
    dial.acceptance_limit = None
    future = asyncio.get_running_loop().create_future()
    PendingRoute(future=future, ring_group_endpoint_ids=("kitchen", "bedroom")).publish(lab.calls, session.call_id)
    payload = dial.offers.pending["browser:kitchen:document-kitchen"].leg
    receipt = dial.adopt(payload, winner.leg)
    assert dial.offers.respond(RouteChoice(action="answer_ha", endpoint_id="bedroom",
        media_client_id="document-bedroom"))
    with pytest.raises(ServiceValidationError):
        await softphone_termination.async_hangup_browser_call(lab.hass, command(lab, session, "bedroom"))
    assert receipt.current and session.live and winner.port.closes == 0
    assert not future.done()
