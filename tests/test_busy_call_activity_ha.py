"""An authenticated SIP caller reaching an occupied phone leaves one Activity entry."""

import pytest
from homeassistant.core import callback

from custom_components.voip_stack.ha.configuration.const import SIP_CALL_ENDED_EVENT
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from .test_queue_call_ha import queue_lab as queue_lab, trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_busy_before_ringing_preserves_the_existing_call_and_records_the_attempt(queue_lab):
    runtime = queue_lab
    active = runtime.calls.upsert("already-talking", state="in_call", owner="bridge")
    runtime.calls.claim_endpoint(active.call_id, "bedroom0", role="destination")
    summaries = []

    @callback
    def record(event):
        summaries.append(event.data)

    remove = runtime.hass.bus.async_listen(SIP_CALL_ENDED_EVENT, record)
    client, _audio = await runtime.caller()
    try:
        result = await client.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=2)
        assert result == "busy" and client.last_sip_status_code == 486
        await runtime.hass.async_block_till_done()
        assert active.live and runtime.runtime.endpoints.require("bedroom0").active_call_id == active.call_id
        assert not runtime.phones[0].invites
        assert len(summaries) == 1
        from custom_components.voip_stack.logbook import _describe_call, _account_terminal_message

        event = summaries[0]
        assert event["state"] == "busy" and event["pbx_phase"] == "terminated"
        assert _describe_call(event)["message"].startswith("Missed call from Source to ")
        assert _account_terminal_message(event, "bedroom0") == "Missed call from Source · busy · SIP 486"
        assert event["reason"] == "busy" and event["sip_status_code"] == 486
        assert event["dest_endpoint_id"] == "bedroom0" and event["source_endpoint_id"] == "source"
        assert event["call_id"] != active.call_id
        assert runtime.calls.get_session(event["call_id"]) is None
    finally:
        remove()
        await client.close()
        await runtime.calls.terminate_call_wait(active.call_id, intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))
