"""Public lifecycle aliases belong to the committed occurrence, not a feature."""

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call.activity import CallActivityKind

from .test_committed_projection_ha import projection as projection

pytestmark = pytest.mark.ha


async def test_lifecycle_alias_preserves_application_and_unchanged_occurrences(hass, projection):
    runtime, events = projection
    registry = runtime.sip
    with registry.state_operation():
        session = registry.upsert("public-occurrence", owner='browser_phone', state="ringing",
            caller="Kitchen", callee="Office")
        registry.claim_endpoint(session.call_id, "office")
        registry.observe_leg(session.call_id, "browser:office", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="office", state="ringing")
    await hass.async_block_till_done()
    phone = [event for event in events if event["scope"] == "session"]
    assert [(event["type"], event["event_type"]) for event in phone] == [("ringing", "ringing")]
    events.clear()
    with registry.state_operation():
        registry.transition(session.call_id, state="in_call")
        registry.observe_leg(session.call_id, "browser:office", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="office", state="in_call")
    await hass.async_block_till_done()
    phone = [event for event in events if event["scope"] == "session"]
    assert [(event["type"], event["event_type"]) for event in phone] == [("answered", "answered")]
    events.clear()
    session.update_metadata(connected_party="Accepted peer")
    await hass.async_block_till_done()
    phone = [event for event in events if event["scope"] == "session"]
    assert [(event["type"], event["event_type"]) for event in phone] == [("answered", "state_changed")]
    events.clear()
    session.record_activity(CallActivityKind.VOICEMAIL_RECORDING)
    await hass.async_block_till_done()
    application = [event for event in events if event["event_type"] == "voicemail_recording"]
    assert len(application) == 1 and application[0]["type"] == "answered"
    assert application[0]["state"] == "in_call"
