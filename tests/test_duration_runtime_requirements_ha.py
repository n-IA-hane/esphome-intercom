"""Application leaves require their stored duration instead of inventing one."""

import asyncio
from types import SimpleNamespace

import pytest
from pytest_homeassistant.common import MockConfigEntry
from custom_components.voip_stack.drivers.sip.termination import terminal_response

from custom_components.voip_stack.pbx.input.call_ivr import CallIVR
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.call.dtmf import DtmfSource
from custom_components.voip_stack.ha.composition import parking
from custom_components.voip_stack.ha.sip.plan_execution import application_sip_result
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import (
    TerminationInitiator, TerminationIntent,
)
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.plan.plan import ApplicationDisposition, ApplicationResult
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from tests.support.parking_inputs import parking_application_request
from tests.support.virtual_clock import VirtualClock

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("settings", [{}, {"timeout": 47}])
async def test_parking_never_arms_a_default_residence_when_policy_is_missing(hass, settings):
    clock = VirtualClock()
    registry = CallRegistry(allow_dark_sessions=True, clock=clock)
    registry.activate()
    runtime = VoipStackRuntime({}, {}, {}, EndpointRegistry(), None, sip=registry)
    entry = MockConfigEntry(domain="voip_stack", data={"parking": settings})
    entry.runtime_data = runtime
    entry.add_to_hass(hass)
    parking.compose_parking(hass, runtime)
    request, driver = parking_application_request(hass, registry)
    session = request.session
    try:
        result = await parking.enter_parking_application(hass, request, "")
        if settings:
            assert result.disposition is ApplicationDisposition.DEFERRED
            subject = result.application
            await asyncio.gather(*tuple(session.tasks))
            assert subject.settings.timeout == 47
            assert subject.parked.deadline == 47
            assert subject.parked.timer is not None and not subject.parked.timer.done()
            assert subject.media_ready and session.answer_committed
            assert session.termination_intent is None
            assert driver.port is subject.media.audio_leg and not driver.port.closed
        else:
            assert result.disposition is ApplicationDisposition.REFUSED
            assert result.application is None
            assert runtime.services.get("parking") is None
            assert session.parking is None and not clock.pending and not session.tasks
            assert not session.answer_committed
            intent = TerminationIntent(
                result.cause, initiator=TerminationInitiator.APPLICATION,
                detail=result.detail,
            )
            assert intent.reason is TerminalReason.APPLICATION_FAILED
            assert intent.detail == "parking_failed"
            assert terminal_response(intent).status == 503
            assert application_sip_result(result).status == 503
            assert application_sip_result(ApplicationResult.refused(
                TerminalReason.ROUTE_FAILED,
            )).status == 480
    finally:
        await runtime.services.shutdown(registry)
    assert driver.port.closes == 1 and not clock.pending


@pytest.mark.parametrize("method", ["next_digit", "collect"])
async def test_keypad_wait_requires_an_explicit_resolved_duration(method):
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("keypad", state="ringing")
    owner = SimpleNamespace(session=session)
    session.control.bind_application(owner)
    ivr = CallIVR(None, session.dtmf_input.acquire(owner, source=DtmfSource.CALLER))
    # Queue a valid reply so a hidden default cannot turn this witness into a
    # long wall-clock wait. The call must refuse an absent policy nevertheless.
    session.dtmf_input.feed("#", source=DtmfSource.CALLER, application=owner)
    with pytest.raises(TypeError, match="timeout"):
        await getattr(ivr, method)()
    await ivr.close()
