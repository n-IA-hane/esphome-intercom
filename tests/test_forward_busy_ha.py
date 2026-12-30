"""A forwarding rule can choose a different reply from the destination's failure."""

import asyncio

import pytest

from .test_automation_originate_ha import assert_call_resources_released
from .test_native_route_precedence_ha import attach
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_until

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_busy_policy_returns_486_and_keeps_the_received_decline(queue_lab):
    room = queue_lab
    room.phones[1].final_status = 603
    menu = await attach(room, {"destination": "Wakeup-Caller"}, [
        {"action": "voip_stack.forward", "data": {"destination": "bedroom1", "on_failure": "busy"}},
    ], trigger_name="voip_stack.call_received")
    ended = await attach(room, {}, [{"event": "observed_call_end"}], trigger_name="voip_stack.call_ended")
    caller, _audio = await room.caller()
    try:
        result = await caller.invite(target="Wakeup-Caller", remote_host="127.0.0.1",
            remote_sip_port=room.runtime.transport_config["sip_port"], timeout=4)
        if result == "ringing":
            await caller.wait_for_final(timeout=4)
        await wait_until(lambda: not room.calls.sessions)
        await room.hass.async_block_till_done()
        assert caller.last_sip_status_code == 486
        event, = ended.snapshots
        assert event["reason"] == "busy"
        assert event["sip_status_code"] == 603
        assert_call_resources_released(room)
    finally:
        await caller.terminate()
        for rule in (menu, ended):
            rule.detach()
            await asyncio.gather(*rule.tasks)
