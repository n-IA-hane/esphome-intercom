"""Retirement drains permanent leg owners even when SIP signaling fails."""

import asyncio
import socket
from types import SimpleNamespace

import pytest

from tests.support.module_loader import load_voip_stack_module


control_module = load_voip_stack_module("sip_leg_control")
runtime_module = load_voip_stack_module("pbx_runtime")

pytestmark = pytest.mark.unit


class OwnedTransport:
    """An unbound transport: this unit lane claims no SIP or RTP ports."""

    def __init__(self):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.closed = asyncio.Event()
        self.closes = 0
        self.quiesced = False

    def quiesce(self):
        self.quiesced = True

    async def close(self, _reason):
        self.closes += 1
        self.socket.close()
        self.closed.set()


def retirement_with_failing_bye(error):
    calls = runtime_module.SipEndpointRuntime(allow_dark_sessions=True)
    session = calls.upsert("original", state="in_call", owner="bridge")
    retiring = calls.add_leg(session.call_id, "retiring-wire", role="callee", state="in_call")
    retained = calls.add_leg(session.call_id, "retained-wire", role="caller", state="in_call")
    retiring.media, retained.media = OwnedTransport(), OwnedTransport()
    sent = []

    async def send_bye(wire_id):
        sent.append(wire_id)
        raise error

    # Capture validation already has native HA coverage. Isolate the exact
    # listener control here so a failed writer can exercise actual CallLeg
    # cleanup without starting a Home Assistant or SIP listener.
    control = control_module.SipLegControl.__new__(control_module.SipLegControl)
    control.registry, control.session, control.token = calls, session, session.token
    control.leg, control.wire_id = retiring, retiring.leg_id
    control.client, control.key, control.transaction = None, object(), None
    control.server = SimpleNamespace(dialog_key=lambda _wire: control.key,
        invite_for_call=lambda _wire: object(), async_send_bye=send_bye)
    prepared = control_module.PreparedLegRetirement(control)
    prepared.commit()
    return calls, session, prepared, retiring, retained, sent


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_failed_uas_bye_closes_exact_leg_and_drains_its_watcher(failure):
    calls, session, prepared, retiring, retained, sent = retirement_with_failing_bye(failure("BYE failed"))
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def watch():
        try:
            entered.set()
            await asyncio.Future()
        finally:
            draining.set()
            await release.wait()

    watcher = session.create_task(watch(), name=f"client_watcher:{retiring.leg_id}")
    await entered.wait()
    prepared._watcher = calls.cancel_task(session.call_id, f"client_watcher:{retiring.leg_id}")
    await draining.wait()
    closing = asyncio.create_task(prepared.close())
    try:
        await asyncio.wait_for(retiring.media.closed.wait(), 1)
        await asyncio.sleep(0)
        assert not closing.done(), "Retirement must join its already-cancelled watcher"
        assert retiring.closed and retiring.media.quiesced and retiring.media.socket.fileno() == -1
        assert sent == [retiring.leg_id]
        assert session.live and session.legs[retained.leg_id] is retained
        assert not retained.closed and retained.media.socket.fileno() >= 0
        release.set()
        with pytest.raises(failure, match="BYE failed" if failure is RuntimeError else None):
            await closing
        assert watcher.done()
        assert not any(resource.value is prepared for resource in session.resources)
        with pytest.raises(failure):
            await prepared.close()
        assert retiring.media.closes == 1 and sent == [retiring.leg_id]
    finally:
        release.set()
        await asyncio.gather(closing, watcher, return_exceptions=True)
        await calls.shutdown()


async def test_failed_uas_retirement_still_runs_every_post_refer_cleanup():
    calls, session, prepared, retiring, retained, sent = retirement_with_failing_bye(RuntimeError("BYE failed"))
    transaction = asyncio.get_running_loop().create_future()
    prepared.control.transaction = transaction
    callbacks = []

    async def first():
        callbacks.append("first")
        raise RuntimeError("first callback failed")

    async def second():
        callbacks.append("second")

    prepared.after_refer(first)
    prepared.after_refer(second)
    assert not sent and not retiring.closed
    transaction.set_result(None)
    await asyncio.sleep(0)
    task = next(task for name, task in session.named_tasks.items() if name.startswith("sip-leg-retirement:"))
    try:
        with pytest.raises(RuntimeError, match="BYE failed"):
            await task
        assert callbacks == ["first", "second"] and prepared._callbacks == []
        assert retiring.closed and retiring.media.socket.fileno() == -1
        assert not retained.closed and session.live
    finally:
        await calls.shutdown()


@pytest.mark.parametrize("server_kind", ["udp", "trunk"])
async def test_public_id_targets_current_sip_participant_not_retired_root_or_browser(server_kind):
    calls = runtime_module.SipEndpointRuntime(allow_dark_sessions=True)
    session = calls.upsert("original", state="in_call", owner="bridge")
    calls.add_leg(session.call_id, "replacement-wire", role="caller", state="in_call")
    calls.add_leg(session.call_id, "browser:account", role="ha_softphone", state="in_call")
    calls.observe_leg(session.call_id, "browser:account", role="caller", state="in_call")
    session.retired_signaling_ids = frozenset({session.call_id})
    sent = []

    async def send(wire_id, digit, *, duration_ms):
        sent.append((wire_id, digit, duration_ms))
        return True

    # Both network dialogs still exist while final REFER NOTIFY is pending.
    server = SimpleNamespace(remote_uri_for_call=lambda wire:
        f"sip:{wire}@example.test" if wire in {session.call_id, "replacement-wire"} else "")
    if server_kind == "udp":
        server.async_send_dtmf_info = send
        calls.adopt_component("udp_listener", server)
    else:
        server.send_dtmf_info = send
        calls.adopt_component("trunk:provider", SimpleNamespace(inbound_endpoint=server))
    runtime = SimpleNamespace(sip=calls, trunk_configs={"provider": {}}, trunk_config={})
    try:
        assert control_module.inbound_sip_dialog(runtime, session.call_id) == (
            server, "replacement-wire", "sip:replacement-wire@example.test")
        assert await control_module.send_inbound_dtmf(runtime, session.call_id, "5", duration_ms=80)
        assert sent == [("replacement-wire", "5", 80)]
        calls.add_leg(session.call_id, "second-uas", role="caller", state="in_call")
        assert control_module.inbound_sip_dialog(runtime, session.call_id) == (None, "", "")
        await calls.close_leg(session.call_id, "second-uas", reason="test_done")
        await calls.close_leg(session.call_id, "replacement-wire", reason="test_done")
        assert control_module.inbound_sip_dialog(runtime, session.call_id) == (None, "", "")
        assert not await control_module.send_inbound_dtmf(runtime, session.call_id, "6", duration_ms=80)
        assert sent == [("replacement-wire", "5", 80)]
    finally:
        await calls.shutdown()
