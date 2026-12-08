"""Retirement drains permanent leg owners even when SIP signaling fails."""

import asyncio
import socket
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.permanent_media_support import attach_runtime
from tests.support.module_loader import load_voip_stack_module


sip_runtime = load_voip_stack_module("ha.sip.signaling")
runtime_module = load_voip_stack_module('pbx.runtime.registry')
RuntimeServices = load_voip_stack_module('ha.runtime.services').RuntimeServices
DialogKey = load_voip_stack_module("core.sip_dialog").DialogKey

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

    async def close(self, _reason=""):
        self.closes += 1
        self.socket.close()
        self.closed.set()


def retirement_with_failing_bye(error, *, refer=None):
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    session = calls.upsert("original", state="in_call", owner="bridge")
    retiring = calls.add_leg(session.call_id, "retiring-wire", kind=LegKind.SIP, role="callee", state="in_call")
    retained = calls.add_leg(session.call_id, "retained-wire", kind=LegKind.SIP, role="caller", state="in_call")
    calls.attach_leg_media(session.call_id, retiring.leg_id, "audio", OwnedTransport())
    calls.attach_leg_media(session.call_id, retained.leg_id, "audio", OwnedTransport())
    sent = []

    async def send_bye(wire_id):
        sent.append(wire_id)
        raise error

    hass = SimpleNamespace()
    runtime = attach_runtime(hass, calls)
    key = DialogKey(retiring.leg_id, "local-tag", "remote-tag")
    invite = SimpleNamespace(call_id=retiring.leg_id)
    listener = SimpleNamespace(
        dialog_key=lambda wire: key if wire == key.call_id else None,
        invite_for_call=lambda wire: invite if wire == key.call_id else None,
        refer_operation_for=lambda wire: refer if wire == key.call_id else None,
        async_send_bye=send_bye,
    )
    runtime.services.adopt("udp_listener", listener)
    from custom_components.voip_stack.ha.composition.driver_composition import compose_sip_leg_ports
    from custom_components.voip_stack.drivers.sip.sip_participation_driver import SipLegDriver

    driver = SipLegDriver(
        compose_sip_leg_ports(hass), calls, session, retiring,
        local_ip=lambda: "127.0.0.1", incoming_invite=listener.invite_for_call,
    )
    retiring.bind_driver(driver)
    prepared = driver.prepare_retirement()
    prepared.commit()
    return calls, session, prepared, retiring, retained, sent


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_failed_uas_bye_closes_exact_leg_and_drains_its_watcher(failure):
    calls, session, prepared, retiring, retained, sent = retirement_with_failing_bye(failure("BYE failed"))
    retiring_transport, retained_transport = retiring.media.audio, retained.media.audio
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
        async with asyncio.timeout(1):
            await retiring_transport.closed.wait()
            while not retiring.closed:
                await asyncio.sleep(0)
        assert not closing.done(), "Retirement must join its already-cancelled watcher"
        assert retiring.closed and retiring.media.closed
        assert retiring_transport.quiesced and retiring_transport.socket.fileno() == -1
        assert sent == [retiring.leg_id]
        assert session.live and session.legs[retained.leg_id] is retained
        assert not retained.closed and not retained.media.closed and retained_transport.socket.fileno() >= 0
        release.set()
        with pytest.raises(failure, match="BYE failed" if failure is RuntimeError else None):
            await closing
        assert watcher.done()
        assert not any(resource.value is prepared for resource in session.resources)
        with pytest.raises(failure):
            await prepared.close()
        assert retiring_transport.closes == 1 and sent == [retiring.leg_id]
    finally:
        release.set()
        await asyncio.gather(closing, watcher, return_exceptions=True)
        await calls.shutdown()


async def test_failed_uas_retirement_still_runs_every_post_refer_cleanup():
    transaction = asyncio.get_running_loop().create_future()
    calls, session, prepared, retiring, retained, sent = retirement_with_failing_bye(
        RuntimeError("BYE failed"), refer=transaction)
    assert prepared.control.transaction is transaction
    callbacks = []

    async def first():
        callbacks.append("first")
        raise RuntimeError("first callback failed")

    async def second():
        callbacks.append("second")

    prepared.retire(after=first)
    prepared.retire(after=first)
    prepared.retire(after=second)
    assert not sent and not retiring.closed
    transaction.set_result(None)
    await asyncio.sleep(0)
    task = next(task for task in session.cleanup_tasks
        if task.get_name().startswith("sip-leg-retirement:"))
    try:
        with pytest.raises(RuntimeError, match="BYE failed") as failure:
            await task
        assert isinstance(failure.value.__cause__, BaseExceptionGroup)
        assert [str(error) for error in failure.value.__cause__.exceptions] == ["first callback failed"]
        assert callbacks == ["first", "second"] and not prepared._actions.pending
        assert retiring.closed and retiring.media.closed and retiring.media.audio.socket.fileno() == -1
        assert not retained.closed and session.live
    finally:
        await calls.shutdown()


@pytest.mark.parametrize("server_kind", ["udp", "trunk"])
async def test_public_id_targets_current_sip_participant_not_retired_root_or_browser(server_kind):
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    session = calls.upsert("original", state="in_call", owner="bridge")
    calls.add_leg(session.call_id, "replacement-wire", kind=LegKind.SIP, role="caller", state="in_call")
    calls.add_leg(session.call_id, "browser:account", kind=LegKind.BROWSER, role='browser_phone', state="in_call")
    calls.observe_leg(session.call_id, session.legs["browser:account"], role="caller", state="in_call")
    session.retired_signaling_ids = frozenset({session.call_id})
    sent = []

    async def send(wire_id, digit, *, duration_ms):
        sent.append((wire_id, digit, duration_ms))
        return True

    # Both network dialogs still exist while final REFER NOTIFY is pending.
    server = SimpleNamespace(remote_uri_for_call=lambda wire:
        f"sip:{wire}@example.test" if wire in {session.call_id, "replacement-wire"} else "")
    services = RuntimeServices()
    server.send_dtmf_info = send
    if server_kind == "udp":
        services.adopt("udp_listener", server)
    else:
        services.adopt("trunk:provider", SimpleNamespace(inbound_endpoint=server))
    runtime = SimpleNamespace(sip=calls, services=services, trunk_configs={"provider": {}}, trunk_config={})
    try:
        assert sip_runtime.inbound_sip_dialog(runtime, session.call_id) == (
            server, "replacement-wire", "sip:replacement-wire@example.test")
        assert await sip_runtime.send_inbound_dtmf(runtime, session.call_id, "5", duration_ms=80)
        assert sent == [("replacement-wire", "5", 80)]
        calls.add_leg(session.call_id, "second-uas", kind=LegKind.SIP, role="caller", state="in_call")
        assert sip_runtime.inbound_sip_dialog(runtime, session.call_id) == (None, "", "")
        await calls.close_leg(session.call_id, "second-uas", reason="test_done")
        await calls.close_leg(session.call_id, "replacement-wire", reason="test_done")
        assert sip_runtime.inbound_sip_dialog(runtime, session.call_id) == (None, "", "")
        assert not await sip_runtime.send_inbound_dtmf(runtime, session.call_id, "6", duration_ms=80)
        assert sent == [("replacement-wire", "5", 80)]
    finally:
        await calls.shutdown()
