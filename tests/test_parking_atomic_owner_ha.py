"""Publication and activation faults preserve the native SIP conversation."""

import asyncio

import pytest

from custom_components.voip_stack.ha.composition import parking
from custom_components.voip_stack.pbx import park as parking_owner
from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
from custom_components.voip_stack.ha.configuration.store import config_entry
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_voicemail_ha import custom_integrations as custom_integrations


pytestmark = pytest.mark.ha


async def _wait(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.01)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("parker", ["transfer_a", "transfer_b"])
@pytest.mark.parametrize("failure", ["attach_relay", "application", "activate", "flush"])
async def test_failed_parking_preserves_native_dialog_and_exact_media(
        registered_phones, trunks, monkeypatch, parker, failure):
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    caller, target, _picker = registered_phones
    await asyncio.to_thread(caller.dial, "transfer_b")
    await _wait(lambda: any(item.state == "in_call" for item in runtime.calls.sessions.values()))
    original = next(iter(runtime.calls.sessions.values()))
    control = original.control
    relay = runtime.calls.resource_for(original.call_id, "relay")
    destination_id = runtime.calls.bridge_link_for(original.call_id)
    legs = dict(original.legs)
    claims = dict(original.endpoint_claims)
    media = (relay.left_media, relay.right_media)
    identities = tuple((leg, leg.receiver, leg.encoder, leg.sender, leg.attachment,
        leg.stream.rtp_transport, leg.stream.rtcp_transport,
        leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno()) for leg in media)
    pool = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)
    destination = original.legs[destination_id]
    destination_driver = destination.driver
    watcher = destination_driver.lifetime_task
    assert watcher is not None and watcher in original.tasks and not watcher.done()
    await _wait(lambda: relay.left_tx_packets >= 10 and relay.right_tx_packets >= 10)

    def fail(*_args, **_kwargs):
        raise RuntimeError("injected parking owner failure")

    with monkeypatch.context() as scoped:
        if failure == "attach_relay":
            scoped.setattr(runtime.calls, "attach_relay", fail)
        elif failure == "application":
            publish = parking_owner.commit_parking
            def failing_publish(*args, **kwargs):
                publish(*args, **kwargs)
                fail()
            scoped.setattr(parking_owner, "commit_parking", failing_publish)
        elif failure == "activate":
            activate = LocalCallMedia.activate
            def failing_activate(self):
                activate(self)
                fail()
            scoped.setattr(LocalCallMedia, "activate", failing_activate)
        else:
            flush = MediaConnection.flush
            def failing_flush(self):
                flush(self)
                fail()
            scoped.setattr(MediaConnection, "flush", failing_flush)
        with pytest.raises(RuntimeError, match="injected parking owner failure"):
            await parking.park_call(runtime.hass, original, parker)

    assert set(runtime.calls.sessions) == {original.call_id}
    assert original.live and original.owner == "bridge" and original.state == "in_call"
    assert original.control is control and original.committed_state.owner == "bridge"
    assert original.legs == legs and original.endpoint_claims == claims
    assert runtime.calls.bridge_link_for(original.call_id) == destination_id
    assert runtime.calls.resource_for(original.call_id, "relay") is relay
    assert not relay._stop_requested
    assert original.legs[destination_id] is destination and destination.driver is destination_driver
    assert destination_driver.lifetime_task is watcher and watcher in original.tasks and not watcher.done()
    assert not parking.get_parking_lot(runtime.hass).calls
    assert runtime.runtime.rtp_port_pool.snapshot().used_ports == pool
    for leg, receiver, encoder, sender, attachment, transport, rtcp, fd, control_fd in identities:
        assert (leg.receiver, leg.encoder, leg.sender) == (receiver, encoder, sender)
        assert leg.attachment is attachment and attachment.current
        assert (leg.stream.rtp_transport, leg.stream.rtcp_transport) == (transport, rtcp)
        assert (leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno()) == (fd, control_fd)
    left, right = relay.left_tx_packets, relay.right_tx_packets
    await _wait(lambda: relay.left_tx_packets >= left + 10 and relay.right_tx_packets >= right + 10)
    assert caller.read().count("Call established") == target.read().count("Call established") == 1
    await asyncio.to_thread(caller.hangup)
    await _wait(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
