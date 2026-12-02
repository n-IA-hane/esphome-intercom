"""Slots share the call session's cleanup and arbitrate pickup atomically."""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.parking_lot import ParkingLot, ParkingError
from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
from custom_components.voip_stack.endpoint_session import TerminationIntent
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_voicemail_ha import custom_integrations as custom_integrations
from .test_retained_browser_video_handoff_ha import attach_recipient_audio

from .support.ha_frontend import prepare_frontend_dependency


pytestmark = pytest.mark.ha


async def pickup_with_ready_audio(runtime, endpoint, call_id, request, tasks, *, client_id):
    """Run the public request while its selected WS supplies actual READY."""
    from aiohttp import WSMsgType
    from custom_components.voip_stack import audio_ws_view
    pending = asyncio.create_task(request)
    tasks.append(pending)
    async with asyncio.timeout(3):
        while not pending.done() and not (
                audio_ws_view._active_softphone_media_session(runtime.hass, endpoint.endpoint_id) is not None
                and runtime.calls.resource_for(call_id, "browser_playback") is not None):
            await asyncio.sleep(.005)
    if pending.done():
        await pending
        pytest.fail("Pickup completed before browser audio readiness")
    state = SimpleNamespace(lab=runtime, call_id=call_id, tasks=tasks)
    audio, browser = await attach_recipient_audio(state, endpoint, ready=False, client_id=client_id)
    assert not pending.done(), "The welcome contract alone is not playback readiness"
    browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT, data='{"type":"audio_ready"}'))
    await asyncio.wait_for(pending, 3)
    return audio, browser


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("hangup_side", [0, 1])
async def test_real_sip_parking_pickup_keeps_audio_and_releases_resources(registered_phones, trunks, tmp_path, hangup_side):
    import math
    import struct
    import wave
    from custom_components.voip_stack.store import config_entry
    from custom_components.voip_stack.parking import get_parking_lot

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    caller, picker, _other = registered_phones
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)
    await asyncio.to_thread(caller.dial, "700")
    lot = get_parking_lot(runtime.hass)
    assert list(lot.calls) == ["701"]
    parked = lot.calls["701"]
    source_id = parked.session.call_id
    media = runtime.calls.resource_for(source_id, "relay")
    source_transport = media.transport
    await asyncio.to_thread(picker.dial, "701")
    await wait_for(lambda: not lot.calls)
    relay = runtime.calls.resource_for(source_id, "relay")
    assert relay.left_transport is source_transport
    assert len(runtime.calls.sessions) == 1
    assert runtime.runtime.rtp_port_pool['used'] == {relay.left_port, relay.right_port}
    await wait_for(lambda: relay.left_tx_packets >= 50 and relay.right_tx_packets >= 50)
    if hangup_side == 1:
        left_contract = relay.left
        await asyncio.to_thread(picker.command, "/hold")
        await wait_for(lambda: not relay.right.can_receive)
        assert relay.left is left_contract
        await asyncio.to_thread(picker.command, "/resume")
        await wait_for(lambda: relay.right.can_receive)
        left_count, right_count = relay.left_tx_packets, relay.right_tx_packets
        await wait_for(lambda: relay.left_tx_packets >= left_count + 50 and relay.right_tx_packets >= right_count + 50)
    await asyncio.to_thread(registered_phones[hangup_side].hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool['used']
    for peer in registered_phones:
        await asyncio.to_thread(peer.close)
    for name, expected in (("transfer_a", 550), ("transfer_b", 450)):
        found = False
        for path in (tmp_path/name).glob('*-dec.wav'):
            with wave.open(str(path),'rb') as recording:
                rate=recording.getframerate()
                samples=struct.unpack(f'<{recording.getnframes()}h',recording.readframes(recording.getnframes()))[-1600:]
            if len(samples)<800:
                continue
            energies={frequency: abs(sum(value*complex(math.cos(2*math.pi*frequency*index/rate),math.sin(2*math.pi*frequency*index/rate)) for index,value in enumerate(samples))) for frequency in (450,550)}
            found |= energies[expected] > energies[1000-expected]*5 and energies[expected]>10000
        assert found, f'{name} did not receive the opposite phone audio after pickup'


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{}, {"manual": "transfer_c"}], indirect=True)
async def test_parking_timeout_uses_existing_return_route(registered_phones, trunks, request):
    from custom_components.voip_stack.store import config_entry
    from custom_components.voip_stack.parking import get_parking_lot

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {
        "enabled": True, "timeout": 1, "return_timeout": 1,
        "return_destination": "transfer_c",
    }})
    caller, _picker, destination = registered_phones
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)
    await asyncio.to_thread(caller.dial, "700")
    lot = get_parking_lot(runtime.hass)
    await wait_for(lambda: "Incoming call" in destination.read() or "Call established" in destination.read())
    await wait_for(lambda: not lot.calls)
    if "manual" in request.node.callspec.params["registered_phones"]:
        await wait_for(lambda: not runtime.calls.sessions)
        assert "Call established" not in destination.read()
    else:
        await asyncio.to_thread(destination.wait_for, "Call established", 3)
        await wait_for(lambda: any(s.owner == "bridge" and s.state == "in_call" for s in runtime.calls.sessions.values()))
        session = next(iter(runtime.calls.sessions.values()))
        relay = runtime.calls.resource_for(session.call_id, "relay")
        await wait_for(lambda: relay.left_tx_packets >= 20 and relay.right_tx_packets >= 20)
        assert runtime.calls.resource_for(session.call_id, "parking") is None
        # Returning a call must retire the old application so another park
        # acquires a fresh slot and controller on the same live dialog.
        await asyncio.to_thread(destination.command,
            f'/transfer sip:700@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
        await wait_for(lambda: "701" in lot.calls)
        assert lot.calls["701"].session is session
        assert runtime.calls.resource_for(session.call_id, "parking") is not None
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not lot.calls
    assert not runtime.runtime.rtp_port_pool['used']


async def test_slot_contention_rollback_cleanup_and_reuse():
    owner = SipEndpointRuntime()
    owner.activate()
    lot = ParkingLot(("701",))
    first = owner.upsert("first", state="in_call", owner="parking")
    second = owner.upsert("second", state="in_call", owner="parking")
    slot = lot.reserve(first)
    assert lot.reserve(first) is slot
    with pytest.raises(ParkingError, match="full"):
        lot.reserve(second)
    claim = lot.claim("701", "pickup-a")
    with pytest.raises(ParkingError, match="already"):
        lot.claim("701", "pickup-b")
    claim.rollback()
    successor = lot.claim("701", "pickup-b")
    claim.rollback()
    assert successor.current
    successor.commit()
    replacement = lot.reserve(second)
    await first.terminate(TerminationIntent.from_external("remote_hangup"))
    assert lot.calls["701"] is replacement
    with pytest.raises(ParkingError):
        successor.commit()
    await lot.close()
    assert not lot.calls
    await owner.shutdown()


async def test_timeout_and_pickup_cannot_both_control_the_call():
    owner = SipEndpointRuntime()
    owner.activate()
    session = owner.upsert("call", state="in_call", owner="parking")
    lot = ParkingLot(("701",))
    parked = lot.reserve(session)
    expired = asyncio.Event()
    release = asyncio.Event()
    async def on_return(claim):
        expired.set()
        await release.wait()
        claim.commit()
    lot.arm_return(parked, 0.01, on_return)
    await asyncio.wait_for(expired.wait(), 1)
    with pytest.raises(ParkingError, match="already"):
        lot.claim("701", "late-pickup")
    release.set()
    await parked.timer
    assert not lot.calls
    assert session.live
    await owner.shutdown()


async def test_remote_hangup_revokes_pending_pickup_and_owned_timer():
    owner = SipEndpointRuntime()
    owner.activate()
    session = owner.upsert("call", state="in_call", owner="parking")
    lot = ParkingLot(("701",))
    parked = lot.reserve(session)
    async def unexpected(_claim):
        pytest.fail("A terminated call returned from parking")
    lot.arm_return(parked, 60, unexpected)
    claim = lot.claim("701", "pickup")
    await session.terminate(TerminationIntent.from_external("remote_hangup"))
    assert not lot.calls and parked.timer.done()
    with pytest.raises(ParkingError):
        claim.commit()
    claim.rollback()
    await owner.shutdown()


async def test_failed_pickup_after_deadline_still_returns_the_parked_call():
    owner = SipEndpointRuntime()
    owner.activate()
    session = owner.upsert("call", state="in_call", owner="parking")
    lot = ParkingLot(("701",))
    parked = lot.reserve(session)
    returned = asyncio.Event()
    async def on_return(claim):
        claim.commit()
        returned.set()
    lot.arm_return(parked, 0.01, on_return)
    claim = lot.claim("701", "pickup")
    await asyncio.sleep(0.02)
    assert not returned.is_set() and claim.current
    claim.rollback()
    await asyncio.wait_for(returned.wait(), 1)
    await parked.timer
    assert not lot.calls
    await owner.shutdown()


@pytest.mark.parametrize("hangup_side", ["caller", "pickup"])
async def test_joined_inbound_dialog_uses_parent_cleanup(monkeypatch, hangup_side):
    from custom_components.voip_stack import endpoint_termination
    from custom_components.voip_stack.endpoint_session import SipTerminationDisposition

    owner = SipEndpointRuntime()
    owner.activate()
    dialogs = {"caller", "pickup"}
    signaled = []
    async def bye(identity):
        if identity not in dialogs:
            return False
        dialogs.remove(identity)
        signaled.append(identity)
        return True
    server = SimpleNamespace(dialog_key=lambda identity: identity if identity in dialogs else None,
                             async_send_bye=bye)
    async def signal(current, intent):
        if intent.sip_disposition != SipTerminationDisposition.NONE:
            await bye(current)
    owner.bind_termination_signaler(signal)
    session = owner.upsert("caller", state="in_call", owner="bridge")
    leg = owner.attach_inbound_dialog("caller", "pickup", server, endpoint_id="desk",
                                     expected_generation=session.generation)
    assert owner.resolve_session_id("pickup") == "caller"
    assert not session.named_tasks and leg.dialog is None
    assert len(owner.sessions) == 1
    monkeypatch.setattr(endpoint_termination, "call_registry", lambda _h: owner)
    monkeypatch.setattr(endpoint_termination, "call_runtime_artifacts", lambda _h: owner)
    dialogs.remove(hangup_side)  # The native listener has accepted the remote BYE.
    await endpoint_termination.EndpointTerminationHandler(None).handle(hangup_side)
    assert not dialogs and not owner.sessions and not owner.leg_index
    assert signaled == ["pickup" if hangup_side == "caller" else "caller"]
    await owner.shutdown()


async def test_retired_inbound_leg_cannot_terminate_surviving_call(monkeypatch):
    from custom_components.voip_stack import endpoint_termination
    from custom_components.voip_stack.endpoint_session import LegPhase

    owner = SipEndpointRuntime()
    owner.activate()
    session = owner.upsert("caller", state="in_call", owner="bridge")
    async def bye(_identity):
        return True
    server = SimpleNamespace(dialog_key=lambda identity: identity, async_send_bye=bye)
    leg = owner.attach_inbound_dialog("caller", "retired", server, endpoint_id="desk",
                                     expected_generation=session.generation)
    leg.phase = LegPhase.CLOSING
    monkeypatch.setattr(endpoint_termination, "call_registry", lambda _h: owner)
    monkeypatch.setattr(endpoint_termination, "call_runtime_artifacts", lambda _h: owner)
    await endpoint_termination.EndpointTerminationHandler(None).handle("retired")
    assert session.live and owner.sessions["caller"] is session
    await owner.shutdown()


async def test_inbound_dialog_rejects_unknown_stale_and_already_owned_identity():
    owner = SipEndpointRuntime()
    owner.activate()
    session = owner.upsert("caller", state="in_call", owner="bridge")
    async def bye(_identity):
        return True
    server = SimpleNamespace(dialog_key=lambda identity: identity if identity == "pickup" else None,
                             async_send_bye=bye)
    with pytest.raises(RuntimeError):
        owner.attach_inbound_dialog("caller", "pickup", server, endpoint_id="desk",
                                    expected_generation=session.generation + 1)
    with pytest.raises(ValueError):
        owner.attach_inbound_dialog("caller", "unknown", server, endpoint_id="desk",
                                    expected_generation=session.generation)
    assert not session.legs and not owner.leg_index
    owner.attach_inbound_dialog("caller", "pickup", server, endpoint_id="desk",
                                expected_generation=session.generation)
    other = owner.upsert("other", state="in_call", owner="bridge")
    with pytest.raises(ValueError):
        owner.attach_inbound_dialog("other", "pickup", server, endpoint_id="other-desk",
                                    expected_generation=other.generation)
    assert not other.legs and owner.resolve_session_id("pickup") == "caller"
    await owner.shutdown()


@pytest.mark.parametrize('conflict',[False,True])
async def test_parking_configuration_validates_public_routes(lab, custom_integrations, conflict):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.store import config_entry
    from custom_components.voip_stack.phonebook_services import _validate_contact_namespace
    from custom_components.voip_stack.roster import RosterEntry

    entry=config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry,data={})
    if conflict:
        lab.hass.config_entries.async_add_subentry(entry,ConfigSubentry(subentry_type='contact',title='701',unique_id='existing-slot',data={'id':'existing-slot','name':'701','number':'12345'}))
    lab.hass.config.components.update({'assist_pipeline','ffmpeg','http','lovelace','media_source','network'})
    prepare_frontend_dependency(lab.hass)
    form=await lab.hass.config_entries.flow.async_init('voip_stack',context={'source':'reconfigure','entry_id':entry.entry_id})
    form=await lab.hass.config_entries.flow.async_configure(form['flow_id'],{'next_step_id':'parking'})
    assert form['step_id']=='parking'
    data=form['data_schema']({})
    result=await lab.hass.config_entries.flow.async_configure(form['flow_id'],data)
    if conflict:
        assert result['errors']=={'base':'parking_route_conflict'}
        assert not entry.data.get('parking')
    else:
        assert result['type']=='abort'
        assert 'enabled' not in entry.data['parking'] and entry.data['parking']['slots'][0]=='701'
        with pytest.raises(ValueError,match='conflicts'):
            _validate_contact_namespace(lab.hass,[RosterEntry('future-conflict',name='701')])


@pytest.mark.parametrize('trunks',[True],indirect=True)
@pytest.mark.parametrize('retained_outgoing',[False,True])
async def test_browser_pickup_uses_existing_call_and_actual_rtp(registered_phones,trunks,monkeypatch,tmp_path,retained_outgoing):
    import math
    import struct
    import wave
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from aiohttp import WSMsgType
    from custom_components.voip_stack.store import config_entry
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint,EndpointKind
    from custom_components.voip_stack import softphone_originate,audio_ws_view as audio_ws_view,audio_ws
    from custom_components.voip_stack.roster import RosterEntry

    runtime=trunks
    entry=config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry,data={**entry.data,'parking':{**entry.data["parking"], 'enabled':True}})
    endpoint=PhoneEndpoint(endpoint_id='browser-pickup', username='browser-pickup',name='Pickup Browser',device_id='pickup-device',kind=EndpointKind.BROWSER,
                           availability='available',capabilities=frozenset({'audio','dtmf'}))
    runtime.runtime.endpoints.register(endpoint)
    runtime.roster.append(RosterEntry(endpoint.username,name=endpoint.name,metadata={'local_ha':True,'endpoint_id':endpoint.endpoint_id}))
    runtime.runtime.directory.replace(runtime.roster)
    monkeypatch.setattr(softphone_originate,'_ha_advertise_host',AsyncMock(return_value='127.0.0.1'))
    monkeypatch.setattr(softphone_originate,'_resolve_target_device',AsyncMock(return_value=None))
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)
    if retained_outgoing:
        await asyncio.to_thread(registered_phones[0].dial,'transfer_b')
        await wait_for(lambda:any(s.state=='in_call' for s in runtime.calls.sessions.values()))
        await asyncio.to_thread(registered_phones[0].command,f'/transfer sip:700@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
        await wait_for(lambda:'701' in get_parking_lot(runtime.hass).calls)
        await wait_for(lambda:not runtime.runtime.endpoints.get('transfer_a').active_call_id)
    else:
        await asyncio.to_thread(registered_phones[0].dial,'700')
    lot=get_parking_lot(runtime.hass)
    source_id=lot.calls['701'].session.call_id
    clients_before=set(runtime.calls.sip_clients_snapshot())
    tasks = []
    session, browser = await pickup_with_ready_audio(runtime, endpoint, source_id,
        runtime.hass.services.async_call('voip_stack', 'call', {
            'device_id': endpoint.device_id, 'destination': '701',
            'media_client_id': 'parking-browser-media-owner',
        }, blocking=True), tasks, client_id='parking-browser-media-owner')
    task = tasks[-1]
    assert not lot.calls and len(runtime.calls.sessions) == 1
    assert runtime.runtime.endpoints.get(endpoint.endpoint_id).active_call_id == source_id
    assert set(runtime.calls.sip_clients_snapshot()) == clients_before
    assert session.call_id == source_id
    source_audio = session.audio_leg
    source_identity = (source_audio, source_audio.receiver, source_audio.encoder, source_audio.sender,
        source_audio.stream.rtp_transport, source_audio.stream.rtcp_transport, source_audio.stream.lease)
    initial_revision = source_audio.media_generation
    try:
        await asyncio.wait_for(browser.ready.wait(),2)
        pcm=audio_ws.decode_audio_frame(await asyncio.wait_for(browser.audio.get(),2))
        samples=struct.unpack(f'<{len(pcm)//2}h',pcm)
        assert max(abs(value) for value in samples)>500
        if retained_outgoing:
            await asyncio.to_thread(registered_phones[1].command,'/hold')
            try:
                await wait_for(lambda: session.local_audio_direction == 'recvonly')
            except TimeoutError:
                retained_client = runtime.calls.sip_client_for(source_id)
                pytest.fail(f"Hold not applied: browser={session.local_audio_direction}, "
                    f"audio={source_audio.contract.local_audio_direction}, "
                    f"dialog={getattr(retained_client.dialog, 'local_audio_direction', None) if retained_client else None}")
            await asyncio.to_thread(registered_phones[1].command,'/resume')
            await wait_for(lambda:session.local_audio_direction=='sendrecv')
            assert source_audio.media_generation >= initial_revision + 2
            assert (source_audio, source_audio.sender, source_audio.stream.rtp_transport,
                source_audio.stream.rtcp_transport, source_audio.stream.lease) == (
                source_identity[0], *source_identity[3:])
            # The peer authored two accepted SDP revisions. Record their
            # codec inventory before testing the rejected public park below;
            # its generation failure must not change any current object.
            source_identity = (source_audio, source_audio.receiver, source_audio.encoder, source_audio.sender,
                source_audio.stream.rtp_transport, source_audio.stream.rtcp_transport, source_audio.stream.lease)
        from custom_components.voip_stack.core.audio_format import parse_audio_format_token
        control = next(value for value in reversed(browser.json) if "tx_format" in value)
        fmt = parse_audio_format_token(control["tx_format"])
        for frame_index in range(60):
            frame = struct.pack(f'<{fmt.nominal_frame_samples}h', *(int(8000 * math.sin(
                2 * math.pi * 650 * (i + frame_index * fmt.nominal_frame_samples) / fmt.sample_rate))
                for i in range(fmt.nominal_frame_samples)))
            await browser.messages.put(SimpleNamespace(type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(frame)))
            await asyncio.sleep(fmt.frame_ms / 1000)
        from homeassistant.exceptions import ServiceValidationError
        original_owner = runtime.calls.get_session(source_id)
        with pytest.raises(ServiceValidationError, match="generation"):
            await runtime.hass.services.async_call('voip_stack', 'park',
                {'device_id': endpoint.device_id,
                 'expected_generation': original_owner.generation + 1}, blocking=True)
        assert not lot.calls and session.audio_leg is source_audio
        assert (source_audio, source_audio.receiver, source_audio.encoder, source_audio.sender,
            source_audio.stream.rtp_transport, source_audio.stream.rtcp_transport, source_audio.stream.lease) == source_identity
        assert not source_audio.stream.lease.released
        response = await runtime.hass.services.async_call('voip_stack', 'park',
            {'device_id': endpoint.device_id}, blocking=True, return_response=True)
        assert response['call_id'] == source_id and response['slot'] == '701'
        application = runtime.calls.resource_for(source_id, 'parking')
        await asyncio.wait_for(task,2)
        assert browser.closed
        assert lot.calls['701'].session.call_id == source_id
        assert endpoint.endpoint_id not in lot.calls['701'].session.endpoint_claims
        assert application.media.transport is not None
        # A real SIP phone retrieves the same caller after browser parking.
        await asyncio.to_thread(registered_phones[2].dial, '701')
        await wait_for(lambda:not lot.calls)
        relay=runtime.calls.resource_for(source_id,'relay')
        await wait_for(lambda:relay.left_tx_packets >= 30 and relay.right_tx_packets >= 30)
        await asyncio.to_thread(registered_phones[2].hangup)
        await wait_for(lambda:not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool['used']
        for peer in registered_phones:
            await asyncio.to_thread(peer.close)
        heard=False
        for path in (tmp_path/('transfer_b' if retained_outgoing else 'transfer_a')).glob('*-dec.wav'):
            with wave.open(str(path),'rb') as recording:
                rate=recording.getframerate()
                values=struct.unpack(f'<{recording.getnframes()}h',recording.readframes(recording.getnframes()))
            if len(values)<800:
                continue
            power={frequency:max(abs(sum(value*complex(math.cos(2*math.pi*frequency*i/rate),math.sin(2*math.pi*frequency*i/rate)) for i,value in enumerate(values[start:start+800]))) for start in range(0,len(values)-799,400)) for frequency in (450,650)}
            heard |= power[650]>power[450]*5 and power[650]>10000
        assert heard, 'The SIP caller did not receive browser PCM after pickup'
    finally:
        browser.force_close()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize('trunks',[True],indirect=True)
@pytest.mark.parametrize('via_service', [False, True])
async def test_sip_refer_parks_established_caller_without_redial(registered_phones,trunks,via_service):
    from custom_components.voip_stack.store import config_entry
    from custom_components.voip_stack.parking import get_parking_lot
    runtime=trunks
    entry=config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry,data={**entry.data,'parking':{**entry.data["parking"], 'enabled':True}})
    caller,operator,picker=registered_phones
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)
    await asyncio.to_thread(caller.dial,'transfer_b')
    await wait_for(lambda: any(s.state=='in_call' for s in runtime.calls.sessions.values()))
    original=next(iter(runtime.calls.sessions.values()))
    source_id=original.call_id
    relay=runtime.calls.resource_for(source_id,'relay')
    transport=relay.left_transport
    if via_service:
        runtime.runtime.endpoints.update('transfer_b', device_id='operator-device')
        response = await runtime.hass.services.async_call('voip_stack', 'park',
            {'device_id': 'operator-device'}, blocking=True, return_response=True)
        assert response['slot'] == '701' and response['call_id'] == source_id
    else:
        await asyncio.to_thread(operator.command,f'/transfer sip:700@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
    lot=get_parking_lot(runtime.hass)
    await wait_for(lambda: '701' in lot.calls and not runtime.runtime.endpoints.get('transfer_b').active_call_id)
    assert lot.calls['701'].session is original
    assert runtime.calls.resource_for(source_id,'relay').transport is transport
    assert caller.read().count('Call established')==1
    await asyncio.to_thread(picker.dial,'701')
    await wait_for(lambda: not lot.calls)
    relay=runtime.calls.resource_for(source_id,'relay')
    await wait_for(lambda: relay.left_tx_packets>30 and relay.right_tx_packets>30)
    # The pickup leg is now a native incoming dialog. It can park the same
    # caller again without creating a new source call or leaking another pair.
    await asyncio.to_thread(picker.command,f'/transfer sip:700@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
    await wait_for(lambda: '701' in lot.calls and not runtime.runtime.endpoints.get('transfer_c').active_call_id)
    assert lot.calls['701'].session is original
    await asyncio.to_thread(operator.dial,'701')
    await wait_for(lambda: not lot.calls)
    assert len(runtime.runtime.rtp_port_pool['used'])==2
    await asyncio.to_thread(operator.hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool['used']


@pytest.mark.parametrize('trunks',[True],indirect=True)
@pytest.mark.parametrize("via_service", [False, True])
async def test_caller_can_park_answered_outgoing_peer_and_keep_its_dialog(registered_phones,trunks,via_service):
    from custom_components.voip_stack.store import config_entry
    from custom_components.voip_stack.parking import get_parking_lot
    runtime=trunks
    entry=config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry,data={**entry.data,'parking':{**entry.data["parking"], 'enabled':True}})
    operator,remaining,picker=registered_phones
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)
    await asyncio.to_thread(operator.dial,'transfer_b')
    await wait_for(lambda: any(s.state=='in_call' for s in runtime.calls.sessions.values()))
    original=next(iter(runtime.calls.sessions.values()))
    client=runtime.calls.sip_client_for(runtime.calls.bridge_link_for(original.call_id))
    retained_leg = runtime.calls.client_leg_for(client, call_id=original.call_id)
    retained_audio = retained_leg.media.audio
    retained_identity = (retained_audio, retained_audio.contract, retained_audio.receiver,
        retained_audio.encoder, retained_audio.sender, retained_audio.stream.rtp_transport,
        retained_audio.stream.rtcp_transport, retained_audio.stream.rtp_socket.fileno(),
        retained_audio.stream.rtcp_socket.fileno(), retained_audio.stream.lease)
    transport=runtime.calls.resource_for(original.call_id,'relay').right_transport
    source_address=transport.get_extra_info('sockname')
    await asyncio.to_thread(operator.command,f'/transfer sip:700@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
    lot=get_parking_lot(runtime.hass)
    await wait_for(lambda: '701' in lot.calls and not runtime.runtime.endpoints.get('transfer_a').active_call_id)
    current=lot.calls['701'].session
    assert current is original and current.state=='in_call'
    assert set(runtime.calls.sessions) == {original.call_id}
    assert current.legs[retained_leg.leg_id] is retained_leg
    assert original.call_id in current.retired_signaling_ids
    assert (retained_audio, retained_audio.contract, retained_audio.receiver,
        retained_audio.encoder, retained_audio.sender, retained_audio.stream.rtp_transport,
        retained_audio.stream.rtcp_transport, retained_audio.stream.rtp_socket.fileno(),
        retained_audio.stream.rtcp_socket.fileno(), retained_audio.stream.lease) == retained_identity
    from custom_components.voip_stack.endpoint_termination import EndpointTerminationHandler
    await EndpointTerminationHandler(runtime.hass).handle(original.call_id, 'remote_hangup')
    assert original.live and lot.calls['701'].session is original
    assert runtime.calls.sip_client_for(client.dialog_ids.call_id) is client
    media=runtime.calls.resource_for(current.call_id,'relay')
    assert media.transport is transport and remaining.read().count('Call established')==1
    await asyncio.to_thread(remaining.command,'/hold')
    await wait_for(lambda: not media.can_send)
    await asyncio.to_thread(remaining.command,'/resume')
    await wait_for(lambda: media.can_send)
    if via_service:
        runtime.runtime.endpoints.update("transfer_c", device_id="pickup-device")
        result = await runtime.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "pickup-device", "slot": "701", "answer_timeout": 3,
        }, blocking=True, return_response=True)
        assert result["call_id"] == current.call_id
    else:
        await asyncio.to_thread(picker.dial,'701')
    await wait_for(lambda: not lot.calls)
    relay=runtime.calls.resource_for(current.call_id,'relay')
    assert relay.left_transport is transport and not transport.is_closing()
    if via_service:
        assert relay.left_transport.get_extra_info("sockname") == source_address
        assert runtime.calls.sip_client_for(client.dialog_ids.call_id) is client
    await wait_for(lambda: relay.left_tx_packets>30 and relay.right_tx_packets>30)
    await asyncio.to_thread(remaining.hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool['used']


@pytest.mark.parametrize('trunks',[True],indirect=True)
async def test_failed_pickup_handoff_keeps_original_call_and_allows_retry(registered_phones,trunks,monkeypatch):
    from custom_components.voip_stack.store import config_entry
    from custom_components.voip_stack.parking import get_parking_lot
    runtime=trunks
    entry=config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry,data={**entry.data,'parking':{**entry.data["parking"], 'enabled':True}})
    caller,first,second=registered_phones
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)
    await asyncio.to_thread(caller.dial,'700')
    lot=get_parking_lot(runtime.hass)
    parked=lot.calls['701']
    media=runtime.calls.resource_for(parked.session.call_id,'relay')
    transport=media.transport
    protocol=transport.get_protocol()
    from custom_components.voip_stack.sip_rtp_bridge import SipRtpRelay
    audio = media.audio_leg
    attachment = audio.attachment
    source_identity = (audio, audio.receiver, audio.encoder, audio.sender,
        audio.stream.rtp_transport, audio.stream.rtcp_transport, audio.stream.lease)
    source_fd = transport.get_extra_info('socket').fileno()
    ports = set(runtime.runtime.rtp_port_pool['used'])
    original_activate = SipRtpRelay.activate
    failures = []
    def fail_once(connection):
        original_activate(connection)
        if connection.left_media is audio and not failures:
            failures.append(True)
            assert audio.attachment is not attachment
            raise RuntimeError('injected RTP consumer publication failure')
    monkeypatch.setattr(SipRtpRelay, 'activate', fail_once)
    await asyncio.to_thread(first.command,'/dial 701')
    await wait_for(lambda:failures and parked.claim is None and not runtime.runtime.endpoints.get('transfer_b').active_call_id)
    assert parked.session.live and media.transport is transport and transport.get_protocol() is protocol
    assert audio.attachment is attachment and attachment.current
    assert (audio, audio.receiver, audio.encoder, audio.sender,
        audio.stream.rtp_transport, audio.stream.rtcp_transport, audio.stream.lease) == source_identity
    assert transport.get_extra_info('socket').fileno() == source_fd
    assert runtime.runtime.rtp_port_pool['used'] == ports
    assert caller.read().count('Call established')==1
    await asyncio.to_thread(second.dial,'701')
    await wait_for(lambda:not lot.calls)
    await asyncio.to_thread(second.hangup)
    await wait_for(lambda:not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool['used']


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('parker', ['local-a', 'local-b'])
@pytest.mark.parametrize('pickup_kind', ['sip', 'browser', 'return-browser'])
async def test_local_browser_parking_keeps_other_phone_for_sip_pickup(registered_phones, trunks, parker, pickup_kind, monkeypatch):
    import struct
    from aiohttp import WSMsgType
    from custom_components.voip_stack import audio_ws, audio_ws_view
    from custom_components.voip_stack.local_softphone_runtime import (
        async_setup_local_softphone_bridge, async_shutdown_local_softphone_bridge,
        start_local_softphone_call,
    )
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.store import config_entry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, 'parking': {**entry.data["parking"], 'enabled': True}})
    for name in ('local-a', 'local-b', 'local-c'):
        runtime.runtime.endpoints.register(PhoneEndpoint(endpoint_id=name, username=name, name=name,
            device_id='device-' + name, kind=EndpointKind.BROWSER,
            availability='available', capabilities=frozenset({'audio', 'dtmf'})))
    bridge = async_setup_local_softphone_bridge(runtime.hass)
    call = start_local_softphone_call(runtime.hass, 'local-a', 'local-b', caller_owner_id='owner-a')
    bridge.answer(call.call_id, 'local-b', 'owner-b')
    retained = 'local-b' if parker == 'local-a' else 'local-a'
    picker = parker if pickup_kind == 'return-browser' else 'local-c'
    from custom_components.voip_stack.local_call_media import LocalCallMedia
    from homeassistant.exceptions import ServiceValidationError
    original_start = LocalCallMedia.prepare
    async def fail_after_bind(media):
        await original_start(media)
        raise OSError("injected application startup failure")
    with monkeypatch.context() as fault:
        fault.setattr(LocalCallMedia, 'prepare', fail_after_bind)
        with pytest.raises(OSError, match="injected"):
            await runtime.hass.services.async_call('voip_stack', 'park',
                {'device_id': 'device-' + parker}, blocking=True)
    assert bridge.get_call(call.call_id).callee_state.value == 'in_call'
    assert not get_parking_lot(runtime.hass).calls
    assert not runtime.runtime.rtp_port_pool['used']
    assert runtime.calls.resource_for(call.call_id, 'softphone_media')['local_bridge']
    lease = bridge.acquire_media(call.call_id, parker, 'owner-a' if parker == 'local-a' else 'owner-b')
    async def start_while_audio_arrives(media):
        await original_start(media)
        bridge.send_audio(call.call_id, parker, lease.token, struct.pack('<480h', *([6000] * 480)))
    with monkeypatch.context() as live_audio:
        live_audio.setattr(LocalCallMedia, 'prepare', start_while_audio_arrives)
        response = await runtime.hass.services.async_call('voip_stack', 'park',
            {'device_id': 'device-' + parker}, blocking=True, return_response=True)
    with pytest.raises(ServiceValidationError, match="does not own"):
        await runtime.hass.services.async_call('voip_stack', 'park',
            {'device_id': 'device-' + parker, 'call_id': call.call_id}, blocking=True)
    assert response['call_id'] == call.call_id
    assert bridge.get_call(call.call_id) is None
    assert not runtime.runtime.endpoints.get(parker).active_call_id
    assert runtime.runtime.endpoints.get(retained).active_call_id == call.call_id
    media = audio_ws_view._active_softphone_media_session(runtime.hass, retained)
    assert media is not None
    retained_owner = runtime.calls.get_leg_media(call.call_id, f'local:{retained}')
    browser_owner = runtime.calls.get_leg_media(call.call_id, f'browser:{retained}')
    assert retained_owner is not None and browser_owner is not None
    retained_audio = retained_owner.audio
    retained_identity = (retained_audio, retained_audio.receiver, retained_audio.encoder,
        retained_audio.sender, retained_audio.stream.rtp_transport, retained_audio.stream.rtcp_transport,
        retained_audio.stream.lease)
    retained_ports = {retained_audio.local_port, browser_owner.audio.local_port}
    assert runtime.runtime.rtp_port_pool['used'] == retained_ports

    tasks = []
    state = SimpleNamespace(lab=runtime, call_id=call.call_id, tasks=tasks)
    media, browser = await attach_recipient_audio(state, runtime.runtime.endpoints.get(retained),
        client_id='owner-b' if retained == 'local-b' else 'owner-a')
    worker = tasks[-1]
    async def wait_for(predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.01)
    try:
        await asyncio.wait_for(browser.ready.wait(), 2)
        if pickup_kind != 'sip':
            from unittest.mock import AsyncMock
            from custom_components.voip_stack import softphone_originate
            from custom_components.voip_stack.roster import RosterEntry
            runtime.roster.append(RosterEntry(picker, metadata={'local_ha': True, 'endpoint_id': picker}))
            runtime.runtime.directory.replace(runtime.roster)
            monkeypatch.setattr(softphone_originate, '_ha_advertise_host', AsyncMock(return_value='127.0.0.1'))
            monkeypatch.setattr(softphone_originate, '_resolve_target_device', AsyncMock(return_value=None))
            await runtime.hass.services.async_call('voip_stack', 'call',
                {'device_id': 'device-' + picker, 'destination': '701', 'media_client_id': 'owner-c'}, blocking=True)
            resumed = bridge.get_call(call.call_id)
            assert resumed is not None and resumed.caller_endpoint_id == retained
            await asyncio.wait_for(worker, 2)
            assert runtime.calls.get_leg_media(call.call_id, f'local:{retained}') is retained_owner
            assert runtime.calls.get_leg_media(call.call_id, f'browser:{retained}') is browser_owner
            assert (retained_audio, retained_audio.receiver, retained_audio.encoder,
                retained_audio.sender, retained_audio.stream.rtp_transport, retained_audio.stream.rtcp_transport,
                retained_audio.stream.lease) == retained_identity
            assert not retained_owner.closed and not browser_owner.closed
            assert runtime.runtime.rtp_port_pool['used'] == retained_ports
            source_lease = bridge.acquire_media(call.call_id, retained, 'owner-b' if retained == 'local-b' else 'owner-a')
            target_lease = bridge.acquire_media(call.call_id, picker, 'owner-c')
            left_pcm = struct.pack('<480h', *([7000] * 480))
            right_pcm = struct.pack('<480h', *([9000] * 480))
            bridge.send_audio(call.call_id, retained, source_lease.token, left_pcm)
            bridge.send_audio(call.call_id, picker, target_lease.token, right_pcm)
            assert bridge.receive_audio_nowait(call.call_id, picker, target_lease.token) == left_pcm
            assert bridge.receive_audio_nowait(call.call_id, retained, source_lease.token) == right_pcm
            # The restored ordinary browser call can be parked in the opposite direction.
            await runtime.hass.services.async_call('voip_stack', 'park',
                {'device_id': 'device-' + retained}, blocking=True)
            assert get_parking_lot(runtime.hass).calls['701'].session.call_id == call.call_id
            assert runtime.calls.get_session(call.call_id).metadata['source_endpoint_id'] == picker
            await runtime.hass.services.async_call('voip_stack', 'hangup',
                {'device_id': 'device-' + picker}, blocking=True)
            await wait_for(lambda: not runtime.calls.sessions)
            assert not runtime.runtime.rtp_port_pool['used']
            return
        else:
            await asyncio.to_thread(registered_phones[2].dial, '701')
        await wait_for(lambda: not get_parking_lot(runtime.hass).calls)
        frame = struct.pack('<h', 7000) * media.send_format.audio_format.nominal_frame_samples
        for _ in range(20):
            await browser.messages.put(SimpleNamespace(type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(frame)))
            await asyncio.sleep(media.send_format.audio_format.frame_ms / 1000)
        async with asyncio.timeout(3):
            while True:
                pcm = audio_ws.decode_audio_frame(await browser.audio.get())
                if max(abs(value) for value in struct.unpack(f'<{len(pcm)//2}h', pcm)) > 1000:
                    break
        relay = runtime.calls.resource_for(call.call_id, 'relay')
        assert relay.left_media is retained_audio and media.audio_leg is browser_owner.audio
        assert (retained_audio, retained_audio.receiver, retained_audio.encoder,
            retained_audio.sender, retained_audio.stream.rtp_transport, retained_audio.stream.rtcp_transport,
            retained_audio.stream.lease) == retained_identity
        assert relay.left_rx_packets > 0 and relay.right_rx_packets > 0
        await asyncio.to_thread(registered_phones[2].hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        await asyncio.wait_for(worker, 2)
        assert not runtime.runtime.rtp_port_pool['used']
    finally:
        browser.force_close()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async_shutdown_local_softphone_bridge(runtime.hass)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("reject_offered_video", [False, True])
async def test_inbound_trunk_parking_can_return_to_same_browser(trunks, monkeypatch, reject_offered_video):
    """An external caller remains parked while its original browser rejoins."""
    import socket
    import struct
    from unittest.mock import AsyncMock
    from aiohttp import WSMsgType
    from custom_components.voip_stack import audio_ws, audio_ws_view, softphone_originate
    from custom_components.voip_stack.config import normalized_trunk_config
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.core import rtp, sdp
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.roster import RosterEntry
    from custom_components.voip_stack.sip_client import SipCallClient
    from custom_components.voip_stack.store import config_entry

    lab = trunks
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    phone = PhoneEndpoint(endpoint_id="desk", username="desk", name="Desk", device_id="desk-device",
                          kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "dtmf", "video"}))
    lab.runtime.endpoints.register(phone)
    lab.runtime.preferred_phone_device_id = phone.device_id
    lab.roster.append(RosterEntry(phone.username, name=phone.name, metadata={"local_ha": True, "endpoint_id": phone.endpoint_id}))
    lab.runtime.directory.replace(lab.roster)
    lab.runtime.trunk_configs["home"] = normalized_trunk_config({"trunk_options_interval": 0,
        "trunk_enabled": True, "trunk_register": False, "trunk_server": "127.0.0.3",
        "trunk_allowed_ips": ["127.0.0.3"], "trunk_inbound_default_target": "Desk",
    })
    from custom_components.voip_stack.trunk_runtime import async_start_sip_trunk, async_stop_sip_trunk
    await async_stop_sip_trunk(lab.hass)
    lab.runtime.trunk_configs = {"home": lab.runtime.trunk_configs["home"]}
    lab.runtime.trunk_config = lab.runtime.trunk_configs["home"]
    if reject_offered_video:
        from custom_components.voip_stack.runtime_data import sip_endpoint_manager
        manager = sip_endpoint_manager(lab.hass)
        manager.enable_video = True
        for listener in manager._dialog_endpoints():
            listener.enable_video = True
        lab.runtime.transport_config["experimental_sip_video"] = True
    await async_start_sip_trunk(lab.hass, local_ip="127.0.0.1")
    monkeypatch.setattr(softphone_originate, "_ha_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(softphone_originate, "_resolve_target_device", AsyncMock(return_value=None))
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)

    class Browser:
        def __init__(self):
            self.audio = asyncio.Queue()
            self.messages = asyncio.Queue()
            self.ready = asyncio.Event()
            self.json = []
        def force_close(self):
            self.messages.put_nowait(SimpleNamespace(type=WSMsgType.CLOSE))
        def __aiter__(self):
            return self
        async def __anext__(self):
            return await self.messages.get()
        async def send_json(self, value):
            self.json.append(value)
            if "tx_format" in value:
                from custom_components.voip_stack.core.audio_format import parse_audio_format_token
                self.capture_format = parse_audio_format_token(value["tx_format"])
                self.receive_format = parse_audio_format_token(value["rx_format"])
            self.ready.set()
        async def send_bytes(self, value):
            await self.audio.put(value)

    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.3", 0))
    audio.setblocking(False)
    video_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    video_socket.bind(("127.0.0.3", 0))
    client = SipCallClient(local_ip="127.0.0.3", local_name="External", local_sip_port=0,
                           local_rtp_port=audio.getsockname()[1], supported_formats=[AudioFormat(16000, "s16le", 1, 20)],
                           local_video_rtp_port=video_socket.getsockname()[1] if reject_offered_video else 0,
                           video_format=sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"),
                           video_direction="recvonly")
    from custom_components.voip_stack.sip_udp_io import SipDatagramQueueProtocol
    client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.3", 0))
    client.local_sip_port = client.transport.get_extra_info("sockname")[1]
    answers = []
    read_response = client._read_response
    async def observe_answer(*args, **kwargs):
        result = await read_response(*args, **kwargs)
        if result is not None:
            message, _address = result
            if message.status_code == 200 and message.header("CSeq").endswith(" INVITE"):
                answers.append(message.body)
        return result
    monkeypatch.setattr(client, "_read_response", observe_answer)
    workers = []
    signaling = None
    try:
        port = lab.runtime.transport_config["sip_port"]
        assert await client.invite(target="Desk", remote_host="127.0.0.1", remote_sip_port=port,
                                   request_uri=f"sip:Desk@127.0.0.1:{port}", timeout=2) == "ringing"
        call_id = client.dialog_ids.call_id
        offered_invite = lab.calls.artifact_for(call_id, "pending_invite")
        assert offered_invite is not None
        await lab.hass.services.async_call("voip_stack", "answer", {"device_id": phone.device_id, "call_id": call_id,
            "accept_video": not reject_offered_video, "media_client_id": "parking-trunk-browser"}, blocking=True)
        await wait_for(lambda: client.dialog is not None and lab.runtime.endpoints.get(phone.endpoint_id).active_call_id == call_id)
        if reject_offered_video:
            descriptor = lab.calls.resource_for(call_id, "softphone_media")
            assert descriptor["invite"].video_format is None
            assert offered_invite.video_format.encoding == "JPEG"
            assert offered_invite.remote_video_rtp_port == video_socket.getsockname()[1]
            assert descriptor["local_video_rtp_port"] == 0
            assert client.dialog.video_format is None
            assert b"m=video 0 " in answers[0]
            assert not lab.runtime.media.sessions_for("video")
        signaling = asyncio.create_task(client.wait_for_dialog_termination(timeout=15))
        owner = lab.calls.get_session(call_id)
        assert owner.metadata["inbound_trunk_id"] == "home"
        lot = get_parking_lot(lab.hass)
        for cycle in range(2):
            if cycle == 0:
                media = audio_ws_view._active_softphone_media_session(lab.hass, phone.endpoint_id)
                browser = Browser()
                worker = asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, browser, media, endpoint_id=phone.endpoint_id))
                workers.append(worker)
                await asyncio.wait_for(browser.ready.wait(), 2)
            from custom_components.voip_stack.core.audio_format import parse_audio_format_token
            browser.capture_format = parse_audio_format_token(browser.json[0]["tx_format"])
            browser.receive_format = parse_audio_format_token(browser.json[0]["rx_format"])
            # Each probe window starts after queued audio from the preceding
            # window has been retired, including its ordinary PLC fade packet.
            while True:
                try:
                    audio.recvfrom(4096)
                except BlockingIOError:
                    break
            probe_level = 6000 if cycle == 0 else -6000
            capture = browser.capture_format
            frame = struct.pack("<h", probe_level) * (capture.nominal_frame_bytes // 2)
            captured_ms = 0
            while captured_ms < media.send_format.frame_ms:
                await browser.messages.put(SimpleNamespace(type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(frame)))
                captured_ms += capture.frame_ms
            async with asyncio.timeout(2):
                while True:
                    raw = await lab.hass.loop.sock_recv(audio, 4096)
                    packet = rtp.parse_packet(raw)
                    payload = packet.payload
                    if any(payload):
                        wire = client.dialog.recv_format
                        assert wire.encoding == "L16" and packet.payload_type == wire.payload_type
                        assert len(payload) == wire.audio_format.nominal_frame_bytes
                        assert len(payload) * 1000 / (wire.sample_rate * wire.channels * 2) == wire.frame_ms
                        samples = struct.unpack(f"!{len(payload)//2}h", payload)
                        # A nonzero packet can still belong to the old probe.
                        # The unchanged deadline must contain the new plateau.
                        if not all(abs(value - probe_level) <= 60 for value in samples[-64:]):
                            continue
                        break
            assert client.dialog.send_format.encoding == "L16"
            for index in range(10):
                sequence = cycle * 10 + index
                packet = rtp.build_packet(rtp.RtpPacket(
                    client.dialog.send_format.payload_type, sequence, sequence * 320, 99,
                    struct.pack("!h", 7000) * 320))
                await lab.hass.loop.sock_sendto(audio, packet,
                    (client.dialog.remote_rtp_host, client.dialog.remote_rtp_port))
                await asyncio.sleep(.02)
            async with asyncio.timeout(2):
                while True:
                    decoded = audio_ws.decode_audio_frame(await browser.audio.get())
                    if any(decoded):
                        samples = struct.unpack(f"<{len(decoded)//2}h", decoded)
                        assert len(decoded) == browser.receive_format.nominal_frame_bytes
                        assert all(abs(value - 7000) <= 70 for value in samples[-64:])
                        break
            response = await lab.hass.services.async_call("voip_stack", "park", {"device_id": phone.device_id},
                                                          blocking=True, return_response=True)
            await asyncio.wait_for(worker, 2)
            assert response["slot"] == "701"
            assert not lab.runtime.endpoints.get(phone.endpoint_id).active_call_id
            assert phone.endpoint_id not in owner.endpoint_claims
            assert lot.calls["701"].session is owner
            if reject_offered_video:
                application = lab.calls.resource_for(call_id, "parking")
                assert application.media.video_relay is None
                assert application.invite.video_format is None
                # The original received offer remains signaling evidence.
                assert offered_invite.video_format.encoding == "JPEG"
            media, browser = await pickup_with_ready_audio(lab, phone, call_id,
                lab.hass.services.async_call("voip_stack", "call", {
                    "device_id": phone.device_id, "destination": "701",
                    "media_client_id": "parking-trunk-browser"}, blocking=True),
                workers, client_id="parking-trunk-browser")
            worker = workers[-1]
            assert not lot.calls
            assert lab.calls.get_session(call_id) is owner
            assert lab.runtime.endpoints.get(phone.endpoint_id).active_call_id == call_id
        await lab.hass.services.async_call("voip_stack", "hangup", {"device_id": phone.device_id}, blocking=True)
        await wait_for(lambda: not lab.calls.sessions)
        assert not lot.calls
        assert await asyncio.wait_for(signaling, 2) == "remote_hangup"
        assert not lab.runtime.rtp_port_pool["used"]
    finally:
        await client.close()
        if signaling is not None:
            workers.append(signaling)
        for worker in workers:
            if not worker.done():
                worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        audio.close()
        video_socket.close()


@pytest.mark.parametrize("active_video", [False, True])
async def test_browser_video_parking_requires_audio_readiness_without_mutating_call(trunks, active_video):
    """A video WS owner cannot substitute for a missing real SIP audio source."""
    from custom_components.voip_stack import parking
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner
    from custom_components.voip_stack.endpoint_session import TerminationIntent

    runtime = trunks
    registry = runtime.calls
    registry.bind_endpoint_registry(runtime.runtime.endpoints)
    endpoint = PhoneEndpoint(endpoint_id="unready-video-card", name="Unready video card",
        kind=EndpointKind.BROWSER, availability="available")
    runtime.runtime.endpoints.register(endpoint)
    owner = registry.upsert("missing-sip-audio", owner="ha_softphone", state="in_call")
    registry.claim_endpoint(owner.call_id, endpoint.endpoint_id, role="destination")
    descriptor = {"endpoint_id": endpoint.endpoint_id, "local_rtp_port": 0}
    registry.attach_media(owner.call_id, descriptor)
    video_owner = MediaWebSocketOwner()
    key = f"{endpoint.endpoint_id}|{owner.call_id}"
    if active_video:
        runtime.runtime.media.owners_for("video")[key] = video_owner
    before_ports = set(runtime.runtime.rtp_port_pool.get("used", ()))
    try:
        with pytest.raises(ParkingError, match="SIP dialog ended"):
            await parking.park_call(runtime.hass, owner.call_id, endpoint.endpoint_id)
        assert registry.resource_for(owner.call_id, "softphone_media") is descriptor
        assert endpoint.endpoint_id in owner.endpoint_claims and owner.live
        assert not video_owner.handoff_requested.is_set()
        assert set(runtime.runtime.rtp_port_pool.get("used", ())) == before_ports
    finally:
        runtime.runtime.media.owners_for("video").pop(key, None)
        video_owner.released.set()
        await registry.request_termination(owner.call_id, TerminationIntent.from_external("test_cleanup"))


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('offer_video', [False, True])
async def test_originated_browser_call_parks_without_inbound_media_descriptor(
    registered_phones, trunks, monkeypatch, offer_video, tmp_path,
):
    import struct
    import wave
    from aiohttp import WSMsgType
    from unittest.mock import AsyncMock
    from custom_components.voip_stack import audio_ws_view as audio_ws_view, audio_ws, softphone_originate
    from custom_components.voip_stack.const import CONF_SIP_VIDEO
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.store import config_entry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, 'parking': {**entry.data["parking"], 'enabled': True}})
    runtime.runtime.transport_config[CONF_SIP_VIDEO] = offer_video
    if offer_video:
        from .test_video_originate_unknown_ha import set_configured_video_policy
        set_configured_video_policy(runtime, 'transfer_a', True)
    endpoint = PhoneEndpoint(endpoint_id='direct-browser', username='direct-browser', name='Direct browser', device_id='direct-browser-device',
        kind=EndpointKind.BROWSER, availability='available', capabilities=frozenset({'audio', 'dtmf', 'video'}))
    runtime.runtime.endpoints.register(endpoint)
    from custom_components.voip_stack.roster import RosterEntry
    runtime.roster.append(RosterEntry(endpoint.username, name=endpoint.name, metadata={'local_ha': True, 'endpoint_id': endpoint.endpoint_id}))
    runtime.runtime.directory.replace(runtime.roster)
    monkeypatch.setattr(softphone_originate, '_ha_advertise_host', AsyncMock(return_value='127.0.0.1'))
    monkeypatch.setattr(softphone_originate, '_resolve_target_device', AsyncMock(return_value=None))

    tasks = []
    async def connect():
        call_id = runtime.runtime.endpoints.get(endpoint.endpoint_id).active_call_id
        state = SimpleNamespace(lab=runtime, call_id=call_id, tasks=tasks)
        media, browser = await attach_recipient_audio(state, endpoint, client_id='direct-browser-media')
        pcm = audio_ws.decode_audio_frame(await asyncio.wait_for(browser.audio.get(), 2))
        samples = struct.unpack(f'<{len(pcm)//2}h', pcm)
        assert max(abs(value) for value in samples) > 500
        return browser, media

    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)

    try:
        await runtime.hass.services.async_call('voip_stack', 'call', {
            'device_id': endpoint.device_id, 'destination': 'transfer_a', 'media_client_id': 'direct-browser-media',
            'receive_video': offer_video, 'send_video': False,
        }, blocking=True)
        from custom_components.voip_stack.websocket_api import _ha_softphone_state
        await wait_for(lambda: _ha_softphone_state(runtime.hass, endpoint.endpoint_id).get("state") == "in_call")
        call_id = runtime.runtime.endpoints.get(endpoint.endpoint_id).active_call_id
        client = runtime.calls.sip_client_for(call_id)
        assert client.dialog is not None and client.dialog.video_format is None
        assert runtime.calls.resource_for(call_id, 'softphone_media') is None
        browser, media = await connect()
        audio = media.audio_leg
        owner = runtime.calls.get_leg_media(call_id, client.dialog_ids.call_id)
        assert owner.audio is audio and not audio.stream.lease.released
        source = audio.sender
        source_identity = (audio, audio.receiver, audio.encoder, audio.sender,
            audio.stream.rtp_transport, audio.stream.rtcp_transport, audio.stream.lease)
        response = await runtime.hass.services.async_call('voip_stack', 'park', {
            'device_id': endpoint.device_id,
        }, blocking=True, return_response=True)
        assert response['slot'] == '701' and response['call_id'] == call_id
        await asyncio.wait_for(tasks[0], 2)
        assert browser.closed
        application = runtime.calls.resource_for(call_id, 'parking')
        assert application.media.rtp_source is source and application.media.audio_leg is audio
        assert (audio, audio.receiver, audio.encoder, audio.sender,
            audio.stream.rtp_transport, audio.stream.rtcp_transport, audio.stream.lease) == source_identity
        assert runtime.calls.sip_client_for(call_id) is client
        assert not client._closed
        recovered_media, recovered_browser = await pickup_with_ready_audio(runtime, endpoint, call_id,
            runtime.hass.services.async_call('voip_stack', 'call', {
                'device_id': endpoint.device_id, 'destination': '701', 'media_client_id': 'direct-browser-media',
            }, blocking=True), tasks, client_id='direct-browser-media')
        assert not get_parking_lot(runtime.hass).calls and recovered_media.audio_leg is audio
        pcm = audio_ws.decode_audio_frame(await asyncio.wait_for(recovered_browser.audio.get(), 2))
        assert max(abs(value) for value in struct.unpack(f'<{len(pcm)//2}h', pcm)) > 500
        from custom_components.voip_stack.core.audio_format import parse_audio_format_token
        fmt = parse_audio_format_token(recovered_browser.json[0]['tx_format'])
        pcm = struct.pack('<h', 1200) * (fmt.nominal_frame_bytes // 2)
        for _ in range(round(600 / fmt.frame_ms)):
            recovered_browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(pcm)))
            await asyncio.sleep(fmt.frame_ms / 1000)
        await runtime.hass.services.async_call('voip_stack', 'hangup', {'device_id': endpoint.device_id}, blocking=True)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool['used']
        await asyncio.to_thread(registered_phones[0].close)
        heard = 0
        for path in (tmp_path / 'transfer_a').glob('*-dec.wav'):
            with wave.open(str(path), 'rb') as recording:
                samples = struct.unpack(f'<{recording.getnframes()}h', recording.readframes(recording.getnframes()))
                heard += sum(abs(value - 1200) < 80 for value in samples)
        assert heard > 1000, 'The retained SIP peer did not receive browser audio after pickup'
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("picker_video", [False, True])
async def test_audio_parking_pickup_rejects_only_new_jpeg_offer(trunks, monkeypatch, picker_video):
    """A new JPEG offer must not reject an otherwise identical audio pickup."""
    import socket
    import struct
    from custom_components.voip_stack.core import rtp, sdp, sip
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.endpoint_routing import assemble_directory_entries
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.runtime_data import sip_endpoint_manager
    from custom_components.voip_stack.sip_client import SipCallClient
    from custom_components.voip_stack.sip_registrar import SipAccount
    from custom_components.voip_stack.store import config_entry
    from custom_components.voip_stack.trunk_runtime import async_stop_sip_trunk
    from .test_udp_outbound_flow_ha import register_phone, PASSWORD

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    await async_stop_sip_trunk(runtime.hass)
    runtime.runtime.trunk_configs = {}
    runtime.runtime.trunk_config = {}
    runtime.runtime.default_trunk_id = ""
    manager = sip_endpoint_manager(runtime.hass)
    manager.enable_video = True
    for listener in manager._dialog_endpoints():
        listener.enable_video = True
    runtime.runtime.transport_config["experimental_sip_video"] = True
    registrar = runtime.calls.component("registrar")
    registrar.enabled = True
    names = ("audio-parking-source", "audio-parking-picker")
    registrar.update_accounts([SipAccount(name, name, PASSWORD) for name in names])
    for name in names:
        runtime.runtime.endpoints.register(PhoneEndpoint(endpoint_id=name, name=name,
            username=name, kind=EndpointKind.SIP_ACCOUNT))
    peers, sockets, watchers, answers = [], [], [], []
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)
    try:
        port = runtime.runtime.transport_config["sip_port"]
        for index, name in enumerate(names):
            audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            audio.bind(("127.0.0.1", 0))
            audio.setblocking(False)
            video = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            video.bind(("127.0.0.1", 0))
            sockets.extend((audio, video))
            tx = [AudioFormat(16000, frame_ms=20), AudioFormat(16000, frame_ms=10), AudioFormat(48000, frame_ms=10)]
            rx = [AudioFormat(48000, frame_ms=10), *tx]
            peer = SipCallClient(local_ip="127.0.0.1", local_name=name, local_uri_user=name,
                local_sip_port=0, local_rtp_port=audio.getsockname()[1], username=name,
                auth_username=name, password=PASSWORD, supported_send_formats=tx, supported_recv_formats=rx,
                supported_send_rtp_formats=(sdp.RtpPcmFormat(96, "L16", 48000, 1, 10), sdp.RtpPcmFormat(97, "L16", 16000, 1, 20)),
                supported_recv_rtp_formats=(sdp.RtpPcmFormat(96, "L16", 48000, 1, 10, max_frame_ms=20), sdp.RtpPcmFormat(97, "L16", 16000, 1, 20, max_frame_ms=20)),
                local_video_rtp_port=video.getsockname()[1] if index == 1 and picker_video else 0,
                video_format=sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"))
            peers.append(peer)
            await peer.start()
            async def receive(_method=None, *, status=None, peer=peer):
                async with asyncio.timeout(2):
                    while True:
                        raw, address = await peer.queue.get()
                        message = sip.parse_message(raw)
                        if message.method == "OPTIONS":
                            peer._send_response_to_request(message, *address, 200, "OK")
                        elif status is None or message.status_code == status:
                            return message, address
            phone = SimpleNamespace(address=("127.0.0.1", peer.local_sip_port), transport=peer.transport, receive=receive)
            await register_phone(SimpleNamespace(a=phone, registrar=registrar, lab=runtime,
                listener=("127.0.0.1", port)), username=name, outbound=False, discover=False)
        runtime.roster[:] = assemble_directory_entries(runtime.hass, [], registrar.registered_roster_entries())
        source, picker = peers
        read_response = picker._read_response
        async def observe_answer(*args, **kwargs):
            result = await read_response(*args, **kwargs)
            if result is not None and result[0].header("CSeq").endswith(" INVITE"):
                answers.append(result[0])
            return result
        monkeypatch.setattr(picker, "_read_response", observe_answer)
        source_result = await source.invite(target="700", remote_host="127.0.0.1", remote_sip_port=port, timeout=3)
        if source_result == "ringing":
            source_result = await source.wait_for_final(timeout=3)
        assert source_result == "in_call"
        watchers.append(asyncio.create_task(source.wait_for_dialog_termination()))
        lot = get_parking_lot(runtime.hass)
        session = lot.calls["701"].session
        original = runtime.calls.resource_for(session.call_id, "relay")
        source_transport = original.transport
        assert original.invite.video_format is None and original.video_relay is None
        # HA's receive preference selects caller TX independently of caller RX.
        assert source.dialog.send_format.audio_format == AudioFormat(16000, frame_ms=20)
        assert source.dialog.recv_format.audio_format == AudioFormat(48000, frame_ms=10)
        result = await picker.invite(target="701", remote_host="127.0.0.1", remote_sip_port=port, timeout=3)
        if result == "ringing":
            result = await picker.wait_for_final(timeout=3)
        assert result == "in_call", [(message.status_code, message.reason) for message in answers]
        if picker_video:
            assert b"m=video 0 " in answers[-1].body
            received = manager.invite_for_call(picker.dialog.call_id)
            assert received.video_format is None and received.local_video_format is None
            assert any(fmt.encoding == "JPEG" for fmt in sdp.offered_video_formats(received.remote_sdp))
            assert received.remote_video_rtp_port == sockets[3].getsockname()[1]
        assert picker.dialog.video_format is None and picker.dialog.local_video_rtp_port == 0
        watchers.append(asyncio.create_task(picker.wait_for_dialog_termination()))
        await wait_for(lambda: not lot.calls)
        relay = runtime.calls.resource_for(session.call_id, "relay")
        assert relay.left_transport is source_transport and relay.video_relay is None
        assert len(runtime.calls.sessions) == 1
        assert runtime.runtime.rtp_port_pool["used"] == {relay.left_port, relay.right_port}
        for index in range(25):
            for peer, sock, sample in ((source, sockets[0], 5000), (picker, sockets[2], 7000)):
                fmt = peer.dialog.send_format
                count = fmt.audio_format.nominal_frame_samples
                payload = struct.pack("!h", sample) * count
                raw = rtp.build_packet(rtp.RtpPacket(fmt.payload_type, index, index * count, sample, payload))
                await runtime.hass.loop.sock_sendto(sock, raw, (peer.dialog.remote_rtp_host, peer.dialog.remote_rtp_port))
            await asyncio.sleep(.02)
        await wait_for(lambda: relay.left_tx_packets >= 10 and relay.right_tx_packets >= 10)
        for peer, sock, expected in ((source, sockets[0], 7000), (picker, sockets[2], 5000)):
            async with asyncio.timeout(2):
                while True:
                    packet = rtp.parse_packet(await runtime.hass.loop.sock_recv(sock, 4096))
                    assert packet.payload_type == peer.dialog.recv_format.payload_type
                    samples = struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)
                    if samples and max(samples) > 0:
                        # The existing FIR starts with zero history. Check the
                        # settled DC tail, beyond its 24 input-sample history.
                        settled = samples[len(samples)//2:]
                        assert all(expected - 20 <= value <= expected + 20 for value in settled)
                        break
        await picker.terminate()
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool["used"]
    finally:
        await asyncio.gather(*(peer.close() for peer in peers))
        for watcher in watchers:
            if not watcher.done():
                watcher.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
        for sock in sockets:
            sock.close()


@pytest.mark.parametrize("ending", ["pickup", "hangup", "shutdown"])
async def test_unlimited_parking_owns_no_return_timer_and_releases_on_lifecycle(ending):
    from unittest.mock import AsyncMock
    owner = SipEndpointRuntime()
    owner.activate()
    session = owner.upsert("unlimited", state="in_call", owner="parking")
    lot = ParkingLot(("701",))
    parked = lot.reserve(session)
    returned = AsyncMock()
    lot.arm_return(parked, 0, returned)
    assert parked.deadline is None and parked.timer is None
    await asyncio.sleep(0)
    assert lot.calls["701"] is parked and session.live
    if ending == "pickup":
        lot.claim("701", "pickup").commit()
        assert session.live
    elif ending == "hangup":
        await session.terminate(TerminationIntent.from_external("remote_hangup"))
    else:
        await lot.close()
    assert not lot.calls
    returned.assert_not_awaited()
    await owner.shutdown()
