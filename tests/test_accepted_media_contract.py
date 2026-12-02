"""Remote optional-video admission and immutable local answers share one leg."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from . import test_sip_protocol as protocol
from .permanent_media_support import attach_runtime, make_audio_leg
from .voip_phase1_support import sdp, sip


@pytest.mark.parametrize("local_self_call", [False, True])
def test_permanent_dispatcher_tracks_token_cutover_rollback_and_session_reparent(local_self_call):
    """An INFO and a prepared SDP offer cannot follow a retired app callback."""
    async def run():
        from custom_components.voip_stack.local_call_media import LocalAudioContract
        from custom_components.voip_stack.media_leg import MediaConnection, StaleMediaConnection
        from custom_components.voip_stack.media_signaling import prepare_application_strategy
        from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
        from custom_components.voip_stack.sip_bridge import dialog_rtp_peer
        client, previous, sent, fmt = protocol.SipProtocolBugFixAsyncTest._confirmed_audio_client()
        registry = SipEndpointRuntime(allow_dark_sessions=True)
        hass = SimpleNamespace(data={}, loop=asyncio.get_running_loop(),
            async_create_task=lambda coro, **_: asyncio.create_task(coro))
        attach_runtime(hass, registry)
        session = registry.upsert(previous.call_id, owner="conference", state="in_call")
        leg_id = f"uac:{previous.call_id}" if local_self_call else previous.call_id
        registry.attach_sip_client(session.call_id, leg_id, client, role="callee")
        incoming_audio = make_audio_leg(dialog_rtp_peer(previous)) if local_self_call else None
        if incoming_audio is not None:
            registry.add_leg(session.call_id, previous.call_id, role="caller", state="in_call")
            registry.attach_leg_media(session.call_id, previous.call_id, "audio", incoming_audio)
            incoming_contract = incoming_audio.contract
        audio = make_audio_leg(dialog_rtp_peer(previous))
        previous = replace(previous, local_rtp_port=audio.local_port)
        client.dialog, client.local_rtp_port = previous, audio.local_port
        audio.prepare_media_update(LocalAudioContract.from_dialog(previous)).commit()
        registry.attach_leg_media(session.call_id, leg_id, "audio", audio)
        received = []

        def consumer(name):
            prepared = audio.prepare_consumer(name)
            prepared.attachment.signaling = prepare_application_strategy(
                hass, session.call_id, audio, client=client)
            prepared.attachment.signaling.on_info_dtmf = lambda digit, _duration: received.append((name, digit))
            return prepared

        async def info(cseq, digit):
            raw = protocol.SipProtocolBugFixAsyncTest._remote_dialog_request(client,
                "INFO", cseq, body=f"Signal={digit}\r\nDuration=120\r\n")
            raw = raw.replace(b"Content-Type: application/sdp", b"Content-Type: application/dtmf-relay")
            await client._dispatch_in_dialog_request(sip.parse_message(raw), ("127.0.0.2", 5060))

        first = consumer("parked")
        MediaConnection(first).commit()
        callbacks = client.on_media_update, client.on_info_dtmf, client.on_info_video, client.on_connected_identity
        identity = audio.sender, audio.encoder, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno()
        candidate = replace(previous, remote_rtp_port=43000)
        stale = await client.on_media_update(previous, candidate, "UPDATE")
        second = consumer("browser")
        cutover = MediaConnection(second)
        try:
            await info(2, "1")
            cutover.commit()
            await info(3, "2")
            with pytest.raises(StaleMediaConnection, match="strategy changed"):
                stale.validate()
            await stale.rollback()
            assert received == [("parked", "1"), ("browser", "2")]
            assert cutover.rollback() and first.attachment.current
            await info(4, "3")
            assert received[-1] == ("parked", "3")
            assert callbacks == (client.on_media_update, client.on_info_dtmf,
                client.on_info_video, client.on_connected_identity)
            assert identity == (audio.sender, audio.encoder,
                audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno())
            target = registry.upsert("retained-goal", owner="conference", state="in_call")
            leg = registry.remove_leg(session.call_id, leg_id)
            target.add_leg(leg)
            registry.add_leg(target.call_id, leg_id, role="caller", state="in_call", sip_call_id=previous.call_id)
            registry.attach_sip_client(target.call_id, leg_id, client, role="caller")
            assert registry.client_leg_for(client) is leg
            assert client._media_signaling.current()[0] is target
            await info(5, "4")
            assert received[-1] == ("parked", "4")
            if incoming_audio is not None:
                assert incoming_audio.contract is incoming_contract
                assert registry.get_leg_media(session.call_id, previous.call_id).audio is incoming_audio
                await registry.terminate_call_wait(session.call_id, intent=legacy_intent_for(registry.terminate_call_wait, "incoming_ended"))
                assert incoming_audio.closed and not audio.closed
                assert client._media_signaling.current()[0] is target
                assert registry.sip_client_for(previous.call_id) is client
            prepared = await client.on_media_update(previous, candidate, "LOCAL_OFFER")
            prepared.validate()
            await prepared.commit()
            assert audio.contract.remote_rtp_port == 43000
            assert not session.video_intent_lock.locked() and not target.video_intent_lock.locked()
            assert callbacks == (client.on_media_update, client.on_info_dtmf,
                client.on_info_video, client.on_connected_identity)
            requests = [sip.parse_message(raw).method for raw, _ in sent if sip.parse_message(raw).is_request]
            assert "INVITE" not in requests and "BYE" not in requests
        finally:
            client.dialog = None
            client.transport = None
            await client.close()
            await audio.close()
            if incoming_audio is not None:
                await incoming_audio.close()
    asyncio.run(run())


@pytest.mark.parametrize("method", ["INVITE", "UPDATE"])
def test_audio_application_declines_optional_video_in_wire_and_owned_contract(method):
    async def run():
        from custom_components.voip_stack.media_signaling import prepare_application_strategy
        from custom_components.voip_stack.local_call_media import LocalAudioContract
        from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
        from custom_components.voip_stack.sip_bridge import dialog_rtp_peer
        client, previous, sent, fmt = protocol.SipProtocolBugFixAsyncTest._confirmed_audio_client()
        registry = SipEndpointRuntime(allow_dark_sessions=True)
        hass = SimpleNamespace(data={}, async_create_task=lambda coro, **_: asyncio.create_task(coro))
        attach_runtime(hass, registry)
        session = registry.upsert(previous.call_id, owner="conference", state="in_call")
        registry.attach_sip_client(session.call_id, previous.call_id, client, role="callee")
        audio = make_audio_leg(dialog_rtp_peer(previous))
        previous = replace(previous, local_rtp_port=audio.local_port)
        client.dialog, client.local_rtp_port = previous, audio.local_port
        audio.prepare_media_update(LocalAudioContract.from_dialog(previous)).commit()
        registry.attach_leg_media(session.call_id, previous.call_id, "audio", audio)
        jpeg = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", direction="sendrecv")
        client.video_formats = client.video_offer_formats = (jpeg,)
        client.video_receive_allowed = True
        consumer = audio.prepare_consumer("conference")
        consumer.attachment.signaling = prepare_application_strategy(
            hass, session.call_id, audio, client=client)
        consumer.commit()
        old = audio.contract
        identity = audio.sender, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno()
        offered = sdp.build_offer_directional("127.0.0.2", "127.0.0.2", 43000,
            [fmt.audio_format], [fmt.audio_format], video_port=43002, video_formats=(jpeg,))
        try:
            request = protocol.SipProtocolBugFixAsyncTest._remote_dialog_request(client, method, 2, body=offered)
            await client._dispatch_in_dialog_request(sip.parse_message(request), ("127.0.0.2", 5060))
            packets = [sip.parse_message(raw) for raw, _ in sent]
            response = next(item for item in reversed(packets)
                if item.is_response and item.header("CSeq") == f"2 {method}")
            assert response.status_code == 200 and b"m=video 0" in response.body
            assert not any(item.method in {"INVITE", "BYE"} for item in packets)
            assert client.dialog.video_format is None and client.dialog.local_video_rtp_port == 0
            assert audio.contract is not old and audio.contract.remote_rtp_port == 43000
            assert (audio.sender, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno()) == identity
            assert not session.video_intent_lock.locked()
            # A local 2xx answer cannot be treated as another optional remote
            # offer: it must fail application and let the endpoint compensate.
            accepted = replace(client.dialog, video_format=jpeg, local_video_format=jpeg,
                local_video_rtp_port=44002, remote_video_rtp_host="127.0.0.2", remote_video_rtp_port=43002)
            baseline = audio.contract
            with pytest.raises(RuntimeError, match="no permanent stream"):
                await client.on_media_update(client.dialog, accepted, "LOCAL_OFFER")
            assert audio.contract is baseline and client.dialog.video_format is None
        finally:
            client.dialog = None
            client.transport = None
            await client.close()
            await audio.close()
    asyncio.run(run())


@pytest.mark.parametrize("remove_video", [False, True])
@pytest.mark.parametrize("local_self_call", [False, True])
def test_early_and_final_client_answers_apply_full_media_on_one_permanent_leg(remove_video, local_self_call):
    async def run():
        from custom_components.voip_stack.media_leg import MediaStream, StaleMediaConnection
        from custom_components.voip_stack.media_leg_updates import prepare_initial_client_media
        from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
        from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
        from custom_components.voip_stack.sip_bridge import dialog_rtp_peer
        from custom_components.voip_stack.video_media_leg import video_leg
        from tests.sip_peer_sockets import bind_media_pair

        client, previous, _sent, _fmt = protocol.SipProtocolBugFixAsyncTest._confirmed_audio_client()
        registry = SipEndpointRuntime(allow_dark_sessions=True)
        hass = SimpleNamespace(data={}, loop=asyncio.get_running_loop(),
            bus=SimpleNamespace(async_fire=lambda *_args, **_kwargs: None),
            config=SimpleNamespace(location_name="HA"),
            async_create_task=lambda coro, **_: asyncio.create_task(coro))
        runtime = attach_runtime(hass, registry)
        runtime.endpoints.register(PhoneEndpoint(endpoint_id="browser", name="Browser",
            kind=EndpointKind.BROWSER))
        registry.bind_endpoint_registry(runtime.endpoints)
        session = registry.upsert(previous.call_id,
            owner="queue" if local_self_call else "ha_softphone", state="remote_ringing")
        registry.claim_endpoint(session.call_id, "browser", role="source")
        leg_id = f"uac:{previous.call_id}" if local_self_call else previous.call_id
        registry.attach_sip_client(session.call_id, leg_id, client, role="ha_softphone")
        audio = client.audio_media = make_audio_leg(dialog_rtp_peer(previous))
        registry.attach_leg_media(session.call_id, leg_id, "audio", audio)
        incoming_audio = make_audio_leg(dialog_rtp_peer(previous)) if local_self_call else None
        if incoming_audio is not None:
            registry.add_leg(session.call_id, previous.call_id, role="caller", state="in_call")
            registry.attach_leg_media(session.call_id, previous.call_id, "audio", incoming_audio)
            incoming_contract = incoming_audio.contract
        video_sockets = bind_media_pair()
        video = client.video_stream = MediaStream(video_sockets[0].getsockname()[1],
            rtp_socket=video_sockets[0], rtcp_socket=video_sockets[1])
        registry.attach_leg_media(session.call_id, leg_id, "video", video)
        jpeg = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", direction="sendrecv")
        early = replace(previous, local_rtp_port=audio.local_port, remote_tag="early",
            local_video_rtp_port=video.local_port, remote_video_rtp_host="127.0.0.2",
            remote_video_rtp_port=43002, video_format=jpeg, local_video_format=jpeg,
            local_video_direction="sendrecv")
        client.dialog = None
        client.early_dialogs[early.remote_tag] = early
        identity = (audio.sender, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(),
            video.rtp_socket.fileno(), video.rtcp_socket.fileno())
        try:
            stale = await prepare_initial_client_media(hass, session, client, early,
                endpoint_id="browser", provisional=True)
            assert session.video_intent_lock.locked() and video_leg(video).peer is None
            client.early_dialogs[early.remote_tag] = replace(early)
            with pytest.raises(StaleMediaConnection, match="branch"):
                await stale.commit()
            await stale.rollback()
            assert video_leg(video).peer is None and not session.video_intent_lock.locked()
            client.early_dialogs[early.remote_tag] = early
            initial = await prepare_initial_client_media(hass, session, client, early,
                endpoint_id="browser", provisional=True)
            await initial.commit()
            assert client.dialog is None and session.metadata["browser_early_media_tag"] == "early"
            assert video_leg(video).peer.send_format == jpeg
            assert audio.contract.remote_rtp_port == early.remote_rtp_port
            pcm = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 40)
            dtmf = sdp.RtpDtmfFormat(112, 16000, frozenset(range(16)))
            final_video = None if remove_video else replace(jpeg, payload_type=97)
            final = replace(early, send_format=pcm, recv_format=pcm, send_formats=(pcm,), recv_formats=(pcm,),
                remote_rtp_port=44000, recv_dtmf_formats=(dtmf,), send_dtmf_formats=(dtmf,),
                dtmf_payload_type=112, dtmf_clock_rate=16000, dtmf_events=dtmf.events,
                send_dtmf_payload_type=112, send_dtmf_clock_rate=16000, send_dtmf_events=dtmf.events,
                remote_audio_rtcp_host="127.0.0.3", remote_audio_rtcp_port=44001,
                audio_rtcp_min_interval=4, audio_rtcp_allowed=False,
                video_format=final_video, local_video_format=final_video,
                local_video_direction="inactive" if remove_video else "sendrecv",
                remote_video_rtp_port=0 if remove_video else 44002,
                local_video_rtp_port=0 if remove_video else video.local_port)
            client.dialog = final
            observed = []
            audio.observe_revision(lambda: observed.append((audio.contract.send_format,
                audio.outgoing_dtmf_format(), video_leg(video).peer)))
            prepared = await prepare_initial_client_media(hass, session, client, final, endpoint_id="browser")
            assert audio.contract.send_format != pcm and video_leg(video).peer.send_format == jpeg
            await prepared.commit()
            assert not session.video_intent_lock.locked()
            assert len(observed) == 1 and observed[0][:2] == (pcm, dtmf)
            assert (observed[0][2] is None) is remove_video
            if not remove_video:
                assert observed[0][2].send_format == final_video and observed[0][2].port == 44002
            assert audio.contract.remote_rtp_port == 44000
            assert (audio.rtcp.remote_host, audio.rtcp.remote_port) == ("127.0.0.3", 44001)
            assert not audio.rtcp.reporting_allowed
            assert identity == (audio.sender, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(),
                video.rtp_socket.fileno(), video.rtcp_socket.fileno())
            if incoming_audio is not None:
                assert incoming_audio.contract is incoming_contract
                assert client.audio_media is audio and incoming_audio is not audio
                assert registry.get_leg_media(session.call_id, previous.call_id).audio is incoming_audio
        finally:
            client.dialog = None
            client.transport = None
            await client.close()
            await asyncio.gather(audio.close(), video.close())
            if incoming_audio is not None:
                await incoming_audio.close()
    asyncio.run(run())
