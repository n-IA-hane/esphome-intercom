#!/usr/bin/env python3
"""SIP client, listener and media socket runtime contracts."""

from __future__ import annotations

import sys
import errno
from dataclasses import replace

from .permanent_media_support import attach_runtime

from .voip_phase1_support import (
    Path,
    _load_audio_ws_runtime_module,
    _load_intercom_module,
    _load_video_ws_runtime_module,
    _reserved_udp_ports,
    asyncio,
    audio_format,
    contextlib,
    dtmf,
    patch,
    roster,
    router,
    rtp,
    sdp,
    sip,
    sip_client,
    sip_endpoint,
    sip_listener,
    sip_transfer,
    sip_trunk,
    socket,
    tempfile,
    threading,
    time,
    types,
    unittest,
)

sip_server_invite = _load_intercom_module("sip_server_invite")
sip_client_types = _load_intercom_module("sip_client_types")


def _chosen_answer(invite, host, port):
    """Serialize the real receiver contract supplied to the local handler."""
    return sdp.build_answer_directional(host, host, port,
        invite.send_format, invite.recv_format, recv_formats=invite.recv_formats,
        dtmf_direction=invite.dtmf_direction, remote_sdp=invite.remote_sdp)


def _claimed_browser_runtime(hass, call_id, *, owner="ha_softphone"):
    """Publish the permanent browser participant and its real endpoint claim."""
    registry = _load_intercom_module("pbx_runtime").SipEndpointRuntime()
    registry.activate()
    runtime = attach_runtime(hass, registry)
    endpoints = _load_intercom_module("phone_endpoint")
    runtime.endpoints.register(endpoints.PhoneEndpoint(endpoint_id="default",
        name="Browser", kind=endpoints.EndpointKind.BROWSER))
    registry.bind_endpoint_registry(runtime.endpoints)
    registry.upsert(call_id, state="in_call", owner=owner)
    assert registry.claim_endpoint(call_id, "default")
    assert registry.observe_leg(call_id, "browser:default", role="ha_softphone",
        state="in_call", endpoint_id="default")
    return runtime


def _owned_browser_media_runtime(hass, view, session):
    """Publish both permanent legs before attaching a browser consumer."""
    runtime = _claimed_browser_runtime(hass, session.call_id)
    registry = runtime.sip
    assert registry.observe_leg(session.call_id, session.call_id, role="caller",
        state="in_call", sip_call_id=session.call_id)
    session.call_token = registry.get_session(session.call_id).token
    view.require_runtime_data = lambda _hass: runtime
    # These sessions are accepted SDP contracts, with independently negotiated
    # event formats in each direction, just like _active_softphone_media_session.
    if session.send_dtmf_payload_type is not None:
        session.send_dtmf_formats = (sdp.RtpDtmfFormat(session.send_dtmf_payload_type,
            session.send_dtmf_clock_rate, session.send_dtmf_events),)
    if session.dtmf_payload_type is not None:
        session.recv_dtmf_formats = (sdp.RtpDtmfFormat(session.dtmf_payload_type,
            session.dtmf_clock_rate, session.dtmf_events),)
    return runtime


class SipClientSocketTest(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_numeric_messages_do_not_end_the_client_receiver(self):
        client = sip_client.SipCallClient(
            local_ip="127.0.0.1", local_name="Receiver", local_sip_port=0, local_rtp_port=41000,
        )
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        peer.bind(("127.0.0.1", 0))
        peer.setblocking(False)
        try:
            await client.start()
            target = ("127.0.0.1", client.local_sip_port)
            valid = sip.build_response(180, "Ringing", [("Call-ID", client.dialog_ids.call_id)])
            malformed = (
                b"BYE sip:peer@host:50udp SIP/2.0\r\nContent-Length: 0\r\n\r\n",
                b"BYE sip:peer@[::1]:bad SIP/2.0\r\nContent-Length: 0\r\n\r\n",
                b"SIP/2.0 bad Broken\r\nContent-Length: 0\r\n\r\n",
            )
            for raw in malformed:
                with self.subTest(raw=raw):
                    await asyncio.get_running_loop().sock_sendto(peer, raw, target)
                    await asyncio.get_running_loop().sock_sendto(peer, valid, target)
                    message, address = await client._read_response(1)
                    self.assertEqual(message.status_code, 180)
                    self.assertEqual(message.header("Call-ID"), client.dialog_ids.call_id)
                    self.assertEqual(address, peer.getsockname())
        finally:
            peer.close()
            await client.close()

    def test_local_invite_correlation_requires_the_owned_flow_and_actual_listener(self):
        client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="Caller",
            local_sip_port=0, local_rtp_port=41000, supported_formats=[audio_format.AudioFormat(16000)])
        client._invite_transaction_active = True
        client._pending_request_uri = "sip:paging%3Alocal@127.0.0.1:15060"
        client._pending_remote_host, client._pending_remote_sip_port = "127.0.0.1", 15060
        client._signaling_nominal = ("127.0.0.1", 15060)
        client._resolved_signaling_target = ("127.0.0.1", 15060)
        invite = types.SimpleNamespace(call_id=client.dialog_ids.call_id, cseq="1 INVITE",
            request_uri=sip.parse_sip_uri(client._pending_request_uri),
            source_host="127.0.0.1", source_port=15100, signaling_transport="TCP")
        metadata = {"sockname": ("127.0.0.1", 15100), "peername": ("127.0.0.1", 15060)}
        flow = types.SimpleNamespace(is_closing=lambda: False, get_extra_info=metadata.get)
        client.writer = flow
        options = {"listener_hosts": {"127.0.0.1", "::1"}, "listener_port": 15060}
        for transport in ("TCP", "TLS"):
            client.signaling_transport = invite.signaling_transport = transport
            self.assertTrue(client.matches_local_invite_source(invite, **options))
        client.signaling_transport = invite.signaling_transport = "TCP"
        for field, forged in (("call_id", "another-call"), ("cseq", "2 INVITE"),
                ("source_port", 15101), ("source_host", "127.0.0.2"),
                ("signaling_transport", "UDP"),
                ("request_uri", sip.parse_sip_uri("sip:another@127.0.0.1:15060"))):
            with self.subTest(forged=field):
                original = getattr(invite, field)
                setattr(invite, field, forged)
                self.assertFalse(client.matches_local_invite_source(invite, **options))
                setattr(invite, field, original)
        for field, forged in (("sockname", ("127.0.0.2", 15100)),
                ("peername", ("192.0.2.10", 15060)), ("peername", ("127.0.0.1", 15061))):
            with self.subTest(socket_metadata=field, value=forged):
                original = metadata[field]
                metadata[field] = forged
                self.assertFalse(client.matches_local_invite_source(invite, **options))
                metadata[field] = original
        client.writer = types.SimpleNamespace(is_closing=lambda: True, get_extra_info=metadata.get)
        self.assertFalse(client.matches_local_invite_source(invite, **options))
        client.writer = flow
        client._closed = True
        self.assertFalse(client.matches_local_invite_source(invite, **options))
        client._closed = False
        client._invite_transaction_active = False
        self.assertFalse(client.matches_local_invite_source(invite, **options))
        client._invite_transaction_active = True
        client.signaling_transport = invite.signaling_transport = "UDP"
        client.transport = flow
        metadata["sockname"] = ("0.0.0.0", 15100)
        self.assertTrue(client.matches_local_invite_source(invite, **options))
        client._resolved_signaling_target = ("192.0.2.10", 15060)
        self.assertFalse(client.matches_local_invite_source(invite, **options))

    def test_browser_audio_message_budget_reserves_renegotiable_encoder_pcm(self):
        view = _load_audio_ws_runtime_module()
        self.assertEqual(view._browser_audio_message_limit(None), 4096)
        for encoding, rate, channels, duration in (
            ("OPUS", 48000, 2, 2.5),
            ("OPUS", 48000, 2, 60),
            ("L16", 16000, 1, 20),
            ("L16", 48000, 2, 60),
            ("L24", 48000, 2, 20),
        ):
            with self.subTest(encoding=encoding, duration=duration):
                frame = sdp.RtpPcmFormat(96, encoding, rate, channels, duration)
                session = view._SoftphoneMediaSession(
                    call_id="budget", local_rtp_port=40000, remote_rtp_host="",
                    remote_rtp_port=0, send_format=frame, recv_format=frame,
                )
                edge = view.plan_browser_audio(frame, frame)
                self.assertEqual((edge.microphone.sample_rate, edge.microphone.frame_ms), (48000, 10))
                self.assertEqual(frame.frame_ms, duration)
                self.assertEqual(edge.microphone.nominal_frame_samples, 480)
                self.assertGreaterEqual(view._browser_audio_message_limit(session), edge.microphone.nominal_frame_bytes + 1)
                # One 10 ms capture quantum fits every supported PCM width and
                # both channels, including a codec switch on the same socket.
                self.assertLessEqual(view._browser_audio_message_limit(session), 4096)
        session.send_format=sdp.RtpPcmFormat(96,"L16",48000,1,10)
        before_claim=view._browser_audio_message_limit(session)
        session.send_format=sdp.RtpPcmFormat(98,"OPUS",48000,2,60)
        self.assertEqual(before_claim,view._browser_audio_message_limit(session))
        self.assertGreaterEqual(before_claim,view.plan_browser_audio(session.send_format,session.recv_format).microphone.nominal_frame_bytes+1)
        session.local_rtp_port=0
        self.assertEqual(view._browser_audio_message_limit(session),4096)
        session.local_rtp_port=40000
        frame_port = _load_intercom_module("frame_audio_port")
        pcm_format = audio_format.AudioFormat(16000, audio_format.PcmFormat.S16LE, 1, 20)
        session.frame_audio = frame_port.FrameAudioPort(input_format=pcm_format, output_format=pcm_format)
        self.assertEqual(view._browser_audio_message_limit(session),4096)

    async def test_browser_playout_plc_fades_out_and_recovers_without_a_step(self) -> None:
        audio_frames = _load_intercom_module("audio_ws_frames")
        pcm = b"".join(
            int(12000).to_bytes(2, "little", signed=True) for _ in range(160)
        )

        concealed = audio_frames._conceal_pcm_frame(pcm, len(pcm))
        concealed_samples = [
            int.from_bytes(concealed[index : index + 2], "little", signed=True)
            for index in range(0, len(concealed), 2)
        ]
        self.assertLess(concealed_samples[-1], 100)
        self.assertTrue(
            all(
                left >= right
                for left, right in zip(concealed_samples, concealed_samples[1:])
            )
        )

        recovered = audio_frames._fade_in_pcm_frame(pcm, 32)
        recovered_samples = [
            int.from_bytes(recovered[index : index + 2], "little", signed=True)
            for index in range(0, 64, 2)
        ]
        self.assertLess(recovered_samples[0], 500)
        self.assertEqual(recovered_samples[-1], 12000)

    def test_vp8_loss_keeps_complete_frames_flowing(self) -> None:
        video = _load_video_ws_runtime_module()

        self.assertFalse(
            video._video_loss_requires_key_frame(  # noqa: SLF001
                "VP8", receive_transcoding=False
            )
        )
        self.assertTrue(
            video._video_loss_requires_key_frame(  # noqa: SLF001
                "H264", receive_transcoding=False
            )
        )
        self.assertTrue(
            video._video_loss_requires_key_frame(  # noqa: SLF001
                "VP8", receive_transcoding=True
            )
        )

    async def test_dialog_requests_remain_serialized_with_a_queued_writer(self) -> None:
        client = object.__new__(sip_client.SipCallClient)
        client._dialog_request_lock = asyncio.Lock()  # noqa: SLF001
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        second_entered = asyncio.Event()
        release_second = asyncio.Event()

        async def first() -> None:
            async with client._dialog_writer():  # noqa: SLF001
                first_entered.set()
                await release_first.wait()

        async def second() -> None:
            async with client._dialog_writer():  # noqa: SLF001
                second_entered.set()
                await release_second.wait()

        first_task = asyncio.create_task(first())
        await first_entered.wait()
        second_task = asyncio.create_task(second())
        await asyncio.sleep(0)
        self.assertFalse(second_entered.is_set())
        release_first.set()
        await second_entered.wait()
        self.assertTrue(client._dialog_request_lock.locked())  # noqa: SLF001
        release_second.set()
        await asyncio.gather(first_task, second_task)
        self.assertFalse(client._dialog_request_lock.locked())  # noqa: SLF001

    async def test_rfc5168_keyframe_request_uses_in_dialog_info(self) -> None:
        client = object.__new__(sip_client.SipCallClient)
        response = sip.SipMessage(status_code=200, reason="OK")
        client._send_in_dialog_request = unittest.mock.AsyncMock(  # type: ignore[method-assign] # noqa: SLF001
            return_value=response
        )

        accepted = await client.request_video_keyframe()

        self.assertTrue(accepted)
        request = client._send_in_dialog_request.await_args  # type: ignore[attr-defined] # noqa: SLF001
        self.assertEqual(request.args, ("INFO",))
        self.assertEqual(
            request.kwargs["content_type"],
            "application/media_control+xml",
        )
        self.assertIn(b"<picture_fast_update/>", request.kwargs["body"])

    async def test_rfc5168_keyframe_request_rejects_non_success_response(self) -> None:
        client = object.__new__(sip_client.SipCallClient)
        client._send_in_dialog_request = unittest.mock.AsyncMock(  # type: ignore[method-assign] # noqa: SLF001
            return_value=sip.SipMessage(status_code=415, reason="Unsupported Media Type")
        )

        self.assertFalse(await client.request_video_keyframe())

    async def test_client_dtmf_info_uses_owned_dialog_transaction(self) -> None:
        client = object.__new__(sip_client.SipCallClient)
        client._send_in_dialog_request = unittest.mock.AsyncMock(  # type: ignore[method-assign] # noqa: SLF001
            return_value=sip.SipMessage(status_code=200, reason="OK")
        )

        self.assertTrue(await client.send_dtmf_info("#"))

        request = client._send_in_dialog_request.await_args  # type: ignore[attr-defined] # noqa: SLF001
        self.assertEqual(request.args, ("INFO",))
        self.assertEqual(request.kwargs["content_type"], "application/dtmf-relay")
        self.assertEqual(request.kwargs["body"], b"Signal=#\r\nDuration=160\r\n")

    async def test_listener_rfc5168_keyframe_request_uses_dialog_info(self) -> None:
        endpoint = object.__new__(sip_listener.SipUdpEndpoint)
        endpoint.active_dialogs = {"incoming": object()}
        response = sip.SipMessage(status_code=200, reason="OK")
        endpoint._send_dialog_request = unittest.mock.AsyncMock(  # type: ignore[method-assign] # noqa: SLF001
            return_value=response
        )

        accepted = await endpoint.request_video_keyframe("incoming")

        self.assertTrue(accepted)
        request = endpoint._send_dialog_request.await_args  # type: ignore[attr-defined] # noqa: SLF001
        self.assertEqual(
            request.args[:3],
            ("incoming", endpoint.active_dialogs["incoming"], "INFO"),
        )
        self.assertEqual(
            request.kwargs["content_type"], "application/media_control+xml"
        )
        self.assertEqual(
            request.kwargs["body"], sip.RFC5168_PICTURE_FAST_UPDATE_BODY
        )

    async def test_listener_dtmf_info_uses_owned_dialog_transaction(self) -> None:
        endpoint = object.__new__(sip_listener.SipUdpEndpoint)
        endpoint.active_dialogs = {"incoming": object()}
        endpoint._send_dialog_request = unittest.mock.AsyncMock(  # type: ignore[method-assign] # noqa: SLF001
            return_value=sip.SipMessage(status_code=200, reason="OK")
        )

        self.assertTrue(await endpoint.send_dtmf_info("incoming", "5"))

        request = endpoint._send_dialog_request.await_args  # type: ignore[attr-defined] # noqa: SLF001
        self.assertEqual(
            request.args[:3],
            ("incoming", endpoint.active_dialogs["incoming"], "INFO"),
        )
        self.assertEqual(request.kwargs["content_type"], "application/dtmf-relay")
        self.assertEqual(request.kwargs["body"], b"Signal=5\r\nDuration=160\r\n")

    async def test_endpoint_manager_routes_keyframe_request_to_dialog_owner(self) -> None:
        owner = types.SimpleNamespace(
            active_dialogs={"incoming": object()},
            request_video_keyframe=unittest.mock.AsyncMock(return_value=True),
        )
        manager = object.__new__(sip_endpoint.SipEndpointManager)
        manager._dialog_endpoints = lambda: iter((owner,))  # type: ignore[method-assign] # noqa: SLF001

        self.assertTrue(await manager.async_request_video_keyframe("incoming"))
        owner.request_video_keyframe.assert_awaited_once_with("incoming")

    async def test_endpoint_manager_routes_dtmf_info_to_dialog_owner(self) -> None:
        owner = types.SimpleNamespace(
            active_dialogs={"incoming": object()},
            send_dtmf_info=unittest.mock.AsyncMock(return_value=True),
        )
        manager = object.__new__(sip_endpoint.SipEndpointManager)
        manager._dialog_endpoints = lambda: iter((owner,))  # type: ignore[method-assign] # noqa: SLF001

        self.assertTrue(await manager.async_send_dtmf_info("incoming", "7"))
        owner.send_dtmf_info.assert_awaited_once_with("incoming", "7", duration_ms=160)

    async def test_endpoint_manager_waits_for_owned_bye_and_preserves_other_dialog(self) -> None:
        sent = asyncio.Queue()
        peer = ("192.0.2.20", 5060)
        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.10", local_rtp_port=40000,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 20)],
            on_invite=lambda _: None,
            send_override=lambda raw, addr: not sent.put_nowait((raw, addr)),
        )
        for identity in ("parked", "unrelated"):
            request = sip.parse_message(sip.build_request("INVITE", "sip:700@192.0.2.10", [
                ("Via", f"SIP/2.0/UDP 192.0.2.20:5060;branch=z9hG4bK-{identity}"),
                ("From", "<sip:desk@192.0.2.20>;tag=remote"),
                ("To", "<sip:700@192.0.2.10>"),
                ("Contact", "<sip:desk@192.0.2.20:5060>"),
                ("Call-ID", identity), ("CSeq", "1 INVITE"),
            ]))
            endpoint.active_dialogs[identity] = sip_listener._ActiveDialog(request, peer, "local", 2, "UDP")
        manager = object.__new__(sip_endpoint.SipEndpointManager)
        manager._dialog_endpoints = lambda: iter((endpoint,))
        self.assertFalse(await manager.async_send_bye())
        self.assertFalse(await manager.async_send_bye("missing"))
        self.assertTrue(sent.empty())
        task = asyncio.create_task(manager.async_send_bye("parked"))
        try:
            raw, address = await asyncio.wait_for(sent.get(), 1)
            bye = sip.parse_message(raw)
            self.assertEqual((bye.method, bye.header("Call-ID"), address), ("BYE", "parked", peer))
            self.assertFalse(task.done())
            self.assertIn("parked", endpoint.active_dialogs)
            response = sip.build_response(200, "OK", [
                (name, bye.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")
            ])
            await endpoint._handle_datagram(response, peer)
            self.assertTrue(await asyncio.wait_for(task, 1))
            self.assertEqual(set(endpoint.active_dialogs), {"unrelated"})
            self.assertFalse(await manager.async_send_bye("parked"))
            self.assertTrue(sent.empty())
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            endpoint.active_dialogs.clear()

    async def test_rfc5168_keyframe_request_uses_dialog_route_and_cseq(self) -> None:
        sent: list[tuple[bytes, tuple[str, int]]] = []
        pcm = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        client.transport = types.SimpleNamespace(
            sendto=lambda data, addr: sent.append((data, addr)),
            close=lambda: None,
        )
        client.dialog_ids.remote_tag = "remote"
        client.dialog = sip_client.SipDialog(
            target="peer",
            remote_host="127.0.0.2",
            remote_sip_port=5060,
            remote_rtp_host="127.0.0.2",
            remote_rtp_port=42000,
            local_rtp_port=41000,
            call_id=client.dialog_ids.call_id,
            remote_tag="remote",
            local_uri="sip:HA@127.0.0.1:5060",
            remote_uri="sip:peer@127.0.0.2:5060",
            send_format=pcm,
            recv_format=pcm,
            remote_target_uri="sip:peer@127.0.0.2:5060",
            route_set=("sip:proxy@127.0.0.3:5070;lr",),
        )

        dialog_reader = asyncio.create_task(client.wait_for_dialog_termination())
        await asyncio.sleep(0)
        owner = asyncio.create_task(client.request_video_keyframe(timeout=0.5))
        info = await self._wait_for_sent_request(sent, "INFO")
        self.assertEqual(info.header("CSeq"), "2 INFO")
        self.assertEqual(info.header("Route"), "sip:proxy@127.0.0.3:5070;lr")
        self.assertEqual(info.header("Content-Type"), "application/media_control+xml")
        client.queue.put_nowait(
            (
                sip.build_response(
                    200,
                    "OK",
                    [
                        *(("Via", value) for value in info.header_values("Via")),
                        ("From", info.header("From")),
                        ("To", info.header("To")),
                        ("Call-ID", info.header("Call-ID")),
                        ("CSeq", info.header("CSeq")),
                    ],
                ),
                ("127.0.0.3", 5070),
            )
        )
        self.assertTrue(await owner)
        dialog_reader.cancel()
        await asyncio.gather(dialog_reader, return_exceptions=True)

    @staticmethod
    async def _wait_for_sent_request(
        sent: list[tuple[bytes, tuple[str, int]]],
        method: str,
    ) -> sip.SipMessage:
        for _ in range(100):
            for raw, _addr in sent:
                message = sip.parse_message(raw)
                if message.method == method:
                    return message
            await asyncio.sleep(0)
        raise AssertionError(f"SIP {method} was not sent")

    async def test_client_acks_and_terminates_each_losing_proxy_fork(self) -> None:
        class Transport:
            def __init__(self) -> None:
                self.sent: list[tuple[bytes, tuple[str, int]]] = []

            def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
                self.sent.append((data, addr))

        client = sip_client.SipCallClient(
            local_ip="192.0.2.10",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        transport = Transport()
        client.transport = transport  # type: ignore[assignment]
        client._pending_remote_host = "192.0.2.20"
        client._pending_remote_sip_port = 5060
        client._pending_local_uri = "sip:HA@192.0.2.10:5060"
        client._pending_remote_uri = "sip:phone@192.0.2.20:5060"
        client.dialog_ids.remote_tag = "winner"
        client.dialog = types.SimpleNamespace(
            remote_host="192.0.2.20",
            remote_sip_port=5060,
            remote_target_uri="sip:winner@192.0.2.21:5070",
            remote_uri=client._pending_remote_uri,
            local_uri=client._pending_local_uri,
            route_set=(),
        )  # type: ignore[assignment]
        losing = sip.parse_message(
            sip.build_response(
                200,
                "OK",
                [
                    (
                        "Via",
                        "SIP/2.0/UDP 192.0.2.10:5060;branch="
                        f"{client.dialog_ids.branch}",
                    ),
                    (
                        "From",
                        f"<sip:HA@192.0.2.10>;tag={client.dialog_ids.local_tag}",
                    ),
                    ("To", "<sip:phone@192.0.2.20>;tag=loser"),
                    ("Contact", "<sip:loser@192.0.2.22:5080>"),
                    ("Call-ID", client.dialog_ids.call_id),
                    ("CSeq", f"{client._invite_cseq} INVITE"),
                ],
            )
        )

        self.assertTrue(client._ack_retransmitted_invite_2xx(losing))
        self.assertTrue(client._ack_retransmitted_invite_2xx(losing))
        first_bye = await self._wait_for_sent_request(transport.sent, "BYE")
        for _ in range(100):
            byes = [
                sip.parse_message(raw)
                for raw, _addr in transport.sent
                if sip.parse_message(raw).method == "BYE"
            ]
            if len(byes) >= 2:
                break
            await asyncio.sleep(0.01)
        self.assertGreaterEqual(len(byes), 2)
        client.queue.put_nowait(
            (
                sip.build_response(
                    200,
                    "OK",
                    [
                        *(("Via", value) for value in first_bye.header_values("Via")),
                        ("From", first_bye.header("From")),
                        ("To", first_bye.header("To")),
                        ("Call-ID", first_bye.header("Call-ID")),
                        ("CSeq", first_bye.header("CSeq")),
                    ],
                ),
                ("192.0.2.22", 5080),
            )
        )
        await asyncio.gather(*tuple(client._exceptional_bye_tasks))

        requests = [sip.parse_message(raw) for raw, _addr in transport.sent]
        self.assertEqual(
            [request.method for request in requests],
            ["ACK", "ACK", "BYE", "BYE"],
        )
        self.assertEqual(
            [sip.extract_tag(request.header("To")) for request in requests],
            ["loser", "loser", "loser", "loser"],
        )
        self.assertEqual(client.dialog_ids.remote_tag, "winner")

    async def test_listener_retransmits_reliable_ringing_until_matching_prack(
        self,
    ) -> None:
        sent: list[bytes] = []
        repeated = asyncio.Event()
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        offer = sdp.build_offer("192.0.2.10", "192.0.2.10", 41000, [fmt]).encode()

        def capture(data: bytes, _addr: tuple[str, int]) -> bool:
            sent.append(data)
            if sum(
                sip.parse_message(raw).status_code == 180 for raw in sent
            ) >= 2:
                repeated.set()
            return True

        async def on_invite(_invite):
            return sip_listener.SipInviteResult(180, "Ringing", defer_final=True)

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.20",
            local_sip_port=5060,
            local_rtp_port=42000,
            supported_formats=[fmt],
            on_invite=on_invite,
            send_override=capture,
        )
        invite = sip.build_request(
            "INVITE",
            "sip:Casa@192.0.2.20:5060",
            [
                ("Via", "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bKrel"),
                ("From", "<sip:test@192.0.2.10>;tag=remote"),
                ("To", "<sip:Casa@192.0.2.20>"),
                ("Contact", "<sip:test@192.0.2.10:5060>"),
                ("Call-ID", "reliable-ringing"),
                ("CSeq", "1 INVITE"),
                ("Supported", "100rel"),
                ("Content-Type", "application/sdp"),
            ],
            offer,
        )
        addr = ("192.0.2.10", 5060)
        try:
            with (
                patch.object(sip_server_invite, "_SIP_T1", 0.005),
                patch.object(sip_server_invite, "_INVITE_2XX_TIMEOUT", 0.1),
            ):
                await endpoint._handle_datagram(invite, addr)
                await asyncio.wait_for(repeated.wait(), timeout=0.1)
                ringing = next(
                    message
                    for raw in sent
                    if (message := sip.parse_message(raw)).status_code == 180
                )
                self.assertIn("100rel", sip.option_tags(ringing, "Require"))
                wrong_prack = sip.build_request(
                    "PRACK",
                    "sip:Casa@192.0.2.20:5060",
                    [
                        ("Via", "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bKwrong"),
                        ("From", "<sip:test@192.0.2.10>;tag=remote"),
                        ("To", ringing.header("To")),
                        ("Call-ID", "reliable-ringing"),
                        ("CSeq", "2 PRACK"),
                        ("RAck", "999 1 INVITE"),
                    ],
                )
                await endpoint._handle_datagram(wrong_prack, addr)
                self.assertEqual(sip.parse_message(sent[-1]).status_code, 481)
                self.assertIn("reliable-ringing", endpoint._reliable_provisionals)
                prack = sip.build_request(
                    "PRACK",
                    "sip:Casa@192.0.2.20:5060",
                    [
                        ("Via", "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bKprack"),
                        ("From", "<sip:test@192.0.2.10>;tag=remote"),
                        ("To", f"<sip:Casa@192.0.2.20>;tag={sip.extract_tag(ringing.header('To'))}"),
                        ("Call-ID", "reliable-ringing"),
                        ("CSeq", "2 PRACK"),
                        ("RAck", f"{ringing.header('RSeq')} 1 INVITE"),
                    ],
                )
                await endpoint._handle_datagram(prack, addr)
                count = len(sent)
                await asyncio.sleep(0.02)

                self.assertEqual(sip.parse_message(sent[count - 1]).status_code, 200)
                self.assertEqual(len(sent), count)
                self.assertNotIn("reliable-ringing", endpoint._reliable_provisionals)
        finally:
            endpoint.cancel_request_tasks()

    async def test_listener_relays_in_dialog_refer_with_notify_outcome(self) -> None:
        sent: list[bytes] = []
        handled: list[tuple[str, sip_transfer.SipReferTarget]] = []

        async def on_refer(call_id, target):
            handled.append((call_id, target))
            return 200

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.20",
            local_sip_port=5060,
            local_rtp_port=42000,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 20)],
            on_invite=lambda _invite: None,  # type: ignore[arg-type]
            on_refer=on_refer,
            send_override=lambda data, _addr: not sent.append(data),
        )
        call_id = "listener-refer"
        addr = ("192.0.2.10", 5060)
        invite = sip.parse_message(
            sip.build_request(
                "INVITE",
                "sip:Casa@192.0.2.20:5060",
                [
                    ("Via", "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bKinvite"),
                    ("From", "<sip:desk@192.0.2.10>;tag=remote"),
                    ("To", "<sip:Casa@192.0.2.20>"),
                    ("Contact", "<sip:desk@192.0.2.10:5060>"),
                    ("Call-ID", call_id),
                    ("CSeq", "1 INVITE"),
                ],
            )
        )
        endpoint.active_dialogs[call_id] = sip_listener._ActiveDialog(
            request=invite,
            addr=addr,
            to_tag="local",
            cseq=1,
            transport="UDP",
            remote_target_uri="sip:desk@192.0.2.10:5060",
            remote_uri="sip:desk@192.0.2.10:5060",
        )
        refer = sip.build_request(
            "REFER",
            "sip:Casa@192.0.2.20:5060",
            [
                ("Via", "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bKrefer"),
                ("From", "<sip:desk@192.0.2.10>;tag=remote"),
                ("To", "<sip:Casa@192.0.2.20>;tag=local"),
                ("Call-ID", call_id),
                ("CSeq", "2 REFER"),
                ("Refer-To", "<sip:427@example.test>"),
            ],
        )

        await endpoint._handle_datagram(refer, addr)
        self.assertEqual(sip.parse_message(sent[0]).status_code, 200)
        for notify_count, expected in enumerate((100, 200), start=1):
            for _ in range(100):
                notifications = [
                    message
                    for raw in sent
                    if (message := sip.parse_message(raw)).method == "NOTIFY"
                ]
                if len(notifications) >= notify_count:
                    notify = notifications[-1]
                    break
                await asyncio.sleep(0)
            else:
                raise AssertionError("expected listener NOTIFY was not sent")
            self.assertEqual(sip_transfer.parse_sipfrag_status(notify.body), expected)
            response = sip.build_response(
                200,
                "OK",
                [
                    *(('Via', value) for value in notify.header_values("Via")),
                    ("From", notify.header("From")),
                    ("To", notify.header("To")),
                    ("Call-ID", notify.header("Call-ID")),
                    ("CSeq", notify.header("CSeq")),
                ],
            )
            await endpoint._handle_datagram(response, addr)
        dialog = endpoint.active_dialogs[call_id]
        assert dialog.refer_task is not None
        await dialog.refer_task

        self.assertEqual(
            handled,
            [(call_id, sip_transfer.SipReferTarget("sip:427@example.test"))],
        )
        endpoint.cancel_request_tasks()

    async def test_listener_delays_final_after_reliable_early_answer(self) -> None:
        sent: list[bytes] = []
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        rtp_format = sdp.audio_format_to_rtp(fmt, 96)
        offer = sdp.build_offer("192.0.2.10", "192.0.2.10", 41000, [fmt])
        answer = sdp.build_answer_directional(
            "192.0.2.20",
            "192.0.2.20",
            42000,
            rtp_format,
            rtp_format,
            remote_sdp=offer,
        )

        async def on_invite(_invite):
            nonlocal answer
            answer = _chosen_answer(_invite, endpoint.local_ip, endpoint.local_rtp_port)
            return sip_listener.SipInviteResult(
                183,
                "Session Progress",
                answer_sdp=answer,
                media_contract=_invite,
                defer_final=True,
            )

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.20",
            local_rtp_port=42000,
            supported_formats=[fmt],
            on_invite=on_invite,
            send_override=lambda data, _addr: not sent.append(data),
        )
        invite = sip.build_request(
            "INVITE",
            "sip:Casa@192.0.2.20",
            [
                ("Via", "SIP/2.0/UDP 192.0.2.10;branch=z9hG4bKearly"),
                ("From", "<sip:test@192.0.2.10>;tag=remote"),
                ("To", "<sip:Casa@192.0.2.20>"),
                ("Call-ID", "reliable-early-answer"),
                ("CSeq", "1 INVITE"),
                ("Supported", "100rel"),
                ("Content-Type", "application/sdp"),
            ],
            offer.encode(),
        )
        addr = ("192.0.2.10", 5060)
        try:
            await endpoint._handle_datagram(invite, addr)
            progress = sip.parse_message(sent[-1])
            self.assertEqual(progress.status_code, 183)
            self.assertTrue(
                endpoint.send_final_response(
                    "reliable-early-answer",
                    200,
                    "OK",
                    answer_sdp=answer,
                )
            )
            self.assertNotEqual(sip.parse_message(sent[-1]).status_code, 200)
            prack = sip.build_request(
                "PRACK",
                "sip:Casa@192.0.2.20",
                [
                    ("Via", "SIP/2.0/UDP 192.0.2.10;branch=z9hG4bKprackearly"),
                    ("From", "<sip:test@192.0.2.10>;tag=remote"),
                    ("To", progress.header("To")),
                    ("Call-ID", "reliable-early-answer"),
                    ("CSeq", "2 PRACK"),
                    ("RAck", f"{progress.header('RSeq')} 1 INVITE"),
                ],
            )
            await endpoint._handle_datagram(prack, addr)

            self.assertEqual(
                [sip.parse_message(raw).status_code for raw in sent[-2:]],
                [200, 200],
            )
            self.assertIn("reliable-early-answer", endpoint.active_dialogs)
        finally:
            endpoint.cancel_request_tasks()

    async def test_client_pracks_reliable_ringing_before_returning_progress(
        self,
    ) -> None:
        sent: list[tuple[bytes, tuple[str, int]]] = []
        client = sip_client.SipCallClient(
            local_ip="192.0.2.10",
            local_name="Casa",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        client.transport = types.SimpleNamespace(
            sendto=lambda data, addr: sent.append((data, addr)),
            close=lambda: None,
        )
        invite_task = asyncio.create_task(
            client.invite(
                target="P4",
                remote_host="192.0.2.20",
                remote_sip_port=5060,
                request_uri="sip:P4@192.0.2.20:5060",
            )
        )
        invite = await self._wait_for_sent_request(sent, "INVITE")
        ringing = sip.build_response(
            180,
            "Ringing",
            [
                *(("Via", value) for value in invite.header_values("Via")),
                ("From", invite.header("From")),
                ("To", f"{invite.header('To')};tag=remote"),
                ("Contact", "<sip:P4@192.0.2.20:5060>"),
                ("Call-ID", invite.header("Call-ID")),
                ("CSeq", invite.header("CSeq")),
                ("Require", "100rel"),
                ("RSeq", "101"),
            ],
        )
        client.queue.put_nowait((ringing, ("192.0.2.20", 5060)))
        prack = await self._wait_for_sent_request(sent, "PRACK")
        self.assertEqual(prack.header("RAck"), "101 1 INVITE")
        client.queue.put_nowait(
            (
                sip.build_response(
                    200,
                    "OK",
                    [
                        *(("Via", value) for value in prack.header_values("Via")),
                        ("From", prack.header("From")),
                        ("To", prack.header("To")),
                        ("Call-ID", prack.header("Call-ID")),
                        ("CSeq", prack.header("CSeq")),
                    ],
                ),
                ("192.0.2.20", 5060),
            )
        )

        self.assertEqual(await asyncio.wait_for(invite_task, timeout=0.2), "ringing")
        client.queue.put_nowait(
            (
                sip.build_response(
                    487,
                    "Request Terminated",
                    [
                        *(("Via", value) for value in invite.header_values("Via")),
                        ("From", invite.header("From")),
                        ("To", f"{invite.header('To')};tag=remote"),
                        ("Call-ID", invite.header("Call-ID")),
                        ("CSeq", invite.header("CSeq")),
                    ],
                ),
                ("192.0.2.20", 5060),
            )
        )
        self.assertNotEqual(await client.wait_for_final(timeout=0.2), "timeout")
        await client.close()

    async def test_reliable_early_answer_is_committed_by_bodyless_final(self) -> None:
        sent: list[tuple[bytes, tuple[str, int]]] = []
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        rtp_format = sdp.audio_format_to_rtp(fmt, 96)
        client = sip_client.SipCallClient(
            local_ip="192.0.2.10",
            local_name="Casa",
            local_sip_port=5060,
            local_rtp_port=41000,
            supported_formats=[fmt],
        )
        client.transport = types.SimpleNamespace(
            sendto=lambda data, addr: sent.append((data, addr)),
            close=lambda: None,
        )
        invite_task = asyncio.create_task(
            client.invite(
                target="P4",
                remote_host="192.0.2.20",
                remote_sip_port=5060,
                request_uri="sip:P4@192.0.2.20:5060",
            )
        )
        invite = await self._wait_for_sent_request(sent, "INVITE")
        common_headers = [
            *(("Via", value) for value in invite.header_values("Via")),
            ("From", invite.header("From")),
            ("To", f"{invite.header('To')};tag=remote"),
            ("Contact", "<sip:P4@192.0.2.20:5060>"),
            ("Call-ID", invite.header("Call-ID")),
            ("CSeq", invite.header("CSeq")),
        ]
        early_answer = sdp.build_answer_directional(
            "192.0.2.20",
            "192.0.2.20",
            42000,
            rtp_format,
            rtp_format,
            remote_sdp=invite.body.decode(),
        ).encode()
        client.queue.put_nowait(
            (
                sip.build_response(
                    183,
                    "Session Progress",
                    [
                        *common_headers,
                        ("Require", "100rel"),
                        ("RSeq", "201"),
                        ("Content-Type", "application/sdp"),
                    ],
                    early_answer,
                ),
                ("192.0.2.20", 5060),
            )
        )
        prack = await self._wait_for_sent_request(sent, "PRACK")
        client.queue.put_nowait(
            (
                sip.build_response(
                    200,
                    "OK",
                    [
                        *(("Via", value) for value in prack.header_values("Via")),
                        ("From", prack.header("From")),
                        ("To", prack.header("To")),
                        ("Call-ID", prack.header("Call-ID")),
                        ("CSeq", prack.header("CSeq")),
                    ],
                ),
                ("192.0.2.20", 5060),
            )
        )
        self.assertEqual(await asyncio.wait_for(invite_task, timeout=0.2), "ringing")
        final_task = asyncio.create_task(client.wait_for_final(timeout=0.2))
        client.queue.put_nowait(
            (
                sip.build_response(200, "OK", common_headers),
                ("192.0.2.20", 5060),
            )
        )

        self.assertEqual(await final_task, "in_call")
        self.assertIsNotNone(client.dialog)
        self.assertEqual(client.dialog.remote_rtp_port, 42000)
        client.dialog = None
        await client.close()

    async def test_proxy_fork_commits_early_media_by_remote_dialog_tag(self) -> None:
        sent: list[tuple[bytes, tuple[str, int]]] = []
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        rtp_format = sdp.audio_format_to_rtp(fmt, 96)
        client = sip_client.SipCallClient(
            local_ip="192.0.2.10",
            local_name="Casa",
            local_sip_port=5060,
            local_rtp_port=41000,
            supported_formats=[fmt],
        )
        client.transport = types.SimpleNamespace(
            sendto=lambda data, addr: sent.append((data, addr)),
            close=lambda: None,
        )
        invite_task = asyncio.create_task(
            client.invite(
                target="group",
                remote_host="192.0.2.20",
                remote_sip_port=5060,
                request_uri="sip:group@192.0.2.20:5060",
            )
        )
        invite = await self._wait_for_sent_request(sent, "INVITE")

        def progress(tag: str, rseq: int, rtp_port: int) -> bytes:
            answer = sdp.build_answer_directional(
                "192.0.2.20",
                "192.0.2.20",
                rtp_port,
                rtp_format,
                rtp_format,
                remote_sdp=invite.body.decode(),
            ).encode()
            return sip.build_response(
                183,
                "Session Progress",
                [
                    *(('Via', value) for value in invite.header_values("Via")),
                    ("From", invite.header("From")),
                    ("To", f"{invite.header('To')};tag={tag}"),
                    ("Contact", f"<sip:{tag}@192.0.2.20:5060>"),
                    ("Call-ID", invite.header("Call-ID")),
                    ("CSeq", invite.header("CSeq")),
                    ("Require", "100rel"),
                    ("RSeq", str(rseq)),
                    ("Content-Type", "application/sdp"),
                ],
                answer,
            )

        async def acknowledge_latest_prack(expected_count: int) -> sip.SipMessage:
            for _ in range(100):
                pracks = [
                    message
                    for raw, _addr in sent
                    if (message := sip.parse_message(raw)).method == "PRACK"
                ]
                if len(pracks) >= expected_count:
                    prack = pracks[-1]
                    client.queue.put_nowait(
                        (
                            sip.build_response(
                                200,
                                "OK",
                                [
                                    *(('Via', value) for value in prack.header_values("Via")),
                                    ("From", prack.header("From")),
                                    ("To", prack.header("To")),
                                    ("Call-ID", prack.header("Call-ID")),
                                    ("CSeq", prack.header("CSeq")),
                                ],
                            ),
                            ("192.0.2.20", 5060),
                        )
                    )
                    return prack
                await asyncio.sleep(0)
            raise AssertionError("expected PRACK was not sent")

        client.queue.put_nowait((progress("branch-a", 101, 42000), ("192.0.2.20", 5060)))
        await acknowledge_latest_prack(1)
        self.assertEqual(await asyncio.wait_for(invite_task, timeout=0.2), "ringing")

        final_task = asyncio.create_task(client.wait_for_final(timeout=0.2))
        client.queue.put_nowait((progress("branch-b", 201, 43000), ("192.0.2.20", 5060)))
        await acknowledge_latest_prack(2)
        client.queue.put_nowait(
            (
                sip.build_response(
                    200,
                    "OK",
                    [
                        *(('Via', value) for value in invite.header_values("Via")),
                        ("From", invite.header("From")),
                        ("To", f"{invite.header('To')};tag=branch-b"),
                        ("Contact", "<sip:branch-b@192.0.2.20:5060>"),
                        ("Call-ID", invite.header("Call-ID")),
                        ("CSeq", invite.header("CSeq")),
                    ],
                ),
                ("192.0.2.20", 5060),
            )
        )

        self.assertEqual(await final_task, "in_call")
        self.assertEqual(client.dialog_ids.remote_tag, "branch-b")
        self.assertEqual(client.dialog.remote_tag, "branch-b")
        self.assertEqual(client.dialog.remote_rtp_port, 43000)
        client.dialog = None
        await client.close()

    async def test_listener_rejects_too_short_session_interval_before_routing(
        self,
    ) -> None:
        sent: list[bytes] = []
        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.20",
            local_sip_port=5060,
            local_rtp_port=42000,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 20)],
            on_invite=lambda _: self.fail("short timer reached call routing"),
            send_override=lambda data, _addr: not sent.append(data),
        )
        invite = sip.build_request(
            "INVITE",
            "sip:Casa@192.0.2.20:5060",
            [
                ("Via", "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bKshort"),
                ("From", "<sip:test@192.0.2.10>;tag=remote"),
                ("To", "<sip:Casa@192.0.2.20>"),
                ("Call-ID", "short-session"),
                ("CSeq", "1 INVITE"),
                ("Supported", "timer"),
                ("Session-Expires", "60;refresher=uac"),
            ],
        )

        await endpoint._handle_datagram(invite, ("192.0.2.10", 5060))

        response = sip.parse_message(sent[-1])
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.header("Min-SE"), "90")

    async def test_listener_sends_rfc4916_identity_after_initial_ack(self) -> None:
        sent: list[tuple[bytes, tuple[str, int]]] = []
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.20",
            local_sip_port=5060,
            local_rtp_port=42000,
            supported_formats=[fmt],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            send_override=lambda data, addr: not sent.append((data, addr)),
        )
        request = sip.parse_message(
            sip.build_request(
                "INVITE",
                "sip:427@192.0.2.20:5060",
                [
                    ("Via", "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bKinvite"),
                    ("From", '"Casa" <sip:Casa@192.0.2.10:5060>;tag=remote'),
                    ("To", "<sip:427@192.0.2.20:5060>"),
                    ("Contact", "<sip:Casa@192.0.2.10:5060>"),
                    ("Call-ID", "connected-identity"),
                    ("CSeq", "7 INVITE"),
                    ("Supported", "timer, from-change"),
                ],
            )
        )
        dialog = sip_listener._ActiveDialog(
            request,
            ("192.0.2.10", 5060),
            "local",
            8,
            "UDP",
            remote_target_uri="sip:Casa@192.0.2.10:5060",
            connected_identity_name="Cucina",
            connected_identity_user="428",
            peer_supports_from_change=True,
        )
        dialog.invite_2xx.request = request
        dialog.invite_2xx.cseq = 7
        endpoint.active_dialogs["connected-identity"] = dialog
        ack = sip.build_request(
            "ACK",
            "sip:427@192.0.2.20:5060",
            [
                ("Via", "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bKack"),
                ("From", '"Casa" <sip:Casa@192.0.2.10:5060>;tag=remote'),
                ("To", "<sip:427@192.0.2.20:5060>;tag=local"),
                ("Call-ID", "connected-identity"),
                ("CSeq", "7 ACK"),
            ],
        )

        await endpoint._handle_datagram(ack, ("192.0.2.10", 5060))
        for _ in range(10):
            if sent:
                break
            await asyncio.sleep(0)
        self.assertTrue(sent)
        update = sip.parse_message(sent[-1][0])
        self.assertEqual(update.method, "UPDATE")
        self.assertEqual(sip.name_addr_display_name(update.header("From")), "Cucina")
        self.assertEqual(
            str(sip.parse_sip_uri(update.header("From"))),
            "sip:428@192.0.2.20:5060",
        )
        self.assertEqual(update.header("CSeq"), "1 UPDATE")
        self.assertTrue(sip.supports_option(update, "from-change"))
        response = sip.build_response(
            200,
            "OK",
            [
                *(('Via', value) for value in update.header_values("Via")),
                ("From", update.header("From")),
                ("To", update.header("To")),
                ("Call-ID", update.header("Call-ID")),
                ("CSeq", update.header("CSeq")),
            ],
        )
        await endpoint._handle_datagram(response, ("192.0.2.10", 5060))
        task = dialog.connected_identity_task
        if task is not None:
            await asyncio.wait_for(task, timeout=0.1)
        self.assertIsNone(dialog.connected_identity_task)
        endpoint.cancel_request_tasks()

    async def test_local_audio_websocket_relays_pcm_without_rtp_and_isolates_bad_frames(
        self,
    ) -> None:
        audio_ws_view = _load_audio_ws_runtime_module()
        audio_ws = _load_intercom_module("audio_ws")
        const = _load_intercom_module("const")
        from aiohttp import WSMsgType

        audio_contract = audio_format.HA_SIP_PCM_FORMATS[0]
        expected = int(audio_contract.nominal_frame_bytes)
        peer_pcm = bytes((index % 251 for index in range(expected)))
        browser_pcm = bytes((250 - (index % 251) for index in range(expected)))

        events = []
        dtmf_module = types.ModuleType(f"{audio_ws_view.__package__}.dtmf_events")
        dtmf_module.publish_dtmf_event = lambda _hass, **payload: events.append(payload)
        self.enterContext(patch.dict(sys.modules, {dtmf_module.__name__: dtmf_module}))

        class Bridge:
            @staticmethod
            def validate_media_lease(*_args):
                return True

            @staticmethod
            def require_call(_call_id):
                return types.SimpleNamespace(caller_endpoint_id="kitchen")
            def __init__(self) -> None:
                self.sent: list[bytes] = []
                self.peer_delivered = False
                self.closed = asyncio.Event()

            async def receive_audio(
                self,
                _call_id: str,
                _endpoint_id: str,
                _token: str,
            ) -> bytes:
                if not self.peer_delivered:
                    self.peer_delivered = True
                    return peer_pcm
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

            def send_audio(
                self,
                _call_id: str,
                _endpoint_id: str,
                _token: str,
                pcm: bytes,
            ) -> bool:
                self.sent.append(bytes(pcm))
                return False

            async def wait_closed(self, _call_id: str) -> None:
                await self.closed.wait()

        class WebSocket:
            def __init__(self) -> None:
                self.json: list[dict] = []
                self.binary: list[bytes] = []
                self.messages = [
                    types.SimpleNamespace(type=WSMsgType.TEXT, data='{"type":"dtmf","digit":"5"}'),
                    types.SimpleNamespace(type=WSMsgType.TEXT, data='{"type":"dtmf","digit":"X"}'),
                    types.SimpleNamespace(type=WSMsgType.TEXT, data='[]'),
                    types.SimpleNamespace(
                        type=WSMsgType.BINARY,
                        data=audio_ws.encode_audio_frame(bytes(expected + 1)),
                    ),
                    types.SimpleNamespace(
                        type=WSMsgType.BINARY,
                        data=audio_ws.encode_audio_frame(browser_pcm),
                    ),
                ]
                self.peer_frame_sent = asyncio.Event()
                self.forced_closed = False

            async def send_json(self, payload: dict) -> None:
                self.json.append(dict(payload))

            async def send_bytes(self, payload: bytes) -> None:
                self.binary.append(bytes(payload))
                self.peer_frame_sent.set()

            def force_close(self) -> None:
                self.forced_closed = True

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.messages:
                    return self.messages.pop(0)
                await self.peer_frame_sent.wait()
                raise StopAsyncIteration

        lease = types.SimpleNamespace(
            call_id="local-audio",
            endpoint_id="kitchen",
            token="lease-token",
        )
        hass = types.SimpleNamespace(
            data={const.DOMAIN: {const.CONF_DEBUG_MODE: False}},
            store={"call_id": lease.call_id, "state": "in_call",
                "caller": "Stale caller", "callee": "Stale callee"},
        )
        registry = _load_intercom_module("pbx_runtime").SipEndpointRuntime(allow_dark_sessions=True)
        endpoints = _load_intercom_module("endpoint_registry").EndpointRegistry()
        endpoints.register(_load_intercom_module("phone_endpoint").PhoneEndpoint(
            endpoint_id=lease.endpoint_id, name="Kitchen", kind="browser", availability="available"))
        registry.bind_endpoint_registry(endpoints)
        registry.upsert(lease.call_id, state="in_call", caller="Kitchen current", callee="Office current")
        registry.claim_endpoint(lease.call_id, lease.endpoint_id, role="source")
        registry.observe_leg(lease.call_id, "browser:" + lease.endpoint_id,
            role="ha_softphone", endpoint_id=lease.endpoint_id, state="in_call")
        runtime = attach_runtime(hass, registry)
        self.enterContext(patch.object(audio_ws_view, "require_runtime_data", return_value=runtime))
        bridge = Bridge()
        ws = WebSocket()

        await asyncio.wait_for(
            audio_ws_view._run_local_audio_session(hass, ws, bridge, lease),
            timeout=1,
        )

        self.assertEqual([item["digit"] for item in events], ["5"])
        self.assertEqual(events[0]["side"], "left")
        self.assertEqual((events[0]["caller"], events[0]["callee"]), ("Kitchen current", "Office current"))
        self.assertEqual(hass.store["dtmf_rx_events"], 1)
        self.assertEqual(bridge.sent, [browser_pcm])
        self.assertEqual(
            [audio_ws.decode_audio_frame(frame) for frame in ws.binary],
            [peer_pcm],
        )
        self.assertEqual(ws.json[0]["media_transport"], "local_websocket")
        self.assertEqual(ws.json[0]["audio_direction"], "sendrecv")
        self.assertEqual(hass.store["drop_payload_size"], 1)
        self.assertEqual(hass.store["ws_rx"], 1)
        self.assertEqual(hass.store["ws_tx"], 1)

    async def test_local_video_websocket_relays_access_units_and_keyframe_control(
        self,
    ) -> None:
        video_ws_view = _load_video_ws_runtime_module()
        const = _load_intercom_module("const")
        from aiohttp import WSMsgType

        peer_frame = video_ws_view._VIDEO_HEADER.pack(
            video_ws_view._VIDEO_ACCESS_UNIT,
            0,
            9000,
        ) + b"peer-vp8"
        browser_frame = video_ws_view._VIDEO_HEADER.pack(
            video_ws_view._VIDEO_ACCESS_UNIT,
            0,
            18000,
        ) + b"browser-vp8"

        class Snapshot:
            @staticmethod
            def video_direction_for(_endpoint_id: str) -> str:
                return "sendrecv"

        class Bridge:
            def __init__(self) -> None:
                self.sent: list[bytes] = []
                self.controls: list[str] = []
                self.peer_delivered = False
                self.control_delivered = False
                self.closed = asyncio.Event()

            @staticmethod
            def require_call(_call_id: str) -> Snapshot:
                return Snapshot()

            async def receive_video(
                self,
                _call_id: str,
                _endpoint_id: str,
                _token: str,
            ) -> bytes:
                if not self.peer_delivered:
                    self.peer_delivered = True
                    return peer_frame
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

            async def receive_video_control(
                self,
                _call_id: str,
                _endpoint_id: str,
                _token: str,
            ) -> str:
                if not self.control_delivered:
                    self.control_delivered = True
                    return "force_key_frame"
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

            def send_video(
                self,
                _call_id: str,
                _endpoint_id: str,
                _token: str,
                frame: bytes,
            ) -> bool:
                self.sent.append(bytes(frame))
                return False

            def send_video_control(
                self,
                _call_id: str,
                _endpoint_id: str,
                _token: str,
                control: str,
            ) -> bool:
                self.controls.append(control)
                return False

            async def wait_closed(self, _call_id: str) -> None:
                await self.closed.wait()

        class WebSocket:
            def __init__(self) -> None:
                self.json: list[dict] = []
                self.binary: list[bytes] = []
                self.messages = [
                    types.SimpleNamespace(type=WSMsgType.BINARY, data=b"bad"),
                    types.SimpleNamespace(
                        type=WSMsgType.BINARY,
                        data=browser_frame,
                    ),
                    types.SimpleNamespace(
                        type=WSMsgType.TEXT,
                        data='{"type":"request_key_frame"}',
                    ),
                ]
                self.peer_frame_sent = asyncio.Event()
                self.control_sent = asyncio.Event()
                self.forced_closed = False

            async def send_json(self, payload: dict) -> None:
                copied = dict(payload)
                self.json.append(copied)
                if copied.get("type") == "force_key_frame":
                    self.control_sent.set()

            async def send_bytes(self, payload: bytes) -> None:
                self.binary.append(bytes(payload))
                self.peer_frame_sent.set()

            def force_close(self) -> None:
                self.forced_closed = True

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.messages:
                    return self.messages.pop(0)
                await asyncio.gather(
                    self.peer_frame_sent.wait(),
                    self.control_sent.wait(),
                )
                raise StopAsyncIteration

        lease = types.SimpleNamespace(
            call_id="local-video",
            endpoint_id="kitchen",
            token="lease-token",
        )
        hass = types.SimpleNamespace(
            data={const.DOMAIN: {const.CONF_DEBUG_MODE: False}},
            store={"call_id": lease.call_id, "state": "in_call"},
        )
        bridge = Bridge()
        ws = WebSocket()

        await asyncio.wait_for(
            video_ws_view._run_local_video_session(hass, ws, bridge, lease),
            timeout=1,
        )

        self.assertEqual(bridge.sent, [browser_frame])
        self.assertEqual(bridge.controls, ["force_key_frame"])
        self.assertEqual(ws.binary, [peer_frame])
        self.assertEqual(ws.json[0]["media_transport"], "local_websocket")
        self.assertEqual(ws.json[0]["direction"], "sendrecv")
        self.assertTrue(
            any(item.get("type") == "force_key_frame" for item in ws.json)
        )
        self.assertEqual(hass.store["video_drop_error"], 1)
        self.assertEqual(hass.store["video_access_units_tx"], 1)
        self.assertEqual(hass.store["video_access_units_rx"], 1)

    async def test_local_video_websocket_refreshes_sendonly_without_reconnecting(
        self,
    ) -> None:
        video_ws_view = _load_video_ws_runtime_module()
        const = _load_intercom_module("const")
        from aiohttp import WSMsgType

        peer_frame = video_ws_view._VIDEO_HEADER.pack(
            video_ws_view._VIDEO_ACCESS_UNIT,
            0,
            9000,
        ) + b"peer-vp8"
        browser_frame = video_ws_view._VIDEO_HEADER.pack(
            video_ws_view._VIDEO_ACCESS_UNIT,
            0,
            18000,
        ) + b"browser-vp8"

        updated = asyncio.Event()

        class Snapshot:
            direction = "sendonly"

            @staticmethod
            def video_direction_for(_endpoint_id: str) -> str:
                return Snapshot.direction

        class Bridge:
            def __init__(self) -> None:
                self.sent: list[bytes] = []
                self.controls: list[str] = []
                self.peer_delivered = False
                self.control_delivered = False
                self.update_delivered = False
                self.closed = asyncio.Event()

            @staticmethod
            def require_call(_call_id: str) -> Snapshot:
                return Snapshot()

            async def receive_video(
                self,
                _call_id: str,
                _endpoint_id: str,
                _token: str,
            ) -> bytes:
                await updated.wait()
                if not self.peer_delivered:
                    self.peer_delivered = True
                    return peer_frame
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

            async def receive_video_control(
                self,
                _call_id: str,
                _endpoint_id: str,
                _token: str,
            ) -> str:
                if not self.update_delivered:
                    self.update_delivered = True
                    Snapshot.direction = "sendrecv"
                    return "media_updated"
                if not self.control_delivered:
                    self.control_delivered = True
                    return "force_key_frame"
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

            def send_video(
                self,
                _call_id: str,
                _endpoint_id: str,
                _token: str,
                frame: bytes,
            ) -> bool:
                self.sent.append(bytes(frame))
                return False

            def send_video_control(
                self,
                _call_id: str,
                _endpoint_id: str,
                _token: str,
                control: str,
            ) -> bool:
                self.controls.append(control)
                return False

            async def wait_closed(self, _call_id: str) -> None:
                await self.closed.wait()

        class WebSocket:
            def __init__(self) -> None:
                self.json: list[dict] = []
                self.binary: list[bytes] = []
                self.messages = [
                    types.SimpleNamespace(type=WSMsgType.BINARY, data=b"bad"),
                    types.SimpleNamespace(
                        type=WSMsgType.BINARY,
                        data=browser_frame,
                    ),
                    types.SimpleNamespace(
                        type=WSMsgType.TEXT,
                        data='{"type":"request_key_frame"}',
                    ),
                ]
                self.peer_frame_sent = asyncio.Event()
                self.control_sent = asyncio.Event()
                self.forced_closed = False

            async def send_json(self, payload: dict) -> None:
                copied = dict(payload)
                self.json.append(copied)
                if copied.get("type") == "media_update":
                    updated.set()
                if copied.get("type") == "force_key_frame":
                    self.control_sent.set()

            async def send_bytes(self, payload: bytes) -> None:
                self.binary.append(bytes(payload))
                self.peer_frame_sent.set()

            def force_close(self) -> None:
                self.forced_closed = True

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.messages:
                    return self.messages.pop(0)
                await asyncio.gather(
                    self.peer_frame_sent.wait(),
                    self.control_sent.wait(),
                )
                raise StopAsyncIteration

        lease = types.SimpleNamespace(
            call_id="local-video",
            endpoint_id="kitchen",
            token="lease-token",
        )
        hass = types.SimpleNamespace(
            data={const.DOMAIN: {const.CONF_DEBUG_MODE: False}},
            store={"call_id": lease.call_id, "state": "in_call"},
        )
        bridge = Bridge()
        ws = WebSocket()

        await asyncio.wait_for(
            video_ws_view._run_local_video_session(hass, ws, bridge, lease),
            timeout=1,
        )

        self.assertEqual(bridge.sent, [browser_frame])
        self.assertEqual(bridge.controls, ["force_key_frame", "force_key_frame"])
        self.assertEqual(ws.binary, [peer_frame])
        self.assertEqual(ws.json[0]["media_transport"], "local_websocket")
        self.assertEqual(ws.json[0]["direction"], "sendonly")
        self.assertTrue(any(item.get("type") == "media_update" and item["can_receive"] for item in ws.json))
        self.assertTrue(
            any(item.get("type") == "force_key_frame" for item in ws.json)
        )
        self.assertEqual(hass.store["video_drop_error"], 1)
        self.assertEqual(hass.store["video_access_units_tx"], 1)
        self.assertEqual(hass.store["video_access_units_rx"], 1)

    def test_video_udp_ingress_is_bounded_by_source_size_count_and_bytes(
        self,
    ) -> None:
        video_ws_view = _load_video_ws_runtime_module()
        queue = video_ws_view._ByteBudgetQueue(
            maxsize=2,
            max_bytes=6,
            item_size=lambda item: len(item[0]),
        )
        protocol = video_ws_view._RtpVideoProtocol(
            queue,
            source_allowed=lambda host: host == "192.0.2.10",
            min_datagram_bytes=2,
            max_datagram_bytes=4,
        )

        protocol.datagram_received(b"bad", ("192.0.2.11", 4000))
        protocol.datagram_received(b"12345", ("192.0.2.10", 4000))
        protocol.datagram_received(b"abc", ("192.0.2.10", 4000))
        protocol.datagram_received(b"def", ("192.0.2.10", 4000))
        protocol.datagram_received(b"gh", ("192.0.2.10", 4000))

        self.assertEqual(protocol.dropped_packets, 3)
        self.assertEqual(protocol.take_drop_counts(), (1, 1, 1))
        self.assertEqual(protocol.take_drop_counts(), (0, 0, 0))
        self.assertEqual(queue.queued_bytes, 5)
        self.assertEqual(queue.get_nowait()[0], b"def")
        self.assertEqual(queue.queued_bytes, 2)
        self.assertEqual(queue.get_nowait()[0], b"gh")
        self.assertEqual(queue.queued_bytes, 0)

    def test_video_access_unit_queue_tracks_a_byte_budget(self) -> None:
        video_ws_view = _load_video_ws_runtime_module()
        queue = video_ws_view._ByteBudgetQueue(
            maxsize=3,
            max_bytes=5,
            item_size=lambda item: len(item.data),
        )
        first = types.SimpleNamespace(data=b"abc")
        second = types.SimpleNamespace(data=b"de")
        queue.put_nowait(first)
        queue.put_nowait(second)

        self.assertEqual(queue.queued_bytes, 5)
        self.assertFalse(queue.can_fit(types.SimpleNamespace(data=b"f")))
        self.assertIs(queue.get_nowait(), first)
        self.assertEqual(queue.queued_bytes, 2)
        self.assertTrue(queue.can_fit(types.SimpleNamespace(data=b"fgh")))
        with self.assertRaises(asyncio.QueueFull):
            queue.put_nowait(types.SimpleNamespace(data=b"toolarge"))
        self.assertEqual(queue.queued_bytes, 2)

    async def test_video_packetization_executor_preserves_call_control_deadline(
        self,
    ) -> None:
        video_frames = _load_intercom_module("video_ws_frames")
        call_control_ran = asyncio.Event()

        def slow_packetizer(*_args, **_kwargs):
            time.sleep(0.08)
            return [(b"rtp", 3)]

        async def call_control() -> None:
            await asyncio.sleep(0.005)
            call_control_ran.set()

        with patch.object(
            video_frames,
            "_packetize_browser_access_unit",
            side_effect=slow_packetizer,
        ):
            packetize_task = asyncio.create_task(
                video_frames._async_packetize_browser_access_unit(
                    b"frame",
                    encoding="VP8",
                    payload_type=103,
                    sequence=1,
                    timestamp=9000,
                    ssrc=7,
                )
            )
            control_task = asyncio.create_task(call_control())
            try:
                await asyncio.wait_for(call_control_ran.wait(), timeout=0.04)
                self.assertFalse(packetize_task.done())
                self.assertEqual(await packetize_task, [(b"rtp", 3)])
            finally:
                await asyncio.gather(
                    packetize_task,
                    control_task,
                    return_exceptions=True,
                )

    async def test_video_packetization_has_one_global_cpu_slot_and_skips_stale_work(
        self,
    ) -> None:
        video_frames = _load_intercom_module("video_ws_frames")
        entered = threading.Event()
        release = threading.Event()
        calls = 0

        def blocking_packetizer(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            entered.set()
            release.wait(timeout=1)
            return [(b"rtp", 3)]

        current = True
        with patch.object(
            video_frames,
            "_packetize_browser_access_unit",
            side_effect=blocking_packetizer,
        ):
            first = asyncio.create_task(
                video_frames._async_packetize_browser_access_unit(
                    b"first",
                    encoding="VP8",
                    payload_type=103,
                    sequence=1,
                    timestamp=9000,
                    ssrc=7,
                )
            )
            await asyncio.to_thread(entered.wait, 1)
            second = asyncio.create_task(
                video_frames._async_packetize_browser_access_unit(
                    b"stale",
                    encoding="VP8",
                    payload_type=103,
                    sequence=2,
                    timestamp=12000,
                    ssrc=7,
                    should_continue=lambda: current,
                )
            )
            current = False
            release.set()
            self.assertEqual(await first, [(b"rtp", 3)])
            self.assertIsNone(await second)
        self.assertEqual(calls, 1)

    async def test_video_rtp_send_burst_yields_to_call_end(self) -> None:
        video_frames = _load_intercom_module("video_ws_frames")

        class Transport:
            def __init__(self) -> None:
                self.sent: list[bytes] = []

            def sendto(self, raw: bytes, _target: tuple[str, int]) -> None:
                self.sent.append(raw)

        transport = Transport()
        call_ended = asyncio.Event()
        asyncio.get_running_loop().call_soon(call_ended.set)
        sent: list[tuple[int, int]] = []
        datagrams = [(bytes(12), 4)] * (
            video_frames._VIDEO_RTP_SEND_BURST_PACKETS + 3
        )

        complete = await video_frames._send_packetized_datagrams(
            transport,
            datagrams,
            ("192.0.2.10", 4000),
            should_continue=lambda: not call_ended.is_set(),
            on_sent=lambda raw_bytes, payload_bytes: sent.append(
                (raw_bytes, payload_bytes)
            ),
        )

        self.assertFalse(complete)
        self.assertEqual(
            len(transport.sent),
            video_frames._VIDEO_RTP_SEND_BURST_PACKETS,
        )
        self.assertEqual(len(sent), len(transport.sent))

    async def test_debug_capture_tracks_home_assistant_executor_future(self) -> None:
        audio_ws_view = _load_audio_ws_runtime_module()
        const = _load_intercom_module("const")
        written = asyncio.Event()

        class Capture:
            capture_name = "future-contract"
            call_id = "debug-call"

            @staticmethod
            def write(counters: dict[str, int]) -> None:
                self.assertEqual(counters, {"rtp_rx": 7})

        class Hass:
            def __init__(self) -> None:
                self.data = {const.DOMAIN: {}}
                self.media = types.SimpleNamespace(
                    debug_capture_tasks=set(),
                    debug_capture_dropped_writes=0,
                )

            def async_add_executor_job(self, target, *args):
                async def run():
                    target(*args)
                    written.set()

                # HA exposes executor jobs as an asyncio Future. A resolved
                # Task has the same Future contract without needing threads in
                # this deterministic regression test.
                return asyncio.create_task(run())

        hass = Hass()
        audio_ws_view.require_runtime_data = lambda _hass: types.SimpleNamespace(
            media=hass.media
        )
        audio_ws_view._schedule_debug_capture_write(
            hass,
            Capture(),
            {"rtp_rx": 7},
        )
        tasks = hass.media.debug_capture_tasks
        self.assertEqual(len(tasks), 1)
        await asyncio.wait_for(written.wait(), timeout=1)
        await asyncio.sleep(0)
        self.assertFalse(tasks)

    async def test_debug_capture_executor_queue_is_bounded(self) -> None:
        audio_ws_view = _load_audio_ws_runtime_module()
        const = _load_intercom_module("const")
        capture_limits = _load_intercom_module("debug_capture")

        class Capture:
            capture_name = "bounded-contract"

            def __init__(self, call_id: str) -> None:
                self.call_id = call_id

            def write(self, _counters: dict[str, int]) -> None:
                raise AssertionError("pending executor job must not run")

        class Hass:
            def __init__(self) -> None:
                self.data = {const.DOMAIN: {}}
                self.scheduled = 0
                self.media = types.SimpleNamespace(
                    debug_capture_tasks=set(),
                    debug_capture_dropped_writes=0,
                )

            def async_add_executor_job(self, _target, *_args):
                self.scheduled += 1
                return asyncio.get_running_loop().create_future()

        hass = Hass()
        audio_ws_view.require_runtime_data = lambda _hass: types.SimpleNamespace(
            media=hass.media
        )
        for index in range(capture_limits.DEBUG_CAPTURE_MAX_PENDING_WRITES + 3):
            audio_ws_view._schedule_debug_capture_write(
                hass,
                Capture(f"debug-{index}"),
                {},
            )

        tasks = hass.media.debug_capture_tasks
        self.assertEqual(
            len(tasks),
            capture_limits.DEBUG_CAPTURE_MAX_PENDING_WRITES,
        )
        self.assertEqual(
            hass.scheduled,
            capture_limits.DEBUG_CAPTURE_MAX_PENDING_WRITES,
        )
        for task in tasks:
            task.cancel()

    def test_debug_capture_write_slots_are_globally_bounded(self) -> None:
        capture_limits = _load_intercom_module("debug_capture")
        reserved = 0
        try:
            for _index in range(
                capture_limits.DEBUG_CAPTURE_MAX_PENDING_WRITES
            ):
                self.assertTrue(capture_limits.try_reserve_debug_capture_write())
                reserved += 1
            self.assertFalse(capture_limits.try_reserve_debug_capture_write())
        finally:
            for _index in range(reserved):
                capture_limits.release_debug_capture_write()

    def test_debug_capture_write_slots_report_global_occupancy(self) -> None:
        capture_limits = _load_intercom_module("debug_capture")
        self.assertEqual(capture_limits.debug_capture_pending_writes(), 0)
        reserved = 0
        try:
            for expected in (1, 2):
                self.assertTrue(capture_limits.try_reserve_debug_capture_write())
                reserved += 1
                self.assertEqual(
                    capture_limits.debug_capture_pending_writes(),
                    expected,
                )
        finally:
            for _index in range(reserved):
                capture_limits.release_debug_capture_write()
        self.assertEqual(capture_limits.debug_capture_pending_writes(), 0)

    def test_audio_debug_scheduler_reports_global_writer_saturation(self) -> None:
        audio_ws_view = _load_audio_ws_runtime_module()
        const = _load_intercom_module("const")
        capture_limits = _load_intercom_module("debug_capture")
        reserved = 0

        class Capture:
            call_id = "saturated-debug"

            @staticmethod
            def write(_counters: dict[str, int]) -> None:
                raise AssertionError("saturated writer must not be scheduled")

        class Hass:
            def __init__(self) -> None:
                self.data = {const.DOMAIN: {}}
                self.scheduled = 0
                self.media = types.SimpleNamespace(
                    debug_capture_tasks=set(),
                    debug_capture_dropped_writes=0,
                )

            def async_add_executor_job(self, _target, *_args):
                self.scheduled += 1
                raise AssertionError("saturated writer must not reach executor")

        try:
            for _index in range(
                capture_limits.DEBUG_CAPTURE_MAX_PENDING_WRITES
            ):
                self.assertTrue(capture_limits.try_reserve_debug_capture_write())
                reserved += 1
            hass = Hass()
            audio_ws_view.require_runtime_data = lambda _hass: types.SimpleNamespace(
                media=hass.media
            )
            audio_ws_view._schedule_debug_capture_write(hass, Capture(), {})
            self.assertEqual(hass.scheduled, 0)
            self.assertEqual(
                hass.media.debug_capture_dropped_writes,
                1,
            )
        finally:
            for _index in range(reserved):
                capture_limits.release_debug_capture_write()

    def test_audio_debug_capture_rolls_back_partially_published_group(self) -> None:
        audio_ws_view = _load_audio_ws_runtime_module()
        pcm = audio_format.AudioFormat(16000, "s16le", 1, 20)
        rtp_format = sdp.audio_format_to_rtp(pcm, 96)
        capture = audio_ws_view._DebugAudioCapture(
            "atomic-debug",
            directory=Path("unused"),
            rx_format=rtp_format,
            tx_format=rtp_format,
        )
        capture.note_rtp_rx(1.0, bytes(pcm.nominal_frame_bytes))
        capture.note_ws_rx(1.0, bytes(pcm.nominal_frame_bytes))
        real_commit = audio_ws_view.commit_capture_file
        commits = 0

        def fail_second_commit(temporary: Path, destination: Path) -> None:
            nonlocal commits
            commits += 1
            if commits == 2:
                raise OSError("diagnostic rename failed")
            real_commit(temporary, destination)

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(
                audio_ws_view,
                "debug_capture_transaction",
                side_effect=lambda _directory: contextlib.nullcontext(),
            ),
            patch.object(
                audio_ws_view,
                "commit_capture_file",
                side_effect=fail_second_commit,
            ),
        ):
            capture.directory = Path(temp_dir)
            with self.assertRaisesRegex(OSError, "rename failed"):
                capture.write({})
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

    async def test_conference_audio_lifetime_ends_with_matching_call_event(self) -> None:
        audio_ws_view = _load_audio_ws_runtime_module()

        class Bus:
            def __init__(self) -> None:
                self.listeners = []

            def async_listen(self, _event_type, callback):
                self.listeners.append(callback)
                return lambda: self.listeners.remove(callback)

            def fire(self, data) -> None:
                for listener in tuple(self.listeners):
                    listener(types.SimpleNamespace(data=data))

        bus = Bus()
        hass = types.SimpleNamespace(
            bus=bus,
            store={"call_id": "conference:Ops", "state": "in_call"},
        )
        runtime = _claimed_browser_runtime(hass, "conference:Ops", owner="conference")
        registry = runtime.sip
        call = registry.get_session("conference:Ops")
        participant = call.browser_participant("default")
        listeners = set(registry._state_listeners)
        ended, remove = audio_ws_view._listen_for_call_end(
            hass, call.call_id, "default", token=call.token)
        try:
            self.assertFalse(ended.is_set())
            self.assertEqual(len(registry._state_listeners), len(listeners) + 1)
            # Rendered state and public bus events are observations, not the
            # authority which owns this exact conference participation.
            bus.fire({"call_id": "other", "state": "idle"})
            self.assertFalse(ended.is_set())
            hass.store["state"] = "idle"
            bus.fire({"call_id": call.call_id, "state": "idle"})
            self.assertFalse(ended.is_set())
            registry.upsert("other", state="in_call", owner="conference")
            await registry.terminate_call_wait("other",
                reason=_load_intercom_module("fsm").TerminalReason.LOCAL_HANGUP)
            self.assertFalse(ended.is_set())
            self.assertIs(call.browser_participant("default"), participant)

            self.assertTrue(registry.release_endpoint_claim(call.call_id, "default"))
            await asyncio.wait_for(ended.wait(), timeout=1)
            self.assertTrue(call.live, "Leaving one participant does not end the room")
            self.assertNotIn("default", call.endpoint_claims)
            self.assertEqual(participant.state, "cancelled")
        finally:
            remove()
            self.assertEqual(registry._state_listeners, listeners)
            self.assertEqual(bus.listeners, [])
            await registry.shutdown()

    async def test_frame_audio_drops_oversized_pcm_before_consumer(self) -> None:
        view = _load_audio_ws_runtime_module()
        audio_ws = _load_intercom_module("audio_ws")
        frame_port = _load_intercom_module("frame_audio_port")
        websocket_owner = _load_intercom_module("websocket_owner")
        from aiohttp import WSMsgType

        class Bus:
            def async_listen(self, _event_type, _callback):
                return lambda: None

        class WebSocket:
            def __init__(self, messages):
                self.messages = list(messages)
                self.json = []

            async def send_json(self, payload):
                self.json.append(dict(payload))

            async def send_bytes(self, _payload):
                return None

            def force_close(self):
                return None

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self.messages:
                    raise StopAsyncIteration
                return self.messages.pop(0)

        fmt = audio_format.AudioFormat(16000, audio_format.PcmFormat.S16LE, 1, 20)
        port = frame_port.FrameAudioPort(input_format=fmt, output_format=fmt)
        frames = []
        attachment = port.prepare_consumer("mixer", on_pcm=lambda pcm, _fmt: frames.append(pcm)).commit()
        expected = fmt.nominal_frame_bytes
        invalid = audio_ws.encode_audio_frame(bytes(expected + 1))
        valid = audio_ws.encode_audio_frame(bytes(expected))
        ws = WebSocket([
            types.SimpleNamespace(type=WSMsgType.BINARY, data=invalid),
            types.SimpleNamespace(type=WSMsgType.BINARY, data=valid),
        ])
        hass = types.SimpleNamespace(store={"call_id": "conference:Ops", "state": "in_call"}, bus=Bus())
        runtime = _claimed_browser_runtime(hass, "conference:Ops", owner="conference")
        registry = runtime.sip
        call = registry.get_session("conference:Ops")
        participant = call.browser_participant("default")
        participant.frame_transport = port
        session = view._SoftphoneMediaSession(call_id=call.call_id, call_token=call.token,
            local_rtp_port=0, remote_rtp_host="", remote_rtp_port=0,
            send_format=fmt, recv_format=fmt, frame_audio=port)
        with patch.object(view, "require_runtime_data", return_value=runtime):
            await view._run_frame_audio_session(hass, ws, session, endpoint_id="default",
                document_owner=websocket_owner.MediaWebSocketOwner(client_id="document"))
        self.assertEqual(frames, [bytes(expected)])
        self.assertEqual(hass.store["tx_error"], 1)
        self.assertEqual(hass.store["ws_rx"], 1)
        self.assertTrue(call.live)
        self.assertTrue(attachment.current)
        self.assertIsNone(port.document)
        self.assertIs(participant.frame_transport, port)
        self.assertEqual(ws.json[0]["selected_tx_rtp_format"], "")
        self.assertLessEqual(view._MAX_BROWSER_AUDIO_MESSAGE_BYTES, 4096)
        await registry.shutdown()
        self.assertTrue(port.closed)

    async def test_audio_websocket_starts_rtp_before_browser_pcm(self) -> None:
        audio_ws_view = _load_audio_ws_runtime_module()
        audio_ws = _load_intercom_module("audio_ws")
        const = _load_intercom_module("const")
        from aiohttp import WSMsgType

        class Bus:
            def __init__(self) -> None:
                self.listeners: list = []

            def async_listen(self, _event_type, callback):
                self.listeners.append(callback)

                def remove() -> None:
                    self.listeners.remove(callback)

                return remove

        class Hass:
            def __init__(self) -> None:
                self.data = {const.DOMAIN: {const.CONF_DEBUG_MODE: False}}
                self.store = {"call_id": "audio-startup", "state": "in_call"}
                self.bus = Bus()

        class WebSocket:
            def __init__(self) -> None:
                self.json: list[dict] = []
                self.binary: list[bytes] = []
                self.messages: asyncio.Queue = asyncio.Queue()
                self.changed = asyncio.Event()
                self.consumed = []

            async def send_json(self, payload: dict) -> None:
                self.json.append(dict(payload))
                self.changed.set()

            async def send_bytes(self, payload: bytes) -> None:
                self.binary.append(bytes(payload))
                self.changed.set()

            def force_close(self) -> None:
                return None

            def __aiter__(self):
                return self

            async def __anext__(self):
                item = await self.messages.get()
                if item is None:
                    raise StopAsyncIteration
                self.consumed.append(item)
                self.changed.set()
                return item

        async def wait_until(predicate, timeout: float = 1.0) -> None:
            deadline = asyncio.get_running_loop().time() + timeout
            while not predicate():
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError("condition not reached")
                ws.changed.clear()
                await asyncio.wait_for(ws.changed.wait(), timeout=remaining)

        loop = asyncio.get_running_loop()
        remote = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        remote.bind(("127.0.0.1", 0))
        remote.setblocking(False)
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        local_port = int(probe.getsockname()[1])
        probe.setblocking(False)

        pcma = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
        session = audio_ws_view._SoftphoneMediaSession(
            call_id="audio-startup",
            local_rtp_port=local_port,
            rtp_socket=probe,
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=int(remote.getsockname()[1]),
            local_audio_direction="recvonly",
            send_format=pcma,
            recv_format=pcma,
            signaling_host="127.0.0.1",
            send_dtmf_payload_type=101,
            send_dtmf_clock_rate=8000,
            send_dtmf_events=frozenset(range(16)),
        )
        hass = Hass()
        runtime_state = _owned_browser_media_runtime(hass, audio_ws_view, session)
        audio_sessions = runtime_state.media.sessions_for("audio")
        ws = WebSocket()
        playback = _load_intercom_module("browser_playback").BrowserPlayback()
        playback.attach(ws)
        early_pcm = (2500).to_bytes(2, "little", signed=True) * 160
        early_payload = sip_client.RtpPayloadEncoder(pcma).encode(early_pcm)
        await loop.sock_sendto(remote, rtp.build_packet(rtp.RtpPacket(
            payload_type=8, sequence=9, timestamp=1440, ssrc=71, payload=early_payload,
        )), ("127.0.0.1", local_port))
        runtime = asyncio.create_task(
            audio_ws_view._run_audio_session(hass, ws, session, endpoint_id="default", playback=playback)
        )
        try:
            await wait_until(lambda: bool(ws.json))
            self.assertFalse(runtime.done())
            self.assertEqual(ws.json[0]["state"], "in_call")
            self.assertTrue(session.audio_leg.attachment.current)
            self.assertIs(session.audio_leg.attachment.owner, session)
            self.assertFalse(ws.binary, "Keep initial RTP until the browser output is ready")
            await ws.messages.put(types.SimpleNamespace(
                type=WSMsgType.TEXT, data='{"type":"audio_ready"}',
            ))
            await wait_until(lambda: bool(ws.binary))
            played = audio_ws.decode_audio_frame(ws.binary[0])
            receive = audio_format.parse_audio_format_token(ws.json[0]["rx_format"])
            self.assertEqual(len(played), receive.nominal_frame_bytes)
            expected_level = int.from_bytes(sip_client.RtpPayloadDecoder(pcma).decode(early_payload)[-2:],
                                            "little", signed=True)
            self.assertTrue(all(abs(int.from_bytes(played[index:index + 2], "little", signed=True) - expected_level) <= 1
                for index in range(len(played) - 128, len(played), 2)))
            # No audio is sent while SDP forbids it, even before capture starts.
            for direction, held in (
                ("recvonly", False),
                ("inactive", False),
                ("sendrecv", True),
            ):
                session.audio_leg.prepare_media_update(replace(session.audio_leg.contract,
                    local_audio_direction=direction, remote_audio_connection_held=held)).commit()
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(loop.sock_recv(remote, 65535), 0.06)
            session.audio_leg.prepare_media_update(replace(session.audio_leg.contract,
                local_audio_direction="sendrecv", remote_audio_connection_held=False)).commit()
            decoder = sip_client.RtpPayloadDecoder(pcma)
            packets = []
            arrivals = []
            for _ in range(6):
                raw = await asyncio.wait_for(loop.sock_recv(remote, 65535), 0.5)
                packet = rtp.parse_packet(raw)
                self.assertEqual(packet.payload_type, pcma.payload_type)
                decoded = decoder.decode(packet.payload)
                self.assertEqual(len(decoded), pcma.audio_format.nominal_frame_bytes)
                self.assertLessEqual(
                    max(
                        abs(int.from_bytes(decoded[i : i + 2], "little", signed=True))
                        for i in range(0, len(decoded), 2)
                    ),
                    8,
                )
                packets.append(packet)
                arrivals.append(loop.time())
            self.assertTrue(ws.messages.empty())
            self.assertGreater(arrivals[-1] - arrivals[0], 0.06)
            for previous, current in zip(packets, packets[1:]):
                self.assertEqual((current.sequence - previous.sequence) & 65535, 1)
                self.assertEqual(
                    (current.timestamp - previous.timestamp) & 0xFFFFFFFF,
                    pcma.rtp_timestamp_step,
                )
            greeting_pcm = (3000).to_bytes(2, "little", signed=True) * 160
            greeting_payload = sip_client.RtpPayloadEncoder(pcma).encode(greeting_pcm)
            await loop.sock_sendto(
                remote,
                rtp.build_packet(
                    rtp.RtpPacket(
                        payload_type=pcma.payload_type,
                        sequence=10,
                        timestamp=1600,
                        ssrc=71,
                        payload=greeting_payload,
                    )
                ),
                ("127.0.0.1", local_port),
            )
            await asyncio.sleep(0.05)
            capture = audio_format.parse_audio_format_token(ws.json[0]["tx_format"])
            browser_greeting = (3000).to_bytes(2, "little", signed=True) * capture.nominal_frame_samples
            for _ in range(round(120 / capture.frame_ms)):
                await ws.messages.put(
                    types.SimpleNamespace(
                        type=WSMsgType.BINARY,
                        data=audio_ws.encode_audio_frame(browser_greeting),
                    )
                )
            expected = sip_client.RtpPayloadDecoder(pcma).decode(greeting_payload)
            async with asyncio.timeout(1):
                while True:
                    packet = rtp.parse_packet(await loop.sock_recv(remote, 65535))
                    if decoder.decode(packet.payload) == expected:
                        break
            self.assertEqual(packet.ssrc, packets[0].ssrc)
            # Publish a successor consumer before the old WebSocket is
            # retired. Old queued controls and PCM must already be inert.
            leg = session.audio_leg
            identity = (leg, leg.sender, leg.stream.rtp_transport, leg.stream.rtcp_transport,
                leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno(), leg.stream.lease)
            previous_attachment = leg.attachment
            successor = leg.prepare_consumer(object(), on_pcm=lambda *_pcm: None).commit()
            self.assertFalse(previous_attachment.current)
            self.assertTrue(successor.current)
            playback.attach(ws)
            consumed = len(ws.consumed)
            original_append = audio_ws_view.BrowserPcmPlayout.append
            with patch.object(playback, "ready", wraps=playback.ready) as ready, patch.object(
                    audio_ws_view.BrowserPcmPlayout, "append", autospec=True,
                    side_effect=original_append) as append:
                ws.messages.put_nowait(types.SimpleNamespace(
                    type=WSMsgType.TEXT, data='{"type":"audio_ready"}'))
                ws.messages.put_nowait(types.SimpleNamespace(type=WSMsgType.BINARY,
                    data=audio_ws.encode_audio_frame(browser_greeting)))
                await wait_until(lambda: len(ws.consumed) == consumed + 2)
                ready.assert_not_called()
                append.assert_not_called()
            self.assertFalse(playback._ready)
            # The successor still uses the original codec, RTP clock and FDs.
            successor_pcm = (-2100).to_bytes(2, "little", signed=True) * 160
            leg.send_pcm(successor_pcm, pcma.audio_format)
            successor_payload = sip_client.RtpPayloadEncoder(pcma).encode(successor_pcm)
            async with asyncio.timeout(1):
                while True:
                    successor_packet = rtp.parse_packet(await loop.sock_recv(remote, 65535))
                    if successor_packet.payload == successor_payload:
                        break
            self.assertEqual(successor_packet.ssrc, packets[0].ssrc)
            self.assertEqual((leg, leg.sender, leg.stream.rtp_transport, leg.stream.rtcp_transport,
                leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno(), leg.stream.lease), identity)
            self.assertTrue(successor.current)
            self.assertFalse(identity[-1].released)
        finally:
            await ws.messages.put(None)
            await asyncio.wait_for(runtime, timeout=1)
            await runtime_state.sip.shutdown()
            remote.close()
        self.assertFalse(audio_sessions)
        self.assertFalse(hass.bus.listeners)

    async def test_audio_websocket_reinvite_rebuilds_live_encoder_and_decoder(self) -> None:
        audio_ws_view = _load_audio_ws_runtime_module()
        audio_ws = _load_intercom_module("audio_ws")
        const = _load_intercom_module("const")
        from aiohttp import WSMsgType

        class Bus:
            def __init__(self) -> None:
                self.listeners: list = []

            def async_listen(self, _event_type, callback):
                self.listeners.append(callback)

                def remove() -> None:
                    self.listeners.remove(callback)

                return remove

        class Hass:
            def __init__(self) -> None:
                self.data = {const.DOMAIN: {const.CONF_DEBUG_MODE: False}}
                self.store = {"call_id": "audio-reinvite", "state": "in_call"}
                self.bus = Bus()

        class WebSocket:
            def __init__(self) -> None:
                self.json: list[dict] = []
                self.binary: list[bytes] = []
                self.messages: asyncio.Queue = asyncio.Queue()
                self.changed = asyncio.Event()

            async def send_json(self, payload: dict) -> None:
                self.json.append(dict(payload))
                self.changed.set()

            async def send_bytes(self, payload: bytes) -> None:
                self.binary.append(bytes(payload))
                self.changed.set()

            def force_close(self) -> None:
                return None

            def __aiter__(self):
                return self

            async def __anext__(self):
                item = await self.messages.get()
                if item is None:
                    raise StopAsyncIteration
                return item

        async def wait_until(predicate, timeout: float = 1.0) -> None:
            deadline = asyncio.get_running_loop().time() + timeout
            while not predicate():
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError("condition not reached")
                ws.changed.clear()
                await asyncio.wait_for(ws.changed.wait(), timeout=remaining)

        loop = asyncio.get_running_loop()
        remote = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        remote.bind(("127.0.0.1", 0))
        remote.setblocking(False)
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        local_port = int(probe.getsockname()[1])
        probe.close()

        pcma = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
        l16 = sdp.RtpPcmFormat(96, "L16", 16000, 1, 10)
        session = audio_ws_view._SoftphoneMediaSession(
            call_id="audio-reinvite",
            local_rtp_port=local_port,
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=int(remote.getsockname()[1]),
            send_format=pcma,
            recv_format=pcma,
            signaling_host="127.0.0.1",
            send_dtmf_payload_type=101,
            send_dtmf_clock_rate=8000,
            send_dtmf_events=frozenset(range(16)),
        )
        hass = Hass()
        runtime_state = _owned_browser_media_runtime(hass, audio_ws_view, session)
        _audio_sessions = runtime_state.media.sessions_for("audio")
        ws = WebSocket()
        runtime = asyncio.create_task(
            audio_ws_view._run_audio_session(
                hass, ws, session, endpoint_id="default"
            )
        )
        try:
            await wait_until(lambda: bool(ws.json))
            self.assertFalse(runtime.done())
            self.assertEqual(ws.json[0]["state"], "in_call")
            self.assertTrue(session.audio_leg.attachment.current)
            self.assertIs(session.audio_leg.attachment.owner, session)
            native = []
            session.observe_audio(lambda side, pcm, fmt: native.append((side, pcm, fmt)))
            first_pcm = bytes(
                (index % 251 for index in range(pcma.audio_format.nominal_frame_bytes))
            )
            first_payload = sip_client.RtpPayloadEncoder(pcma).encode(first_pcm)
            oversized_packet = rtp.build_packet(
                rtp.RtpPacket(
                    payload_type=pcma.payload_type,
                    sequence=0,
                    timestamp=1,
                    ssrc=7,
                    payload=first_payload + b"\x00",
                )
            )
            first_packet = rtp.build_packet(
                rtp.RtpPacket(
                    payload_type=pcma.payload_type,
                    sequence=1,
                    timestamp=1,
                    ssrc=7,
                    payload=first_payload,
                )
            )
            await loop.sock_sendto(remote, oversized_packet, ("127.0.0.1", local_port))
            await loop.sock_sendto(remote, first_packet, ("127.0.0.1", local_port))
            await wait_until(lambda: bool(ws.binary))
            expected_first = sip_client.RtpPayloadDecoder(pcma).decode(first_payload)
            self.assertEqual(len(ws.binary), 1)
            self.assertIn(("right", expected_first, pcma.audio_format), native)
            first_edge = audio_format.parse_audio_format_token(ws.json[0]["rx_format"])
            self.assertEqual(len(audio_ws.decode_audio_frame(ws.binary[-1])), first_edge.nominal_frame_bytes)

            owner = session.audio_leg
            descriptors = owner.stream.rtp_transport, owner.stream.rtcp_transport
            previous_receiver, previous_encoder = owner.receiver, owner.encoder
            send_observations = {}
            transport = owner.stream.rtp_transport
            original_send = transport.sendto

            def observe_send(data, addr=None):
                packet = rtp.parse_packet(data)
                sent_at = loop.time()
                result = original_send(data, addr)
                send_observations[(packet.ssrc, packet.sequence)] = (
                    sent_at, transport.get_write_buffer_size()
                )
                return result

            transport.sendto = observe_send
            owner.prepare_media_update(replace(owner.contract, send_format=l16, recv_format=l16)).commit()
            self.assertIs(session.audio_leg, owner)
            self.assertEqual((owner.stream.rtp_transport, owner.stream.rtcp_transport), descriptors)
            self.assertIsNot(owner.receiver, previous_receiver)
            self.assertIsNot(owner.encoder, previous_encoder)
            await wait_until(lambda: any(item.get("type") == "media_update" for item in ws.json))

            second_pcm = bytes(
                (index * 3) % 251 for index in range(l16.audio_format.nominal_frame_bytes)
            )
            second_packet = rtp.build_packet(
                rtp.RtpPacket(
                    payload_type=l16.payload_type,
                    sequence=2,
                    timestamp=321,
                    ssrc=8,
                    payload=sip_client.RtpPayloadEncoder(l16).encode(second_pcm),
                )
            )
            await loop.sock_sendto(remote, second_packet, ("127.0.0.1", local_port))
            # The accepted codec revision retains the leg's source window.
            # A new SSRC therefore still needs its contiguous probation packet.
            await loop.sock_sendto(remote, rtp.build_packet(rtp.RtpPacket(
                payload_type=l16.payload_type, sequence=3,
                timestamp=321 + l16.rtp_timestamp_step, ssrc=8,
                payload=sip_client.RtpPayloadEncoder(l16).encode(second_pcm),
            )), ("127.0.0.1", local_port))
            await wait_until(lambda: len(ws.binary) >= 2)
            self.assertIn(("right", second_pcm, l16.audio_format), native)
            edge = audio_format.parse_audio_format_token(ws.json[-1]["rx_format"])
            self.assertEqual(len(audio_ws.decode_audio_frame(ws.binary[-1])), edge.nominal_frame_bytes)

            capture = audio_format.parse_audio_format_token(ws.json[-1]["tx_format"])
            microphone = (1234).to_bytes(2, "little", signed=True) * capture.nominal_frame_samples
            for _ in range(12):
                await ws.messages.put(types.SimpleNamespace(type=WSMsgType.BINARY,
                    data=audio_ws.encode_audio_frame(microphone)))
            await asyncio.sleep(0.05)
            if runtime.done():
                self.fail(f"audio runtime ended during re-INVITE: {runtime.exception()!r}")
            decoded_tx = None
            deadline = loop.time() + 1.0
            decoder = sip_client.RtpPayloadDecoder(l16)
            while loop.time() < deadline:
                data = await asyncio.wait_for(
                    loop.sock_recv(remote, 65535),
                    timeout=max(0.01, deadline - loop.time()),
                )
                packet = rtp.parse_packet(data)
                if packet.payload_type == l16.payload_type:
                    decoded_tx = decoder.decode(packet.payload)
                    if all(abs(int.from_bytes(decoded_tx[index:index + 2], "little", signed=True) - 1234) <= 1
                           for index in range(0, len(decoded_tx), 2)):
                        break
            self.assertIsNotNone(decoded_tx)
            self.assertEqual(len(decoded_tx), l16.audio_format.nominal_frame_bytes)
            self.assertTrue(all(abs(int.from_bytes(decoded_tx[index:index + 2], "little", signed=True) - 1234) <= 1
                for index in range(0, len(decoded_tx), 2)))

            # Exclude warmup already in the socket. Measure pacing at the actual
            # transport send: a delayed receiver can drain well-paced UDP from
            # its kernel queue with almost no interval between sock_recv calls.
            while True:
                try:
                    remote.recv(65535)
                except BlockingIOError:
                    break
            for _index in range(40):
                await ws.messages.put(
                    types.SimpleNamespace(
                        type=WSMsgType.BINARY,
                        data=audio_ws.encode_audio_frame(microphone),
                    )
                )
            burst: list[rtp.RtpPacket] = []
            burst_send_times: list[float] = []
            deadline = loop.time() + 1.0
            while len(burst) < 40:
                data = await asyncio.wait_for(
                    loop.sock_recv(remote, 65535),
                    timeout=max(0.01, deadline - loop.time()),
                )
                packet = rtp.parse_packet(data)
                if packet.payload_type == l16.payload_type:
                    burst.append(packet)
                    sent_at, buffered_bytes = send_observations[(packet.ssrc, packet.sequence)]
                    self.assertEqual(buffered_bytes, 0, "The RTP send was buffered by the transport")
                    burst_send_times.append(sent_at)
            self.assertEqual(
                [packet.sequence for packet in burst],
                [(burst[0].sequence + index) & 0xFFFF for index in range(40)],
            )
            self.assertEqual(
                [
                    (burst[index].timestamp - burst[index - 1].timestamp)
                    & 0xFFFFFFFF
                    for index in range(1, len(burst))
                ],
                [l16.rtp_timestamp_step] * 39,
            )
            intervals = [
                burst_send_times[index] - burst_send_times[index - 1]
                for index in range(1, len(burst_send_times))
            ]
            self.assertGreater(burst_send_times[-1] - burst_send_times[0], 0.30)
            self.assertGreater(min(intervals), 0.004)
            self.assertLess(max(intervals), 0.040)

            await ws.messages.put(
                types.SimpleNamespace(
                    type=WSMsgType.TEXT,
                    data='{"type":"dtmf","digit":"5","duration_ms":40}',
                )
            )
            dtmf_packets: list[rtp.RtpPacket] = []
            deadline = loop.time() + 1.0
            while len(dtmf_packets) < 4:
                data = await asyncio.wait_for(
                    loop.sock_recv(remote, 65535),
                    timeout=max(0.01, deadline - loop.time()),
                )
                packet = rtp.parse_packet(data)
                if packet.payload_type == 101:
                    dtmf_packets.append(packet)
            self.assertTrue(dtmf_packets[0].marker)
            self.assertEqual({packet.timestamp for packet in dtmf_packets}, {dtmf_packets[0].timestamp})
            self.assertEqual(dtmf_packets[0].payload[0], 5)
            self.assertEqual([bool(packet.payload[1] & 0x80) for packet in dtmf_packets], [False, True, True, True])
        finally:
            await ws.messages.put(None)
            await asyncio.wait_for(runtime, timeout=1)
            await runtime_state.sip.shutdown()
            remote.close()

    async def test_audio_websocket_projects_negotiated_rfc4733_once(self) -> None:
        audio_ws_view = _load_audio_ws_runtime_module()
        const = _load_intercom_module("const")

        class Bus:
            def async_listen(self, _event_type, _callback):
                return lambda: None

        class Hass:
            def __init__(self) -> None:
                self.data = {const.DOMAIN: {const.CONF_DEBUG_MODE: False}}
                self.store = {"call_id": "audio-dtmf", "state": "in_call"}
                self.bus = Bus()

        class WebSocket:
            def __init__(self) -> None:
                self.json: list[dict] = []
                self.binary: list[bytes] = []
                self.messages: asyncio.Queue = asyncio.Queue()

            async def send_json(self, payload: dict) -> None:
                self.json.append(dict(payload))

            async def send_bytes(self, payload: bytes) -> None:
                self.binary.append(bytes(payload))

            def force_close(self) -> None:
                return None

            def __aiter__(self):
                return self

            async def __anext__(self):
                item = await self.messages.get()
                if item is None:
                    raise StopAsyncIteration
                return item

        loop = asyncio.get_running_loop()
        remote = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        remote.bind(("127.0.0.1", 0))
        remote.setblocking(False)
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        local_port = int(probe.getsockname()[1])
        probe.close()
        pcma = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
        digits: list[str] = []
        session = audio_ws_view._SoftphoneMediaSession(
            call_id="audio-dtmf",
            local_rtp_port=local_port,
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=int(remote.getsockname()[1]),
            send_format=pcma,
            recv_format=pcma,
            signaling_host="127.0.0.1",
            dtmf_payload_type=101,
            dtmf_events=frozenset(range(16)),
            on_dtmf=digits.append,
        )
        hass = Hass()
        runtime_state = _owned_browser_media_runtime(hass, audio_ws_view, session)
        _audio_sessions = runtime_state.media.sessions_for("audio")
        ws = WebSocket()
        runtime = asyncio.create_task(
            audio_ws_view._run_audio_session(
                hass, ws, session, endpoint_id="default"
            )
        )
        try:
            deadline = loop.time() + 1.0
            while not ws.json and loop.time() < deadline:
                await asyncio.sleep(0.01)
            self.assertTrue(ws.json)
            self.assertFalse(runtime.done())
            self.assertEqual(ws.json[0]["state"], "in_call")
            self.assertTrue(session.audio_leg.attachment.current)
            self.assertIs(session.audio_leg.attachment.owner, session)
            for sequence, end in ((1, False), (2, True), (3, True)):
                packet = rtp.build_packet(
                    rtp.RtpPacket(
                        payload_type=101,
                        sequence=sequence,
                        timestamp=1234,
                        ssrc=9,
                        payload=dtmf.build_telephone_event_payload(
                            "6", duration=160, end=end
                        ),
                    )
                )
                await loop.sock_sendto(
                    remote, packet, ("127.0.0.1", local_port)
                )
            deadline = loop.time() + 1.0
            while digits != ["6"] and loop.time() < deadline:
                await asyncio.sleep(0.01)
            self.assertEqual(digits, ["6"])

            pcm = bytes(pcma.audio_format.nominal_frame_bytes)
            audio_packet = rtp.build_packet(
                rtp.RtpPacket(
                    payload_type=pcma.payload_type,
                    sequence=4,
                    timestamp=1394,
                    ssrc=7,
                    payload=sip_client.RtpPayloadEncoder(pcma).encode(pcm),
                )
            )
            await loop.sock_sendto(
                remote, audio_packet, ("127.0.0.1", local_port)
            )
            # This peer starts a new SSRC after a separate event source; the
            # second fresh audio packet satisfies the guarded source transition.
            await loop.sock_sendto(remote, rtp.build_packet(rtp.RtpPacket(
                payload_type=pcma.payload_type, sequence=5, timestamp=1554, ssrc=7,
                payload=sip_client.RtpPayloadEncoder(pcma).encode(pcm))), ("127.0.0.1", local_port))
            deadline = loop.time() + 1.0
            while not ws.binary and loop.time() < deadline:
                await asyncio.sleep(0.01)
            self.assertTrue(ws.binary)
        finally:
            await ws.messages.put(None)
            await asyncio.wait_for(runtime, timeout=1)
            await runtime_state.sip.shutdown()
            remote.close()

    async def test_cancelled_tcp_close_releases_media_before_writer_drain(self) -> None:
        class Reservation:
            def __init__(self) -> None:
                self.releases = 0

            def release(self) -> None:
                self.releases += 1

        class BlockingTcpWriter:
            def __init__(self) -> None:
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                self.calls = 0

            async def close(self) -> None:
                self.calls += 1
                self.entered.set()
                await self.release.wait()

        class StreamWriter:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

            async def wait_closed(self) -> None:
                return None

        reservation = Reservation()
        rtp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rtcp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
            media_reservation=reservation,
            video_rtp_socket=rtp_socket,
            video_rtcp_socket=rtcp_socket,
        )
        audio_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        audio_socket.bind(("127.0.0.1", 0))
        client.audio_rtp_socket = audio_socket
        tcp_writer = BlockingTcpWriter()
        stream_writer = StreamWriter()
        client._tcp_writer = tcp_writer
        client.writer = stream_writer

        close_task = asyncio.create_task(client.close())
        await asyncio.wait_for(tcp_writer.entered.wait(), timeout=1)
        close_task.cancel()
        await asyncio.sleep(0)
        close_task.cancel()
        await asyncio.sleep(0)
        self.assertTrue(close_task.done())
        self.assertIsNotNone(client._close_task)
        self.assertFalse(client._close_task.done())
        self.assertEqual(reservation.releases, 1)
        self.assertEqual(audio_socket.fileno(), -1)
        self.assertIsNone(client.audio_rtp_socket)
        self.assertEqual(rtp_socket.fileno(), -1)
        self.assertEqual(rtcp_socket.fileno(), -1)
        self.assertFalse(stream_writer.closed)
        tcp_writer.release.set()
        with self.assertRaises(asyncio.CancelledError):
            await close_task
        await client.close()

        self.assertEqual(reservation.releases, 1)
        self.assertEqual(audio_socket.fileno(), -1)
        self.assertIsNone(client.audio_rtp_socket)
        self.assertEqual(rtp_socket.fileno(), -1)
        self.assertEqual(rtcp_socket.fileno(), -1)
        self.assertTrue(stream_writer.closed)
        self.assertIsNone(client.media_reservation)
        self.assertIsNone(client._tcp_writer)
        self.assertIsNone(client.writer)
        self.assertTrue(client._closed)

    async def test_concurrent_tcp_close_waiters_share_one_completion_barrier(self) -> None:
        class BlockingTcpWriter:
            def __init__(self) -> None:
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                self.calls = 0

            async def close(self) -> None:
                self.calls += 1
                self.entered.set()
                await self.release.wait()

        class StreamWriter:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

            async def wait_closed(self) -> None:
                return None

        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        tcp_writer = BlockingTcpWriter()
        stream_writer = StreamWriter()
        client._tcp_writer = tcp_writer
        client.writer = stream_writer

        first = asyncio.create_task(client.close())
        await asyncio.wait_for(tcp_writer.entered.wait(), timeout=1)
        second = asyncio.create_task(client.close())
        await asyncio.sleep(0)
        self.assertFalse(first.done())
        self.assertFalse(second.done())
        self.assertEqual(tcp_writer.calls, 1)

        tcp_writer.release.set()
        await asyncio.gather(first, second)
        self.assertTrue(stream_writer.closed)
        self.assertTrue(client._closed)

    async def test_udp_via_routes_provisional_and_cancel_independently_of_contact(self) -> None:
        for supports_rport in (False, True):
            with self.subTest(supports_rport=supports_rport):
                received = []
                misrouted = []
                acked = asyncio.Event()

                class MainListener(asyncio.DatagramProtocol):
                    def datagram_received(self, data, addr):
                        misrouted.append(sip.parse_message(data))

                class Peer(asyncio.DatagramProtocol):
                    def connection_made(self, transport):
                        self.transport = transport
                        self.invite = None

                    def respond(self, request, addr, status, reason):
                        via = sip.parse_via(request.header("Via"))
                        destination = (via.host, via.port)
                        via_value = request.header("Via")
                        if supports_rport:
                            destination = addr
                            via_value = via_value.replace(";rport", f";rport={addr[1]}")
                            via_value += f";received={addr[0]}"
                        headers = [(name, request.header(name)) for name in ("From", "Call-ID", "CSeq")]
                        headers.extend((("Via", via_value), ("To", request.header("To") + ";tag=peer")))
                        self.transport.sendto(sip.build_response(status, reason, headers), destination)

                    def datagram_received(self, data, addr):
                        request = sip.parse_message(data)
                        received.append((request, addr))
                        if request.method == "INVITE":
                            self.invite = request
                            self.respond(request, addr, 180, "Ringing")
                        elif request.method == "CANCEL":
                            self.respond(request, addr, 200, "OK")
                            self.respond(self.invite, addr, 487, "Request Terminated")
                        elif request.method == "ACK":
                            acked.set()

                loop = asyncio.get_running_loop()
                main, _ = await loop.create_datagram_endpoint(MainListener, local_addr=("127.0.0.1", 0))
                peer_transport, _ = await loop.create_datagram_endpoint(Peer, local_addr=("127.0.0.1", 0))
                main_port = main.get_extra_info("sockname")[1]
                client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="HA",
                    local_sip_port=main_port, local_rtp_port=41000)
                client.local_contact_uri = f"sip:HA@127.0.0.1:{main_port};transport=udp"
                try:
                    result = await client.invite(target="peer", remote_host="127.0.0.1",
                        remote_sip_port=peer_transport.get_extra_info("sockname")[1], timeout=1)
                    self.assertEqual(result, "ringing")
                    invite, source = received[0]
                    self.assertEqual(sip.parse_sip_uri(invite.header("Contact")).port, main_port)
                    self.assertEqual(sip.parse_via(invite.header("Via")).port, source[1])
                    self.assertNotEqual(source[1], main_port)
                    await client.close()
                    await asyncio.wait_for(acked.wait(), 1)
                    self.assertEqual([request.method for request, _ in received], ["INVITE", "CANCEL", "ACK"])
                    self.assertTrue(all(sip.parse_via(request.header("Via")).port == source[1]
                                        for request, _ in received))
                    self.assertEqual(received[1][0].header("Via"), invite.header("Via"))
                    self.assertEqual(client._invite_task.result(), "cancelled")
                    self.assertFalse(misrouted)
                    self.assertIsNone(client.transport)
                    self.assertTrue(client._closed)
                finally:
                    await client.close()
                    peer_transport.close()
                    main.close()

    async def test_close_completes_deferred_cancel_before_closing_transport(self) -> None:
        class FakeTransport:
            def __init__(self) -> None:
                self.sent: list[tuple[bytes, tuple[str, int]]] = []
                self.closed = False

            def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
                self.sent.append((data, addr))

            def close(self) -> None:
                self.closed = True

        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        transport = FakeTransport()
        client.transport = transport  # type: ignore[assignment]
        responses: asyncio.Queue[tuple[int, str, str]] = asyncio.Queue()

        async def read_response(_timeout: float):
            status, reason, method = await responses.get()
            return (
                sip.parse_message(
                    sip.build_response(
                        status,
                        reason,
                        [
                            (
                                "Via",
                                "SIP/2.0/UDP 127.0.0.1:5060;branch="
                                f"{client.dialog_ids.branch}",
                            ),
                            (
                                "From",
                                "<sip:HA@127.0.0.1>;tag="
                                f"{client.dialog_ids.local_tag}",
                            ),
                            ("To", "<sip:ESP@127.0.0.2>;tag=remote"),
                            ("Call-ID", client.dialog_ids.call_id),
                            ("CSeq", f"{client._invite_cseq} {method}"),
                        ],
                    )
                ),
                ("127.0.0.2", 5060),
            )

        client._read_response = read_response  # type: ignore[method-assign]
        owner = asyncio.create_task(
            client.invite(
                target="ESP",
                remote_host="127.0.0.2",
                remote_sip_port=5060,
            )
        )
        while not transport.sent:
            await asyncio.sleep(0)
        close_task = asyncio.create_task(client.close())
        await asyncio.sleep(0)
        self.assertFalse(close_task.done())
        self.assertEqual(
            [sip.parse_message(raw).method for raw, _addr in transport.sent],
            ["INVITE"],
        )

        responses.put_nowait((100, "Trying", "INVITE"))
        while not any(
            sip.parse_message(raw).method == "CANCEL"
            for raw, _addr in transport.sent
        ):
            await asyncio.sleep(0)
        responses.put_nowait((200, "OK", "CANCEL"))
        responses.put_nowait((487, "Request Terminated", "INVITE"))

        self.assertEqual(await asyncio.wait_for(owner, timeout=1), "cancelled")
        await asyncio.wait_for(close_task, timeout=1)

        self.assertIsNone(client.dialog)
        self.assertFalse(client.early_dialogs)
        self.assertTrue(client._closed)
        self.assertTrue(transport.closed)
        self.assertEqual(
            [sip.parse_message(raw).method for raw, _addr in transport.sent],
            ["INVITE", "CANCEL", "ACK"],
        )

    async def test_close_owns_final_waiter_and_acks_late_200_with_bye(self) -> None:
        class FakeTransport:
            def __init__(self) -> None:
                self.sent: list[tuple[bytes, tuple[str, int]]] = []
                self.closed = False

            def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
                self.sent.append((data, addr))

            def close(self) -> None:
                self.closed = True

        pcm = audio_format.AudioFormat(16000, "s16le", 1, 20)
        negotiated = sdp.audio_format_to_rtp(pcm, 96)
        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
            supported_formats=[pcm],
        )
        transport = FakeTransport()
        client.transport = transport  # type: ignore[assignment]
        responses: asyncio.Queue[
            tuple[sip.SipMessage, tuple[str, int]]
        ] = asyncio.Queue()

        async def read_response(_timeout: float):
            return await responses.get()

        def response(
            status: int,
            reason: str,
            method: str,
            *,
            body: bytes = b"",
        ) -> tuple[sip.SipMessage, tuple[str, int]]:
            headers = [
                (
                    "Via",
                    "SIP/2.0/UDP 127.0.0.1:5060;branch="
                    f"{client.dialog_ids.branch}",
                ),
                (
                    "From",
                    f"<sip:HA@127.0.0.1>;tag={client.dialog_ids.local_tag}",
                ),
                ("To", "<sip:ESP@127.0.0.2>;tag=remote"),
                ("Contact", "<sip:dialog@127.0.0.2:5090>"),
                ("Call-ID", client.dialog_ids.call_id),
                ("CSeq", f"{client._invite_cseq} {method}"),
            ]
            if body:
                headers.append(("Content-Type", "application/sdp"))
            return (
                sip.parse_message(sip.build_response(status, reason, headers, body)),
                ("127.0.0.2", 5060),
            )

        client._read_response = read_response  # type: ignore[method-assign]
        owner = asyncio.create_task(
            client.invite(
                target="ESP",
                remote_host="127.0.0.2",
                remote_sip_port=5060,
            )
        )
        while not transport.sent:
            await asyncio.sleep(0)
        responses.put_nowait(response(180, "Ringing", "INVITE"))
        self.assertEqual(await asyncio.wait_for(owner, timeout=1), "ringing")

        final_waiter = asyncio.create_task(client.wait_for_final(timeout=2))
        self.assertIsNotNone(client._invite_task)
        assert client._invite_task is not None
        self.assertFalse(client._invite_task.done())
        close_task = asyncio.create_task(client.close())
        while not any(
            sip.parse_message(raw).method == "CANCEL"
            for raw, _addr in transport.sent
        ):
            await asyncio.sleep(0)
        answer = sdp.build_answer_directional(
            "127.0.0.2",
            "127.0.0.2",
            42000,
            negotiated,
            negotiated,
        ).encode()
        responses.put_nowait(response(200, "OK", "INVITE", body=answer))

        self.assertEqual(
            await asyncio.wait_for(final_waiter, timeout=1),
            "cancelled",
        )
        await asyncio.wait_for(close_task, timeout=1)

        self.assertIsNone(client.dialog)
        self.assertTrue(client._closed)
        self.assertTrue(transport.closed)
        self.assertEqual(
            [sip.parse_message(raw).method for raw, _addr in transport.sent],
            ["INVITE", "CANCEL", "ACK", "BYE"],
        )

    async def test_cancelled_waiter_preserves_owned_reader_until_client_close(self) -> None:
        client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="HA",
                                          local_sip_port=5060, local_rtp_port=41000)
        client.dialog = types.SimpleNamespace(remote_host="127.0.0.2", session_timer=sip.SipSessionTimer())
        read_started, read_cancelled, release_read = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def blocked_read(_timeout):
            read_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                read_cancelled.set()
                await release_read.wait()
                raise

        client._read_response = blocked_read
        waiter = asyncio.create_task(client.wait_for_dialog_termination())
        try:
            await asyncio.wait_for(read_started.wait(), 1)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertFalse(read_cancelled.is_set())
            client.dialog = None
            closer = asyncio.create_task(client.close())
            await asyncio.wait_for(read_cancelled.wait(), 1)
            closer.cancel()
            await asyncio.sleep(0)
            self.assertTrue(closer.done())
            self.assertIsNotNone(client._close_task)
            self.assertFalse(client._close_task.done())
            release_read.set()
            with self.assertRaises(asyncio.CancelledError):
                await closer
            await client.close()
            self.assertIsNone(client._dialog_dispatcher)
        finally:
            release_read.set()
            client.dialog = None
            await client.close()

    async def test_udp_start_cannot_publish_transport_after_close(self) -> None:
        entered = asyncio.Event()
        release_endpoint = asyncio.Event()

        class Transport:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

            def get_extra_info(self, _name: str):
                return ("0.0.0.0", 5099)

        transport = Transport()

        async def create_endpoint(*_args, **_kwargs):
            entered.set()
            await release_endpoint.wait()
            return transport, object()

        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        loop = asyncio.get_running_loop()
        with patch.object(
            loop,
            "create_datagram_endpoint",
            new=create_endpoint,
        ):
            start_task = asyncio.create_task(client.start())
            await asyncio.wait_for(entered.wait(), timeout=1)
            await asyncio.wait_for(client.close(), timeout=1)
            release_endpoint.set()
            with self.assertRaisesRegex(RuntimeError, "closed while starting"):
                await start_task

        self.assertTrue(transport.closed)
        self.assertIsNone(client.transport)
        self.assertIsNone(client.protocol)
        self.assertTrue(client._closed)

    def test_video_endpoint_manager_requires_media_update_handler(self) -> None:
        async def on_invite(_invite):
            return None

        with self.assertRaisesRegex(ValueError, "media-update handler"):
            sip_endpoint.SipEndpointManager(
                host="0.0.0.0",
                port=5060,
                local_ip="127.0.0.1",
                local_rtp_port=41000,
                supported_formats=[
                    audio_format.AudioFormat(16000, "s16le", 1, 20)
                ],
                on_invite=on_invite,
                enable_video=True,
            )

    async def test_endpoint_manager_cancelled_partial_start_stops_both_servers(self) -> None:
        class Server:
            def __init__(self, *, blocked: bool = False) -> None:
                self.blocked = blocked
                self.entered = asyncio.Event()
                self.stop_calls = 0

            async def start(self) -> bool:
                self.entered.set()
                if self.blocked:
                    await asyncio.Event().wait()
                return True

            async def stop(self) -> None:
                self.stop_calls += 1

        udp = Server()
        tcp = Server(blocked=True)

        async def on_invite(_invite):
            return None

        manager = sip_endpoint.SipEndpointManager(
            host="0.0.0.0",
            port=5060,
            local_ip="127.0.0.1",
            local_rtp_port=41000,
            supported_formats=[
                audio_format.AudioFormat(16000, "s16le", 1, 20)
            ],
            on_invite=on_invite,
        )
        with (
            patch.object(sip_endpoint, "SipUdpServer", return_value=udp),
            patch.object(sip_endpoint, "SipTcpServer", return_value=tcp),
        ):
            starting = asyncio.create_task(manager.start())
            await asyncio.wait_for(tcp.entered.wait(), timeout=1)
            starting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(starting, timeout=1)

        self.assertEqual(udp.stop_calls, 1)
        self.assertEqual(tcp.stop_calls, 1)
        self.assertIsNone(manager.udp_server)
        self.assertIsNone(manager.tcp_server)

    async def test_endpoint_manager_stop_cancels_inflight_start_without_resurrection(self) -> None:
        class Server:
            def __init__(self, *, blocked: bool = False) -> None:
                self.blocked = blocked
                self.entered = asyncio.Event()
                self.stop_calls = 0

            async def start(self) -> bool:
                self.entered.set()
                if self.blocked:
                    await asyncio.Event().wait()
                return True

            async def stop(self) -> None:
                self.stop_calls += 1

        udp = Server()
        tcp = Server(blocked=True)

        async def on_invite(_invite):
            return None

        manager = sip_endpoint.SipEndpointManager(
            host="0.0.0.0",
            port=5060,
            local_ip="127.0.0.1",
            local_rtp_port=41000,
            supported_formats=[
                audio_format.AudioFormat(16000, "s16le", 1, 20)
            ],
            on_invite=on_invite,
        )
        with (
            patch.object(sip_endpoint, "SipUdpServer", return_value=udp),
            patch.object(sip_endpoint, "SipTcpServer", return_value=tcp),
        ):
            starting = asyncio.create_task(manager.start())
            await asyncio.wait_for(tcp.entered.wait(), timeout=1)
            await asyncio.wait_for(manager.stop(), timeout=1)
            with self.assertRaises(asyncio.CancelledError):
                await starting

        self.assertEqual(udp.stop_calls, 1)
        self.assertEqual(tcp.stop_calls, 1)
        self.assertIsNone(manager.udp_server)
        self.assertIsNone(manager.tcp_server)
        self.assertTrue(manager._stopped)

    async def test_trunk_stop_cannot_resurrect_delayed_tcp_connection(self) -> None:
        config = sip_trunk.SipTrunkConfig(options_interval=30,
            enabled=True,
            transport="tcp",
            server="127.0.0.1",
            port=5060,
            domain="127.0.0.1",
            username="ha",
            auth_username="ha",
            password="",
            expires=300,
        )
        trunk = sip_trunk.SipTrunkClient(
            config=config,
            local_ip="127.0.0.1",
            local_sip_port=5060,
        )
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        release = asyncio.Event()
        reader = asyncio.StreamReader()

        class Writer:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

            async def wait_closed(self) -> None:
                return None

            def is_closing(self) -> bool:
                return self.closed

            def get_extra_info(self, _name: str):
                return ("127.0.0.1", 5060)

        writer = Writer()

        async def delayed_open_connection(*_args, **_kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            return reader, writer

        with patch.object(
            sip_trunk.asyncio,
            "open_connection",
            new=delayed_open_connection,
        ):
            starting = asyncio.create_task(trunk.start())
            await asyncio.wait_for(entered.wait(), timeout=1)
            stopping = asyncio.create_task(trunk.stop())
            await asyncio.wait_for(cancelled.wait(), timeout=1)
            self.assertFalse(stopping.done())
            release.set()
            await asyncio.wait_for(stopping, timeout=1)
            await asyncio.wait_for(starting, timeout=1)

        self.assertTrue(writer.closed)
        self.assertTrue(trunk._stopped)
        self.assertIsNone(trunk.reader)
        self.assertIsNone(trunk.writer)
        self.assertIsNone(trunk._tcp_writer)
        self.assertIsNone(trunk._receive_task)
        self.assertIsNone(trunk._refresh_task)

    async def test_video_capable_trunk_profile_negotiates_h264_end_to_end(self) -> None:
        local = "127.0.0.1"
        with _reserved_udp_ports(5) as ports:
            sip_port, server_audio, server_video, client_audio, client_video = ports
        audio = audio_format.AudioFormat(16000, "s16le", 1, 20)
        seen: dict[str, object] = {}

        async def on_invite(invite):
            seen["video"] = invite.video_format
            seen["local_video"] = invite.local_video_format
            seen["video_payload_types"] = invite.remote_video_payload_types
            self.assertIsNotNone(invite.video_format)
            answer = sdp.build_answer_directional(
                local,
                local,
                server_audio,
                invite.send_format,
                invite.recv_format,
                recv_formats=invite.recv_formats,
                dtmf_direction=invite.dtmf_direction,
                remote_sdp=invite.remote_sdp,
                video_port=server_video,
                video_format=invite.recv_video_format,
                video_direction="sendrecv",
            )
            return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer, media_contract=invite)

        server = sip_listener.SipUdpServer(
            host=local,
            port=sip_port,
            local_ip=local,
            local_rtp_port=server_audio,
            supported_formats=[audio],
            on_invite=on_invite,
            enable_video=True,
        )
        self.assertTrue(await server.start())
        client = sip_client.SipCallClient(
            local_ip=local,
            local_name="HA Mare",
            local_sip_port=5060,
            local_rtp_port=client_audio,
            supported_formats=[audio],
            local_video_rtp_port=client_video,
            video_formats=(sdp.DEFAULT_H264_FORMAT,),
            video_direction="sendrecv",
            username="390000000001",
            auth_username="390000000001",
            password="test-only",
        )
        try:
            self.assertEqual(
                await client.invite(
                    target="390000000002",
                    remote_host=local,
                    remote_sip_port=sip_port,
                ),
                "in_call",
            )
            self.assertIsNotNone(client.dialog)
            assert client.dialog is not None
            self.assertIsNotNone(client.dialog.video_format)
            assert client.dialog.video_format is not None
            self.assertEqual(client.dialog.video_format.encoding, "H264")
            self.assertIsNotNone(client.dialog.local_video_format)
            assert client.dialog.local_video_format is not None
            self.assertEqual(client.dialog.local_video_format.encoding, "H264")
            self.assertEqual(client.dialog.remote_video_rtp_port, server_video)
            self.assertEqual(client.dialog.local_video_direction, "sendrecv")
            self.assertIsNotNone(seen.get("video"))
            self.assertIsNotNone(seen.get("local_video"))
            self.assertEqual(
                seen.get("video_payload_types"),
                (sdp.DEFAULT_H264_FORMAT.payload_type,),
            )
        finally:
            self.assertEqual(await client.terminate(), "remote_hangup")
            await client.close()
            await server.stop()

    async def test_outbound_dialog_keeps_h264_offer_and_answer_levels(self) -> None:
        local = "127.0.0.1"
        with _reserved_udp_ports(5) as ports:
            sip_port, server_audio, server_video, client_audio, client_video = ports
        audio = audio_format.AudioFormat(16000, "s16le", 1, 20)
        high = sdp.RtpVideoFormat(
            payload_type=103,
            profile_level_id="42801f",
            level_asymmetry_allowed=True,
        )

        async def on_invite(invite):
            self.assertEqual(invite.video_format.profile_level_id, "42801f")
            low_answer = sdp.RtpVideoFormat(
                payload_type=invite.video_format.payload_type,
                profile_level_id="42800d",
                packetization_mode=invite.video_format.packetization_mode,
                level_asymmetry_allowed=True,
                direction=invite.video_format.direction,
                transport_profile=invite.video_format.transport_profile,
            )
            answer = sdp.build_answer_directional(
                local,
                local,
                server_audio,
                invite.send_format,
                invite.recv_format,
                recv_formats=invite.recv_formats,
                dtmf_direction=invite.dtmf_direction,
                remote_sdp=invite.remote_sdp,
                video_port=server_video,
                video_format=low_answer,
                video_direction="sendrecv",
            )
            return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer, media_contract=invite)

        server = sip_listener.SipUdpServer(
            host=local,
            port=sip_port,
            local_ip=local,
            local_rtp_port=server_audio,
            supported_formats=[audio],
            on_invite=on_invite,
            enable_video=True,
        )
        self.assertTrue(await server.start())
        client = sip_client.SipCallClient(
            local_ip=local,
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=client_audio,
            supported_formats=[audio],
            local_video_rtp_port=client_video,
            video_formats=(high,),
            video_direction="sendrecv",
        )
        try:
            result = await client.invite(
                target="peer",
                remote_host=local,
                remote_sip_port=sip_port,
            )
            self.assertEqual(result, "in_call")
            self.assertIsNotNone(client.dialog)
            assert client.dialog is not None
            self.assertEqual(
                client.dialog.send_video_format.profile_level_id,
                "42800d",
            )
            self.assertEqual(
                client.dialog.recv_video_format.profile_level_id,
                "42801f",
            )
        finally:
            self.assertEqual(await client.terminate(), "remote_hangup")
            await client.close()
            await server.stop()

    async def test_invite_100_trying_stops_udp_retransmission_without_reporting_ringing(self) -> None:
        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        sends: list[bytes] = []
        read_timeouts: list[float] = []

        async def fake_start() -> None:
            return None

        async def fake_send(raw: bytes, _host: str, _port: int) -> None:
            sends.append(raw)

        async def fake_read(timeout: float):
            read_timeouts.append(timeout)
            if len(read_timeouts) > 1:
                return None
            response = sip.build_response(
                100,
                "Trying",
                [
                    ("Via", f"SIP/2.0/UDP 127.0.0.1:5060;branch={client.dialog_ids.branch}"),
                    ("From", f"<sip:HA@127.0.0.1>;tag={client.dialog_ids.local_tag}"),
                    ("To", "<sip:ESP@127.0.0.2>"),
                    ("Call-ID", client.dialog_ids.call_id),
                    ("CSeq", f"{client._invite_cseq} INVITE"),
                ],
            )
            return sip.parse_message(response), ("127.0.0.2", 5060)

        client.start = fake_start  # type: ignore[method-assign]
        client._send_raw = fake_send  # type: ignore[method-assign]
        client._read_response = fake_read  # type: ignore[method-assign]

        result = await client.invite(
            target="ESP",
            remote_host="127.0.0.2",
            remote_sip_port=5060,
            timeout=2.0,
        )

        self.assertEqual(result, "timeout")
        self.assertEqual(len(sends), 1)
        self.assertGreater(read_timeouts[-1], 1.0)

    async def test_invite_tries_next_rfc3263_target_before_provisional(self) -> None:
        selected: list[tuple[str, int]] = []
        sent_branches: list[str] = []

        class Resolver:
            async def resolve(self, *_args, **_kwargs):
                return (
                    types.SimpleNamespace(
                        endpoints=lambda: (("192.0.2.20", 5060, "TCP"),)
                    ),
                    types.SimpleNamespace(
                        endpoints=lambda: (("192.0.2.21", 5060, "TCP"),)
                    ),
                )

        client = sip_client.SipCallClient(
            local_ip="192.0.2.10",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
            signaling_transport="TCP",
            target_resolver=Resolver(),
        )

        async def select(host: str, port: int) -> None:
            selected.append((host, port))
            client._resolved_signaling_target = (host, port)

        async def send(raw: bytes, _host: str, _port: int) -> None:
            sent_branches.append(sip.parse_via(sip.parse_message(raw).header("Via")).branch)

        reads = 0

        async def read(_timeout: float):
            nonlocal reads
            reads += 1
            if reads == 1:
                return None
            response = sip.build_response(
                180,
                "Ringing",
                [
                    (
                        "Via",
                        f"SIP/2.0/TCP 192.0.2.10:5060;branch={client.dialog_ids.branch}",
                    ),
                    ("From", f"<sip:HA@192.0.2.10>;tag={client.dialog_ids.local_tag}"),
                    ("To", "<sip:ESP@example.test>;tag=remote"),
                    ("Call-ID", client.dialog_ids.call_id),
                    ("CSeq", f"{client._invite_cseq} INVITE"),
                ],
            )
            return sip.parse_message(response), selected[-1]

        client._select_initial_signaling_target = select  # type: ignore[method-assign]
        client._send_raw = send  # type: ignore[method-assign]
        client._read_response = read  # type: ignore[method-assign]

        result = await client.invite(
            target="ESP",
            remote_host="example.test",
            remote_sip_port=5060,
            request_uri="sip:ESP@example.test",
            timeout=1,
        )

        self.assertEqual(result, "ringing")
        self.assertEqual(selected, [("192.0.2.20", 5060), ("192.0.2.21", 5060)])
        self.assertEqual(len(sent_branches), 2)
        self.assertNotEqual(sent_branches[0], sent_branches[1])

    async def test_video_offer_obeys_remote_rejection_without_losing_audio(self) -> None:
        """Video-capable callers negotiate audio-only without a contact override."""
        received = []

        class Peer(asyncio.DatagramProtocol):
            mode = "rejected"

            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, raw, addr):
                message = sip.parse_message(raw)
                received.append(message)
                if message.method not in {"INVITE", "BYE"}:
                    return
                headers = [(name, message.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
                to = message.header("To")
                headers.append(("To", to if ";tag=" in to else to + ";tag=peer"))
                body = b""
                if message.method == "INVITE":
                    port = self.transport.get_extra_info("sockname")[1]
                    headers.extend((("Contact", f"<sip:peer@127.0.0.1:{port}>"),
                                    ("Content-Type", "application/sdp")))
                    offered = sdp.offered_video_formats(message.body)[0]
                    pt = offered.payload_type
                    video_port = 0 if self.mode == "rejected" else 45002
                    direction = "inactive" if self.mode == "inactive" else "sendonly"
                    body = (
                        "v=0\r\no=peer 1 1 IN IP4 127.0.0.1\r\ns=peer\r\n"
                        "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                        "m=audio 45000 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\n"
                        "a=ptime:20\r\na=sendrecv\r\n"
                        f"m=video {video_port} RTP/AVP {pt}\r\n"
                        f"a=rtpmap:{pt} H264/90000\r\n"
                        f"a=fmtp:{pt} profile-level-id={offered.profile_level_id};packetization-mode=1;level-asymmetry-allowed=1\r\n"
                        f"a={direction}\r\n"
                    ).encode()
                self.transport.sendto(sip.build_response(200, "OK", headers, body), addr)

        transport, peer = await asyncio.get_running_loop().create_datagram_endpoint(
            Peer, local_addr=("127.0.0.1", 0)
        )
        port = transport.get_extra_info("sockname")[1]
        try:
            for offer_direction in ("recvonly", "sendrecv"):
                for mode in ("rejected", "inactive", "accepted"):
                    with self.subTest(offer_direction=offer_direction, mode=mode):
                        peer.mode = mode
                        client = sip_client.SipCallClient(
                            local_ip="127.0.0.1", local_name="Browser", local_sip_port=0,
                            local_rtp_port=41000, signaling_transport="UDP",
                            include_common_codecs=True, local_video_rtp_port=41002,
                            video_formats=(sdp.DEFAULT_H264_FORMAT,), video_direction=offer_direction,
                        )
                        try:
                            self.assertEqual(await client.invite(
                                target="peer", remote_host="127.0.0.1", remote_sip_port=port,
                                request_uri=f"sip:peer@127.0.0.1:{port}", timeout=2,
                            ), "in_call")
                            self.assertEqual(client.dialog.local_audio_direction, "sendrecv")
                            self.assertEqual(client.dialog.send_format.encoding, "PCMA")
                            self.assertEqual(client.dialog.local_video_direction,
                                             "recvonly" if mode == "accepted" else "inactive")
                            if mode == "rejected":
                                self.assertIsNone(client.dialog.video_format)
                                self.assertEqual(client.dialog.remote_video_rtp_port, 0)
                            await client.terminate()
                        finally:
                            await client.close()
                        self.assertIsNone(client.transport)
            self.assertEqual(sum(m.method == "BYE" for m in received), 6)
        finally:
            transport.close()

    async def test_jpeg_camera_answers_browser_call_without_browser_camera(self) -> None:
        """A camera-only peer sends JPEG after a receive-only browser offer."""
        received = []

        class CameraPeer(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                request = sip.parse_message(data)
                received.append(request)
                if request.method not in {"INVITE", "BYE"}:
                    return
                headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
                to = request.header("To")
                headers.append(("To", to if ";tag=" in to else to + ";tag=camera"))
                body = b""
                if request.method == "INVITE":
                    host, port = self.transport.get_extra_info("sockname")[:2]
                    headers.extend((("Contact", f"<sip:camera@{host}:{port}>"),
                                    ("Content-Type", "application/sdp")))
                    fmt = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
                    body = sdp.build_answer_directional(
                        "127.0.0.1", "127.0.0.1", 45000, fmt, fmt,
                        remote_sdp=request.body, video_port=45002,
                        video_format=sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"),
                        video_direction="sendonly",
                    ).encode()
                self.transport.sendto(sip.build_response(200, "OK", headers, body), addr)

        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            CameraPeer, local_addr=("127.0.0.1", 0)
        )
        port = transport.get_extra_info("sockname")[1]
        try:
            for _ in range(2):
                client = sip_client.SipCallClient(
                    local_ip="127.0.0.1", local_name="Browser", local_sip_port=0,
                    local_rtp_port=41000, signaling_transport="UDP",
                    include_common_codecs=True, local_video_rtp_port=41002,
                    video_formats=sdp.video_offer_formats_for_target_codec("jpeg"),
                    video_direction="recvonly",
                )
                try:
                    self.assertEqual(await client.invite(
                        target="camera", remote_host="127.0.0.1", remote_sip_port=port,
                        request_uri=f"sip:camera@127.0.0.1:{port}", timeout=2,
                    ), "in_call")
                    offer = next(item for item in reversed(received) if item.method == "INVITE")
                    self.assertEqual(sdp.parse_video_sdp(offer.body)["direction"], "recvonly")
                    self.assertEqual([fmt.encoding for fmt in sdp.offered_video_formats(offer.body)], ["JPEG"])
                    self.assertEqual(client.dialog.local_video_direction, "recvonly")
                    self.assertEqual(client.dialog.recv_video_format.encoding, "JPEG")
                    self.assertEqual(client.dialog.recv_video_format.payload_type, 26)
                    self.assertEqual(client.dialog.local_audio_direction, "sendrecv")
                    await client.terminate()
                finally:
                    await client.close()
                self.assertIsNone(client.transport)
                self.assertIsNone(client.writer)
            self.assertEqual(sum(item.method == "BYE" for item in received), 2)
        finally:
            transport.close()

    async def test_video_invite_recovers_on_real_udp_only_peer_and_redials(
        self,
    ) -> None:
        received = []

        class Peer(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                request = sip.parse_message(data)
                received.append(request)
                if request.method not in {"INVITE", "BYE"}:
                    return
                headers = [
                    (key, request.header(key))
                    for key in ("Via", "From", "Call-ID", "CSeq")
                ]
                headers.append(
                    (
                        "To",
                        request.header("To")
                        if ";tag=" in request.header("To")
                        else request.header("To") + ";tag=panel",
                    )
                )
                body = b""
                if request.method == "INVITE":
                    host, port = self.transport.get_extra_info("sockname")[:2]
                    headers.extend(
                        (
                            ("Contact", f"<sip:panel@{host}:{port};transport=udp>"),
                            ("Content-Type", "application/sdp"),
                        )
                    )
                    fmt = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
                    video = sdp.offered_video_formats(request.body)[0]
                    body = sdp.build_answer_directional(
                        "127.0.0.1",
                        "127.0.0.1",
                        45000,
                        fmt,
                        fmt,
                        remote_sdp=request.body,
                        video_port=45002,
                        video_format=video,
                        video_direction="recvonly",
                    ).encode()
                self.transport.sendto(
                    sip.build_response(200, "OK", headers, body), addr
                )

        transport, _peer = await asyncio.get_running_loop().create_datagram_endpoint(
            Peer, local_addr=("127.0.0.1", 0)
        )
        port = transport.get_extra_info("sockname")[1]
        # Reserve the matching TCP port without listening: connect gets a real RST.
        refused_tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        refused_tcp.bind(("127.0.0.1", port))
        try:
            for initial_direction in ("sendrecv", "recvonly"):
                client = sip_client.SipCallClient(
                    local_ip="127.0.0.1",
                    local_name="Caller",
                    local_sip_port=0,
                    local_rtp_port=41000,
                    signaling_transport="UDP",
                    include_common_codecs=True,
                    local_video_rtp_port=41002,
                    video_formats=sdp.DEFAULT_VIDEO_FORMATS,
                    video_direction=initial_direction,
                    generic_video_relay=True,
                )
                try:
                    with self.assertLogs(sip_client._LOGGER, level="DEBUG") as logs:
                        result = await client.invite(
                            target="panel",
                            remote_host="127.0.0.1",
                            remote_sip_port=port,
                            request_uri=f"sip:panel@127.0.0.1:{port}",
                            timeout=2,
                        )
                    self.assertEqual(result, "in_call")
                    self.assertEqual(client.signaling_transport, "UDP")
                    self.assertIsNotNone(client.dialog)
                    self.assertIsNotNone(client.dialog.video_format)
                    self.assertIn(
                        "error_type=ConnectionRefusedError", "\n".join(logs.output)
                    )
                    self.assertIn(
                        "SIP initial target unavailable", "\n".join(logs.output)
                    )
                    self.assertEqual(client.dialog.local_audio_direction, "sendrecv")
                    self.assertEqual(client.dialog.local_video_direction,
                                     "sendonly" if initial_direction == "sendrecv" else "inactive")
                    call_id = client.dialog.call_id
                    audio = (client.dialog.send_format, client.dialog.recv_format)
                    for direction, effective in (("recvonly", "inactive"), ("sendrecv", "sendonly")):
                        previous = client.dialog
                        candidate = await client.async_prepare_video_reinvite(
                            local_video_rtp_port=41002,
                            video_formats=sdp.DEFAULT_VIDEO_FORMATS,
                            video_direction=direction, timeout=2,
                        )
                        self.assertIsNotNone(candidate)
                        self.assertEqual(candidate.local_video_direction, effective)
                        self.assertEqual(candidate.local_audio_direction, "sendrecv")
                        self.assertEqual((candidate.send_format, candidate.recv_format), audio)
                        self.assertTrue(client.commit_prepared_reinvite(previous, candidate))
                        self.assertEqual(client.dialog.call_id, call_id)
                    self.assertEqual(await client.terminate(), "remote_hangup")
                finally:
                    await client.close()
                self.assertIsNone(client.transport)
                self.assertIsNone(client.writer)
                self.assertIsNone(client.dialog)
            self.assertEqual([r.method for r in received], (["INVITE", "ACK"] * 3 + ["BYE"]) * 2)
        finally:
            refused_tcp.close()
            transport.close()

    async def test_size_triggered_tcp_fallback_requires_connection_rejection(
        self,
    ) -> None:
        cases = (
            (
                "refused",
                "UDP",
                (ConnectionRefusedError(errno.ECONNREFUSED, "refused"),),
                False,
                "busy",
                "UDP",
            ),
            (
                "reset",
                "UDP",
                (ConnectionResetError(errno.ECONNRESET, "reset"),),
                False,
                "busy",
                "UDP",
            ),
            (
                "protocol",
                "UDP",
                (OSError(errno.ENOPROTOOPT, "protocol unreachable"),),
                False,
                "busy",
                "UDP",
            ),
            (
                "timeout",
                "UDP",
                (TimeoutError(errno.ETIMEDOUT, "timeout"),),
                False,
                "transport_unreachable",
                "TCP",
            ),
            (
                "permission",
                "UDP",
                (PermissionError(errno.EACCES, "denied"),),
                False,
                "transport_unreachable",
                "TCP",
            ),
            (
                "mixed",
                "UDP",
                (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), TimeoutError()),
                False,
                "transport_unreachable",
                "TCP",
            ),
            (
                "second_tcp",
                "UDP",
                (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), None),
                False,
                "busy",
                "TCP",
            ),
            (
                "explicit_tcp",
                "TCP",
                (ConnectionRefusedError(errno.ECONNREFUSED, "refused"),),
                False,
                "transport_unreachable",
                "TCP",
            ),
            (
                "tls",
                "TLS",
                (ConnectionRefusedError(errno.ECONNREFUSED, "refused"),),
                False,
                "transport_unreachable",
                "TLS",
            ),
            (
                "cancel",
                "UDP",
                (ConnectionRefusedError(errno.ECONNREFUSED, "refused"),),
                True,
                "cancelled",
                "TCP",
            ),
        )
        for name, initial, failures, cancel, expected, final_transport in cases:
            with self.subTest(name=name):
                attempts = []
                sent = []

                class Resolver:
                    async def resolve(self, _uri, *, transport):
                        return (
                            types.SimpleNamespace(
                                endpoints=lambda: tuple(
                                    (f"192.0.2.{20 + i}", 5060, transport)
                                    for i in range(
                                        len(failures) if transport != "UDP" else 1
                                    )
                                )
                            ),
                        )

                client = sip_client.SipCallClient(
                    local_ip="192.0.2.10",
                    local_name="Caller",
                    local_sip_port=5060,
                    local_rtp_port=41000,
                    signaling_transport=initial,
                    target_resolver=Resolver(),
                    include_common_codecs=True,
                    local_video_rtp_port=41002,
                    video_formats=sdp.DEFAULT_VIDEO_FORMATS,
                )

                async def select(host, port):
                    attempts.append(client.signaling_transport)
                    client._resolved_signaling_target = (host, port)
                    client.local_sip_port = 51000 + len(attempts)
                    if client.signaling_transport != "UDP":
                        if cancel:
                            self.assertTrue(client.request_cancel())
                        failure = failures[int(host.rsplit(".", 1)[1]) - 20]
                        if failure is not None:
                            raise failure

                async def send(raw, _host, _port):
                    sent.append(raw)

                async def read(_timeout):
                    request = sip.parse_message(sent[0])
                    headers = [
                        (key, request.header(key))
                        for key in ("Via", "From", "Call-ID", "CSeq")
                    ]
                    headers.append(("To", request.header("To") + ";tag=remote"))
                    return sip.parse_message(
                        sip.build_response(486, "Busy Here", headers)
                    ), ("192.0.2.20", 5060)

                client._select_initial_signaling_target = select
                client._send_raw = send
                client._read_response = read
                uri = "sip:panel@192.0.2.20;line=registered"
                if initial != "UDP":
                    uri += ";transport=" + initial.lower()
                try:
                    with self.assertLogs(sip_client._LOGGER, level="DEBUG") as logs:
                        result = await client.invite(
                            target="panel",
                            remote_host="192.0.2.20",
                            remote_sip_port=5060,
                            request_uri=uri,
                            timeout=1,
                        )
                    self.assertEqual(result, expected)
                    self.assertEqual(client.signaling_transport, final_transport)
                    self.assertIn(
                        "call_id=" + client.dialog_ids.call_id, "\n".join(logs.output)
                    )
                    self.assertIn("error_type=", "\n".join(logs.output))
                    invites = [
                        sip.parse_message(raw)
                        for raw in sent
                        if raw.startswith(b"INVITE ")
                    ]
                    if expected == "busy":
                        self.assertEqual(len(invites), 1)
                        self.assertIn(
                            "SIP/2.0/" + final_transport, invites[0].header("Via")
                        )
                        self.assertIn(
                            ":" + str(client.local_sip_port),
                            invites[0].header("Contact"),
                        )
                        if final_transport == "UDP":
                            self.assertEqual(attempts, ["UDP", "TCP", "UDP"])
                            self.assertEqual(invites[0].uri, uri)
                            self.assertNotIn(
                                "transport=tcp", invites[0].header("Contact")
                            )
                            self.assertIn(
                                "SIP initial target unavailable",
                                "\n".join(logs.output),
                            )
                    else:
                        self.assertEqual(invites, [])
                        if "TCP" in attempts:
                            self.assertNotIn("UDP", attempts[attempts.index("TCP") + 1:])
                finally:
                    await client.close()

    async def test_large_udp_invite_is_rebuilt_and_sent_over_tcp(self) -> None:
        resolved_transports: list[str] = []
        selected: list[tuple[str, int, str]] = []
        sent: list[bytes] = []

        class Resolver:
            async def resolve(self, _uri, *, transport):
                resolved_transports.append(transport)
                return (
                    types.SimpleNamespace(
                        endpoints=lambda: (("192.0.2.20", 5060, transport),)
                    ),
                )

        client = sip_client.SipCallClient(
            local_ip="192.0.2.10",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
            signaling_transport="UDP",
            target_resolver=Resolver(),
            include_common_codecs=True,
            local_video_rtp_port=41002,
            video_formats=sdp.DEFAULT_VIDEO_FORMATS,
            video_direction="recvonly",
        )

        async def select(host: str, port: int) -> None:
            selected.append((host, port, client.signaling_transport))
            client._resolved_signaling_target = (host, port)

        async def send(raw: bytes, _host: str, _port: int) -> None:
            sent.append(raw)

        async def read(_timeout: float):
            if not sent:
                return None
            request = sip.parse_message(sent[-1])
            response = sip.build_response(
                180,
                "Ringing",
                [
                    ("Via", request.header("Via")),
                    ("From", request.header("From")),
                    ("To", f'{request.header("To")};tag=remote'),
                    ("Call-ID", request.header("Call-ID")),
                    ("CSeq", request.header("CSeq")),
                ],
            )
            return sip.parse_message(response), ("192.0.2.20", 5060)

        client._select_initial_signaling_target = select  # type: ignore[method-assign]
        client._send_raw = send  # type: ignore[method-assign]
        client._read_response = read  # type: ignore[method-assign]

        result = await client.invite(
            target="ESP",
            remote_host="192.0.2.20",
            remote_sip_port=5060,
            request_uri="sip:ESP@192.0.2.20",
            timeout=1,
        )

        self.assertEqual(result, "ringing")
        self.assertEqual(resolved_transports, ["UDP", "TCP"])
        self.assertEqual(selected[-1], ("192.0.2.20", 5060, "TCP"))
        invite = sip.parse_message(sent[-1])
        self.assertGreater(len(sent[-1]), 1300)
        self.assertIn("SIP/2.0/TCP", invite.header("Via"))
        self.assertEqual(invite.uri, "sip:ESP@192.0.2.20")
        self.assertIn("transport=tcp", invite.header("Contact"))

    async def test_large_invite_uses_tcp_even_for_explicit_udp_peer(self) -> None:
        resolved_transports: list[str] = []
        sent: list[bytes] = []

        class Resolver:
            async def resolve(self, _uri, *, transport):
                resolved_transports.append(transport)
                return (
                    types.SimpleNamespace(
                        endpoints=lambda: (("192.0.2.20", 5060, transport),)
                    ),
                )

        client = sip_client.SipCallClient(
            local_ip="192.0.2.10",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
            signaling_transport="UDP",
            target_resolver=Resolver(),
            include_common_codecs=True,
            local_video_rtp_port=41002,
            video_formats=sdp.DEFAULT_VIDEO_FORMATS,
            video_direction="recvonly",
        )

        async def select(host: str, port: int) -> None:
            client._resolved_signaling_target = (host, port)

        async def send(raw: bytes, _host: str, _port: int) -> None:
            sent.append(raw)

        async def read(_timeout: float):
            request = sip.parse_message(sent[-1])
            response = sip.build_response(
                180,
                "Ringing",
                [
                    ("Via", request.header("Via")),
                    ("From", request.header("From")),
                    ("To", f'{request.header("To")};tag=remote'),
                    ("Call-ID", request.header("Call-ID")),
                    ("CSeq", request.header("CSeq")),
                ],
            )
            return sip.parse_message(response), ("192.0.2.20", 5060)

        client._select_initial_signaling_target = select  # type: ignore[method-assign]
        client._send_raw = send  # type: ignore[method-assign]
        client._read_response = read  # type: ignore[method-assign]

        result = await client.invite(
            target="ESP",
            remote_host="192.0.2.20",
            remote_sip_port=5060,
            request_uri="sip:ESP@192.0.2.20;transport=udp",
            timeout=1,
        )

        self.assertEqual(result, "ringing")
        self.assertEqual(resolved_transports, ["UDP", "TCP"])
        invite = sip.parse_message(sent[-1])
        self.assertGreater(len(sent[-1]), 1300)
        self.assertIn("SIP/2.0/TCP", invite.header("Via"))
        self.assertIn("transport=udp", invite.uri)
        self.assertIn("transport=tcp", invite.header("Contact"))

    async def test_large_invite_uses_tcp_to_configured_outbound_proxy(self) -> None:
        resolved_transports: list[str] = []
        sent: list[bytes] = []

        class Resolver:
            async def resolve(self, _uri, *, transport):
                resolved_transports.append(transport)
                return (
                    types.SimpleNamespace(
                        endpoints=lambda: (("192.0.2.20", 5060, transport),)
                    ),
                )

        client = sip_client.SipCallClient(
            local_ip="192.0.2.10",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
            signaling_transport="UDP",
            target_resolver=Resolver(),
            outbound_proxy="sip:proxy.example:5060;transport=udp",
            include_common_codecs=True,
            local_video_rtp_port=41002,
            video_formats=sdp.DEFAULT_VIDEO_FORMATS,
            video_direction="recvonly",
        )

        async def select(host: str, port: int) -> None:
            client._resolved_signaling_target = (host, port)

        async def send(raw: bytes, _host: str, _port: int) -> None:
            sent.append(raw)

        async def read(_timeout: float):
            request = sip.parse_message(sent[-1])
            response = sip.build_response(
                180,
                "Ringing",
                [
                    ("Via", request.header("Via")),
                    ("From", request.header("From")),
                    ("To", f'{request.header("To")};tag=remote'),
                    ("Call-ID", request.header("Call-ID")),
                    ("CSeq", request.header("CSeq")),
                ],
            )
            return sip.parse_message(response), ("192.0.2.20", 5060)

        client._select_initial_signaling_target = select  # type: ignore[method-assign]
        client._send_raw = send  # type: ignore[method-assign]
        client._read_response = read  # type: ignore[method-assign]

        result = await client.invite(
            target="ESP",
            remote_host="proxy.example",
            remote_sip_port=5060,
            request_uri="sip:ESP@example.test;transport=udp",
            timeout=1,
        )

        self.assertEqual(result, "ringing")
        self.assertEqual(resolved_transports, ["UDP", "TCP"])
        self.assertGreater(len(sent[-1]), 1300)
        invite = sip.parse_message(sent[-1])
        self.assertIn("SIP/2.0/TCP", invite.header("Via"))
        self.assertIn("transport=udp", invite.uri)
        self.assertIn("transport=tcp", invite.header("Contact"))

    async def test_tls_client_verifies_logical_route_name(self) -> None:
        context = object()
        observed: dict[str, object] = {}

        class Writer:
            def is_closing(self) -> bool:
                return False

            def close(self) -> None:
                return None

            async def wait_closed(self) -> None:
                return None

            def get_extra_info(self, _name: str):
                return None

            def write(self, _data: bytes) -> None:
                return None

            async def drain(self) -> None:
                return None

        async def open_connection(host: str, port: int, **kwargs):
            observed.update(host=host, port=port, **kwargs)
            return asyncio.StreamReader(), Writer()

        client = sip_client.SipCallClient(
            local_ip="192.0.2.10",
            local_name="HA",
            local_sip_port=5061,
            local_rtp_port=41000,
            signaling_transport="TLS",
            tls_context=context,  # type: ignore[arg-type]
        )
        client._signaling_nominal = ("service.example", 5061)
        client._resolved_signaling_target = ("192.0.2.40", 5061)
        client._tls_server_name = "service.example"
        with patch.object(
            sip_client.asyncio,
            "open_connection",
            new=open_connection,
        ):
            await client._connect_tcp("service.example", 5061)

        self.assertEqual(observed["host"], "192.0.2.40")
        self.assertEqual(observed["port"], 5061)
        self.assertIs(observed["ssl"], context)
        self.assertEqual(observed["server_hostname"], "service.example")
        await client.close()

    def test_sips_outbound_proxy_selects_signaling_target(self) -> None:
        client = sip_client.SipCallClient(
            local_ip="192.0.2.10",
            local_name="HA",
            local_sip_port=5061,
            local_rtp_port=41000,
            outbound_proxy="sips:proxy.example:5061;transport=tls",
        )

        self.assertEqual(
            client._signaling_target("service.example", 5060),
            ("proxy.example", 5061),
        )

    async def test_outbound_client_advertises_bound_socket_port(self) -> None:
        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="Casa",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        try:
            await client.start()
            self.assertNotEqual(client.local_sip_port, 5060)
            self.assertGreater(client.local_sip_port, 0)
        finally:
            await client.close()

    def test_sip_listener_prefers_standard_display_identity(self) -> None:
        body = sdp.build_offer(
            "192.168.1.47",
            "192.168.1.47",
            40000,
            [audio_format.AudioFormat(16000, "s16le", 1, 32)],
        ).encode()
        raw = sip.build_request(
            "INVITE",
            "sip:spotpear_ball_v2@192.168.1.10",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.47:5060;branch=z9hG4bKdisplay"),
                (
                    "From",
                    '"Waveshare S3 Audio" <sip:waveshare_s3_audio@192.168.1.47>;tag=src',
                ),
                (
                    "To",
                    '"Spotpear Ball v2" <sip:spotpear_ball_v2@192.168.1.10>',
                ),
                ("Call-ID", "call-display"),
                ("CSeq", "1 INVITE"),
                ("Contact", "<sip:Waveshare_S3_Audio@192.168.1.47:5060>"),
                ("Content-Type", "application/sdp"),
                ("X-Voip-Stack-Caller-Name", "Legacy Caller"),
                ("X-Voip-Stack-Dest-Name", "Legacy Target"),
                ("X-Voip-Stack-Caller-Route", "legacy_caller"),
                ("X-Voip-Stack-Dest-Route", "legacy_target"),
            ],
            body,
        )
        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40002,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 32)],
            on_invite=lambda _: None,  # type: ignore[arg-type]
        )
        invite = endpoint._parse_invite(sip.parse_message(raw), ("192.168.1.47", 5060))
        self.assertIsNotNone(invite)
        assert invite is not None
        self.assertEqual(invite.caller, "Waveshare S3 Audio")
        self.assertEqual(invite.target, "Spotpear Ball v2")
        self.assertEqual(invite.routing_caller, "waveshare_s3_audio")
        self.assertEqual(invite.routing_target, "spotpear_ball_v2")

    async def test_listener_replies_405_and_501_for_unsupported_methods(self) -> None:
        sent: list[bytes] = []
        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40002,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 32)],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            send_override=lambda data, _addr: not sent.append(data),
        )

        register = (
            b"REGISTER sip:Casa@192.168.1.10 SIP/2.0\r\n"
            b"Via: SIP/2.0/UDP 192.168.1.20:5060;branch=z9hG4bKreg;rport\r\n"
            b"From: <sip:ESP@192.168.1.20>;tag=src\r\n"
            b"To: <sip:Casa@192.168.1.10>\r\n"
            b"Call-ID: reg-1\r\n"
            b"CSeq: 1 REGISTER\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        await endpoint._handle_datagram(register, ("192.168.1.20", 5060))
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 405)
        self.assertIn("INVITE", sip.parse_message(sent[-1]).header("Allow"))

        custom = register.replace(b"REGISTER", b"BREW")
        await endpoint._handle_datagram(custom, ("192.168.1.20", 5060))
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 501)

    async def test_listener_200_ok_invite_includes_contact(self) -> None:
        sent: list[bytes] = []
        fmt = audio_format.AudioFormat(48000, "s16le", 1, 10)
        rtp_fmt = sdp.audio_format_to_rtp(fmt, 96)
        offer = sdp.build_offer("192.168.1.48", "192.168.1.48", 40900, [fmt]).encode()
        answer = sdp.build_answer_directional("192.168.1.10", "192.168.1.10", 40000, rtp_fmt, rtp_fmt)

        async def on_invite(_invite):
            nonlocal answer
            answer = _chosen_answer(_invite, endpoint.local_ip, endpoint.local_rtp_port)
            return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer, media_contract=_invite)

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=on_invite,
            send_override=lambda data, _addr: not sent.append(data),
            signaling_transport="TCP",
        )
        invite = sip.build_request(
            "INVITE",
            "sip:Casa@192.168.1.10;transport=tcp",
            [
                ("Via", "SIP/2.0/TCP 192.168.1.48:38946;branch=z9hG4bKcontact;rport"),
                ("From", '"Test Baresip" <sip:test@192.168.1.48>;tag=src'),
                ("To", "<sip:Casa@192.168.1.10;transport=tcp>"),
                ("Call-ID", "contact-200-ok"),
                ("CSeq", "1 INVITE"),
                ("Contact", "<sip:test@192.168.1.48:38946;transport=tcp>"),
                ("Content-Type", "application/sdp"),
            ],
            offer,
        )

        await endpoint._handle_datagram(invite, ("192.168.1.48", 38946))

        response = sip.parse_message(sent[-1])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.header("Contact"), "<sip:Casa@192.168.1.10:5060;transport=tcp>")
        self.assertIn("L16/48000/1", response.body.decode())

    async def test_listener_retransmits_udp_invite_2xx_until_matching_ack(self) -> None:
        sent: list[bytes] = []
        second_2xx = asyncio.Event()
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        rtp_fmt = sdp.audio_format_to_rtp(fmt, 96)
        offer = sdp.build_offer("192.168.1.48", "192.168.1.48", 40900, [fmt]).encode()
        answer = sdp.build_answer_directional(
            "192.168.1.10",
            "192.168.1.10",
            40000,
            rtp_fmt,
            rtp_fmt,
        )

        def capture(data: bytes, _addr: tuple[str, int]) -> bool:
            sent.append(data)
            message = sip.parse_message(data)
            if message.status_code == 200 and sum(
                sip.parse_message(raw).status_code == 200 for raw in sent
            ) >= 2:
                second_2xx.set()
            return True

        async def on_invite(_invite):
            nonlocal answer
            answer = _chosen_answer(_invite, endpoint.local_ip, endpoint.local_rtp_port)
            return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer, media_contract=_invite)

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=on_invite,
            send_override=capture,
        )
        invite = sip.build_request(
            "INVITE",
            "sip:Casa@192.168.1.10:5060",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bK2xx;rport"),
                ("From", "<sip:test@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>"),
                ("Call-ID", "udp-2xx-call"),
                ("CSeq", "7 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            offer,
        )
        addr = ("192.168.1.48", 5060)

        try:
            with (
                patch.object(sip_server_invite, "_SIP_T1", 0.005),
                patch.object(sip_server_invite, "_SIP_T2", 0.01),
                patch.object(sip_server_invite, "_INVITE_2XX_TIMEOUT", 0.1),
            ):
                await endpoint._handle_datagram(invite, addr)
                await asyncio.wait_for(second_2xx.wait(), timeout=0.2)
                dialog = endpoint.active_dialogs["udp-2xx-call"]
                self.assertEqual(dialog.invite_2xx.cseq, 7)
                self.assertGreaterEqual(dialog.invite_2xx.retransmissions, 1)
                self.assertEqual(endpoint.snapshot()["pending_invite_acks"], 1)

                ack = sip.build_request(
                    "ACK",
                    "sip:Casa@192.168.1.10:5060",
                    [
                        ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKack"),
                        ("From", "<sip:test@192.168.1.48>;tag=remote"),
                        ("To", f"<sip:Casa@192.168.1.10>;tag={dialog.to_tag}"),
                        ("Call-ID", "udp-2xx-call"),
                        ("CSeq", "7 ACK"),
                    ],
                )
                await endpoint._handle_datagram(ack, (addr[0], 5090))
                count_after_ack = len(sent)
                await asyncio.sleep(0.025)

                self.assertEqual(len(sent), count_after_ack)
                self.assertEqual(dialog.invite_2xx.cseq, 0)
                self.assertIsNone(dialog.invite_2xx.task)
                self.assertEqual(endpoint.snapshot()["pending_invite_acks"], 0)
        finally:
            endpoint.cancel_request_tasks()

    async def test_listener_retransmits_tcp_invite_2xx_and_accepts_proxy_ack(self) -> None:
        sent: list[bytes] = []
        retransmitted = asyncio.Event()
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)

        def capture(data: bytes, _addr: tuple[str, int]) -> bool:
            sent.append(data)
            if sip.parse_message(data).status_code == 200:
                retransmitted.set()
            return True

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.20",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            send_override=capture,
            signaling_transport="TCP",
        )
        request = sip.parse_message(
            sip.build_request(
                "INVITE",
                "sip:Casa@192.0.2.20",
                [
                    ("Via", "SIP/2.0/TCP 192.0.2.10;branch=z9hG4bKtcp-2xx"),
                    ("From", "<sip:test@192.0.2.10>;tag=remote"),
                    ("To", "<sip:Casa@192.0.2.20>"),
                    ("Contact", "<sip:test@192.0.2.10:5060;transport=tcp>"),
                    ("Call-ID", "tcp-2xx-call"),
                    ("CSeq", "7 INVITE"),
                ],
            )
        )
        dialog = sip_listener._ActiveDialog(
            request,
            ("192.0.2.10", 5060),
            "local",
            8,
            "TCP",
            answer_sdp="v=0\r\n",
        )
        endpoint.active_dialogs["tcp-2xx-call"] = dialog

        try:
            with (
                patch.object(sip_server_invite, "_SIP_T1", 0.005),
                patch.object(sip_server_invite, "_SIP_T2", 0.01),
                patch.object(sip_server_invite, "_INVITE_2XX_TIMEOUT", 0.1),
            ):
                endpoint._arm_invite_2xx(
                    dialog,
                    request,
                    dialog.addr,
                    200,
                    "OK",
                    "v=0\r\n",
                )
                await asyncio.wait_for(retransmitted.wait(), timeout=0.2)
                ack = sip.build_request(
                    "ACK",
                    "sip:Casa@192.0.2.20",
                    [
                        ("Via", "SIP/2.0/TCP 192.0.2.99;branch=z9hG4bKproxy-ack"),
                        ("From", "<sip:test@192.0.2.10>;tag=remote"),
                        ("To", "<sip:Casa@192.0.2.20>;tag=local"),
                        ("Call-ID", "tcp-2xx-call"),
                        ("CSeq", "7 ACK"),
                    ],
                )
                await endpoint._handle_datagram(ack, ("192.0.2.99", 5060))
                count_after_ack = len(sent)
                await asyncio.sleep(0.025)

                self.assertEqual(len(sent), count_after_ack)
                self.assertEqual(dialog.invite_2xx.cseq, 0)
                self.assertIsNone(dialog.invite_2xx.task)
        finally:
            endpoint.cancel_request_tasks()

    async def test_listener_invite_2xx_ack_timeout_sends_bye_and_terminates(self) -> None:
        sent: list[bytes] = []
        terminated = asyncio.Event()
        reasons: list[tuple[str, str]] = []
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)

        async def on_terminated(call_id: str, reason: str) -> None:
            reasons.append((call_id, reason))
            terminated.set()

        def send_response(data: bytes, _addr) -> bool:
            sent.append(data)
            message = sip.parse_message(data)
            if message.method == "BYE":
                response = sip.build_response(200, "OK", [
                    (key, message.header(key))
                    for key in ("Via", "From", "To", "Call-ID", "CSeq")
                ])
                asyncio.get_running_loop().call_soon(
                    endpoint.datagram_received, response, ("192.0.2.10", 5060),
                )
            return True

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.20",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            on_terminated=on_terminated,
            send_override=send_response,
        )
        request = sip.parse_message(
            sip.build_request(
                "INVITE",
                "sip:Casa@192.0.2.20",
                [
                    ("Via", "SIP/2.0/UDP 192.0.2.10;branch=z9hG4bKtimeout"),
                    ("From", "<sip:test@192.0.2.10>;tag=remote"),
                    ("To", "<sip:Casa@192.0.2.20>"),
                    ("Contact", "<sip:test@192.0.2.10:5060>"),
                    ("Call-ID", "ack-timeout-call"),
                    ("CSeq", "1 INVITE"),
                ],
            )
        )
        dialog = sip_listener._ActiveDialog(
            request,
            ("192.0.2.10", 5060),
            "local",
            2,
            "UDP",
            answer_sdp="v=0\r\n",
        )
        endpoint.active_dialogs["ack-timeout-call"] = dialog

        with (
            patch.object(sip_server_invite, "_SIP_T1", 0.001),
            patch.object(sip_server_invite, "_SIP_T2", 0.002),
            patch.object(sip_server_invite, "_INVITE_2XX_TIMEOUT", 0.006),
        ):
            endpoint._arm_invite_2xx(
                dialog,
                request,
                dialog.addr,
                200,
                "OK",
                "v=0\r\n",
            )
            await asyncio.wait_for(terminated.wait(), timeout=0.2)

        self.assertEqual(reasons, [("ack-timeout-call", "ack_timeout")])
        self.assertEqual(dialog.invite_2xx.cseq, 0)
        self.assertNotIn("ack-timeout-call", endpoint.active_dialogs)
        self.assertIn("BYE", [sip.parse_message(raw).method for raw in sent])

    async def test_listener_coalesces_invite_retransmits_and_replays_final_response(self) -> None:
        sent: list[bytes] = []
        calls = 0
        started = asyncio.Event()
        release = asyncio.Event()
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        rtp_fmt = sdp.audio_format_to_rtp(fmt, 96)
        offer = sdp.build_offer("192.168.1.48", "192.168.1.48", 40900, [fmt]).encode()
        answer = sdp.build_answer_directional("192.168.1.10", "192.168.1.10", 40000, rtp_fmt, rtp_fmt)

        async def on_invite(_invite):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return sip_listener.SipInviteResult(180, "Ringing", defer_final=True)

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=on_invite,
            send_override=lambda data, _addr: not sent.append(data),
        )
        invite = sip.build_request(
            "INVITE",
            "sip:Casa@192.168.1.10:5060",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKdedupe"),
                ("From", "<sip:test@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>"),
                ("Call-ID", "dedupe-call"),
                ("CSeq", "7 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            offer,
        )
        addr = ("192.168.1.48", 5060)

        first = asyncio.create_task(endpoint._handle_datagram(invite, addr))
        await started.wait()
        await endpoint._handle_datagram(invite, (addr[0], 5090))
        self.assertEqual(calls, 1)
        self.assertEqual([sip.parse_message(raw).status_code for raw in sent[-2:]], [100, 100])

        release.set()
        await first
        await endpoint._handle_datagram(invite, addr)
        self.assertEqual(calls, 1)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 180)

        chosen = endpoint.pending_invites["dedupe-call"].identity
        answer = _chosen_answer(chosen, endpoint.local_ip, endpoint.local_rtp_port)
        self.assertTrue(endpoint.send_final_response("dedupe-call", 200, "OK", answer_sdp=answer, media_contract=chosen))
        await endpoint._handle_datagram(invite, addr)
        replay = sip.parse_message(sent[-1])
        self.assertEqual(replay.status_code, 200)
        rendered_answer = endpoint.active_dialogs["dedupe-call"].answer_sdp
        self.assertEqual(replay.body.decode(), rendered_answer)
        origin = next(
            line for line in rendered_answer.splitlines() if line.startswith("o=")
        ).split()
        self.assertNotEqual(origin[1], "0")
        self.assertEqual(origin[2], "0")
        self.assertEqual(calls, 1)

    async def test_listener_sends_sdp_in_deferred_183_early_media_response(self) -> None:
        sent: list[bytes] = []
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        rtp_fmt = sdp.audio_format_to_rtp(fmt, 96)
        offer = sdp.build_offer(
            "192.168.1.48", "192.168.1.48", 40900, [fmt]
        ).encode()
        answer = sdp.build_answer_directional(
            "192.168.1.10", "192.168.1.10", 40000, rtp_fmt, rtp_fmt
        )

        async def on_invite(_invite):
            nonlocal answer
            answer = _chosen_answer(_invite, endpoint.local_ip, endpoint.local_rtp_port)
            return sip_listener.SipInviteResult(
                183,
                "Session Progress",
                answer_sdp=answer,
                media_contract=_invite,
                defer_final=True,
            )

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=on_invite,
            send_override=lambda data, _addr: not sent.append(data),
        )
        invite = sip.build_request(
            "INVITE",
            "sip:Casa@192.168.1.10:5060",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKearly"),
                ("From", "<sip:test@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>"),
                ("Call-ID", "early-media-call"),
                ("CSeq", "1 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            offer,
        )

        await endpoint._handle_datagram(invite, ("192.168.1.48", 5060))

        progress = sip.parse_message(sent[-1])
        self.assertEqual(progress.status_code, 183)
        self.assertEqual(progress.header("Content-Type"), "application/sdp")
        self.assertIn(b"m=audio 40000", progress.body)
        self.assertIn("early-media-call", endpoint.pending_invites)
        self.assertNotIn("early-media-call", endpoint.active_dialogs)

    async def test_listener_response_preserves_complete_via_chain(self) -> None:
        sent: list[bytes] = []
        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 20)],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            send_override=lambda data, _addr: not sent.append(data),
        )
        options = sip.build_request(
            "OPTIONS",
            "sip:Casa@192.168.1.10:5060",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.1:5060;branch=z9hG4bKproxy;rport"),
                ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKclient"),
                ("From", "<sip:test@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>"),
                ("Call-ID", "via-chain-call"),
                ("CSeq", "7 OPTIONS"),
            ],
        )

        await endpoint._handle_datagram(options, ("192.168.1.1", 5090))

        response = sip.parse_message(sent[-1])
        vias = response.header_values("Via")
        self.assertEqual(len(vias), 2)
        self.assertIn("branch=z9hG4bKproxy", vias[0])
        self.assertIn(";rport=5090", vias[0])
        self.assertNotIn(";received=", vias[0])
        self.assertEqual(vias[1], "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKclient")

    async def test_listener_response_adds_received_without_rport(self) -> None:
        sent: list[bytes] = []
        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 20)],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            send_override=lambda data, _addr: not sent.append(data),
        )
        options = sip.build_request(
            "OPTIONS",
            "sip:Casa@192.168.1.10:5060",
            [
                ("Via", "SIP/2.0/UDP 10.0.0.50:5060;branch=z9hG4bKnat"),
                ("From", "<sip:test@10.0.0.50>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>"),
                ("Call-ID", "via-received-call"),
                ("CSeq", "7 OPTIONS"),
            ],
        )

        await endpoint._handle_datagram(options, ("198.51.100.50", 5090))

        via = sip.parse_message(sent[-1]).header("Via")
        self.assertIn("received=198.51.100.50", via)
        self.assertNotIn(";rport=", via)

    async def test_listener_replays_negative_invite_final_without_rerouting(self) -> None:
        sent: list[bytes] = []
        calls = 0
        terminated: list[tuple[str, str]] = []
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        offer = sdp.build_offer("192.168.1.48", "192.168.1.48", 40900, [fmt]).encode()

        async def on_invite(_invite):
            nonlocal calls
            calls += 1
            return sip_listener.SipInviteResult(486, "Busy Here", decline_reason="busy")

        async def on_terminated(call_id: str, reason: str) -> None:
            terminated.append((call_id, reason))

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=on_invite,
            on_terminated=on_terminated,
            send_override=lambda data, _addr: not sent.append(data),
        )
        invite = sip.build_request(
            "INVITE",
            "sip:Casa@192.168.1.10:5060",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKbusy"),
                ("From", "<sip:test@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>"),
                ("Call-ID", "busy-replay-call"),
                ("CSeq", "7 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            offer,
        )

        await endpoint._handle_datagram(invite, ("192.168.1.48", 5060))
        await endpoint._handle_datagram(invite, ("192.168.1.48", 5090))

        self.assertEqual(calls, 1)
        self.assertEqual(terminated, [("busy-replay-call", "busy")])
        self.assertEqual([sip.parse_message(raw).status_code for raw in sent[-2:]], [486, 486])
        self.assertIn("busy-replay-call", endpoint.completed_invites)
        self.assertNotIn("busy-replay-call", endpoint.pending_invites)
        endpoint.cancel_request_tasks()

    async def test_listener_retransmits_negative_invite_final_until_transaction_ack(self) -> None:
        sent: list[bytes] = []
        retransmitted = asyncio.Event()
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        offer = sdp.build_offer("192.0.2.10", "192.0.2.10", 40900, [fmt]).encode()

        def capture(data: bytes, _addr: tuple[str, int]) -> bool:
            sent.append(data)
            finals = [
                message
                for raw in sent
                if (message := sip.parse_message(raw)).status_code == 486
            ]
            if len(finals) >= 2:
                retransmitted.set()
            return True

        async def on_invite(_invite):
            return sip_listener.SipInviteResult(486, "Busy Here", decline_reason="busy")

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.20",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=on_invite,
            send_override=capture,
        )
        invite = sip.build_request(
            "INVITE",
            "sip:Casa@192.0.2.20:5060",
            [
                ("Via", "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bKbusy-final"),
                ("From", "<sip:test@192.0.2.10>;tag=remote"),
                ("To", "<sip:Casa@192.0.2.20>"),
                ("Call-ID", "busy-timer-call"),
                ("CSeq", "7 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            offer,
        )
        try:
            with (
                patch.object(sip_server_invite, "_SIP_T1", 0.002),
                patch.object(sip_server_invite, "_SIP_T2", 0.004),
                patch.object(sip_server_invite, "_INVITE_NON2XX_TIMEOUT", 0.1),
            ):
                await endpoint._handle_datagram(invite, ("192.0.2.10", 5060))
                await asyncio.wait_for(retransmitted.wait(), timeout=0.2)
                completed = endpoint.completed_invites["busy-timer-call"]
                self.assertGreaterEqual(completed.final_retransmissions, 1)
                self.assertEqual(endpoint.snapshot()["pending_invite_error_acks"], 1)

                ack = sip.build_request(
                    "ACK",
                    "sip:Casa@192.0.2.20:5060",
                    [
                        (
                            "Via",
                            "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bKbusy-final",
                        ),
                        ("From", "<sip:test@192.0.2.10>;tag=remote"),
                        ("To", f"<sip:Casa@192.0.2.20>;tag={completed.to_tag}"),
                        ("Call-ID", "busy-timer-call"),
                        ("CSeq", "7 ACK"),
                    ],
                )
                # Packet source may move between SBC nodes; transaction
                # identity is the top Via branch/sent-by plus CSeq.
                await endpoint._handle_datagram(ack, ("192.0.2.99", 5060))
                count_after_ack = len(sent)
                await asyncio.sleep(0.012)

                self.assertEqual(len(sent), count_after_ack)
                self.assertNotIn("busy-timer-call", endpoint.completed_invites)
                self.assertEqual(endpoint.snapshot()["pending_invite_error_acks"], 0)
        finally:
            endpoint.cancel_request_tasks()

    async def test_listener_final_answer_wins_while_invite_policy_is_awaiting(self) -> None:
        sent: list[bytes] = []
        terminated: list[tuple[str, str]] = []
        started = asyncio.Event()
        release = asyncio.Event()
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        rtp_fmt = sdp.audio_format_to_rtp(fmt, 96)
        offer = sdp.build_offer("192.168.1.48", "192.168.1.48", 40900, [fmt]).encode()
        answer = sdp.build_answer_directional("192.168.1.10", "192.168.1.10", 40000, rtp_fmt, rtp_fmt)

        async def on_invite(_invite):
            started.set()
            await release.wait()
            return sip_listener.SipInviteResult(180, "Ringing", defer_final=True)

        async def on_terminated(call_id: str, reason: str) -> None:
            terminated.append((call_id, reason))

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=on_invite,
            on_terminated=on_terminated,
            send_override=lambda data, _addr: not sent.append(data),
        )
        invite = sip.build_request(
            "INVITE",
            "sip:Casa@192.168.1.10:5060",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKfastanswer"),
                ("From", "<sip:test@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>"),
                ("Call-ID", "fast-answer-call"),
                ("CSeq", "7 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            offer,
        )
        task = asyncio.create_task(endpoint._handle_datagram(invite, ("192.168.1.48", 5060)))
        await started.wait()
        chosen = endpoint.pending_invites["fast-answer-call"].identity
        answer = _chosen_answer(chosen, endpoint.local_ip, endpoint.local_rtp_port)
        self.assertTrue(endpoint.send_final_response("fast-answer-call", 200, "OK", answer_sdp=answer, media_contract=chosen))
        release.set()
        await task

        self.assertFalse(terminated)
        self.assertIn("fast-answer-call", endpoint.active_dialogs)

    async def test_listener_cancel_wins_while_invite_policy_is_awaiting(self) -> None:
        sent: list[bytes] = []
        terminated: list[tuple[str, str]] = []
        started = asyncio.Event()
        release = asyncio.Event()
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        offer = sdp.build_offer("192.168.1.48", "192.168.1.48", 40900, [fmt]).encode()

        async def on_invite(_invite):
            started.set()
            await release.wait()
            return sip_listener.SipInviteResult(180, "Ringing", defer_final=True)

        async def on_terminated(call_id: str, reason: str) -> None:
            terminated.append((call_id, reason))

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=on_invite,
            on_terminated=on_terminated,
            send_override=lambda data, _addr: not sent.append(data),
        )
        headers = [
            ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKcancelwait"),
            ("From", "<sip:test@192.168.1.48>;tag=remote"),
            ("To", "<sip:Casa@192.168.1.10>"),
            ("Call-ID", "cancel-wait-call"),
            ("CSeq", "9 INVITE"),
            ("Content-Type", "application/sdp"),
        ]
        invite = sip.build_request("INVITE", "sip:Casa@192.168.1.10:5060", headers, offer)
        addr = ("192.168.1.48", 5060)
        task = asyncio.create_task(endpoint._handle_datagram(invite, addr))
        await started.wait()
        cancel_headers = [(key, "9 CANCEL" if key == "CSeq" else value) for key, value in headers if key != "Content-Type"]
        cancel = sip.build_request("CANCEL", "sip:Casa@192.168.1.10:5060", cancel_headers, b"")
        await endpoint._handle_datagram(cancel, (addr[0], 5090))
        self.assertEqual([sip.parse_message(raw).status_code for raw in sent[-2:]], [200, 487])
        self.assertNotIn("cancel-wait-call", endpoint.pending_invites)

        release.set()
        await task
        self.assertGreaterEqual(terminated.count(("cancel-wait-call", "cancelled")), 1)
        self.assertNotIn("cancel-wait-call", endpoint.active_dialogs)

    async def test_listener_keeps_cancel_and_bye_transaction_scopes_separate(self) -> None:
        sent: list[bytes] = []
        terminated: list[tuple[str, str]] = []

        async def on_terminated(call_id: str, reason: str) -> None:
            terminated.append((call_id, reason))

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 20)],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            on_terminated=on_terminated,
            send_override=lambda data, _addr: not sent.append(data),
        )
        addr = ("192.168.1.48", 5060)

        def request(method: str, call_id: str, *, cseq: int = 2, branch: str = "z9hG4bKscope") -> bytes:
            return sip.build_request(
                method,
                "sip:Casa@192.168.1.10:5060",
                [
                    ("Via", f"SIP/2.0/UDP 192.168.1.48:5060;branch={branch}"),
                    ("From", "<sip:test@192.168.1.48>;tag=remote"),
                    ("To", "<sip:Casa@192.168.1.10>;tag=local"),
                    ("Call-ID", call_id),
                    ("CSeq", f"{cseq} {method}"),
                ],
                b"",
            )

        invite = sip.parse_message(request("INVITE", "pending-call"))
        active_invite = sip.parse_message(request("INVITE", "active-call"))
        endpoint.pending_invites["pending-call"] = sip_listener._PendingInvite(invite, addr, "local", "UDP")
        endpoint.active_dialogs["active-call"] = sip_listener._ActiveDialog(active_invite, addr, "local", 3, "UDP")

        await endpoint._handle_datagram(request("CANCEL", "active-call"), addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 481)
        self.assertIn("active-call", endpoint.active_dialogs)

        await endpoint._handle_datagram(request("BYE", "pending-call"), addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 481)
        self.assertIn("pending-call", endpoint.pending_invites)

        await endpoint._handle_datagram(request("CANCEL", "pending-call"), ("192.168.1.99", 5060))
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 481)
        self.assertIn("pending-call", endpoint.pending_invites)

        await endpoint._handle_datagram(request("CANCEL", "pending-call", cseq=3), addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 481)
        self.assertIn("pending-call", endpoint.pending_invites)

        await endpoint._handle_datagram(request("CANCEL", "pending-call", branch="z9hG4bKother"), addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 481)
        self.assertIn("pending-call", endpoint.pending_invites)

        translated_addr = (addr[0], 5090)
        await endpoint._handle_datagram(request("CANCEL", "pending-call"), translated_addr)
        self.assertEqual([sip.parse_message(raw).status_code for raw in sent[-2:]], [200, 487])
        self.assertNotIn("pending-call", endpoint.pending_invites)
        await endpoint._handle_datagram(request("CANCEL", "pending-call"), translated_addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 200)

        await endpoint._handle_datagram(request("BYE", "active-call", cseq=3), translated_addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 200)
        self.assertNotIn("active-call", endpoint.active_dialogs)
        await endpoint._handle_datagram(request("BYE", "active-call", cseq=3), translated_addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 200)
        self.assertEqual(terminated, [("pending-call", "cancelled"), ("active-call", "remote_hangup")])

    async def test_listener_accepts_in_dialog_reinvite_without_restarting_route(self) -> None:
        sent: list[bytes] = []
        applied_ports: list[int] = []
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        original_offer = sdp.build_offer(
            "192.168.1.48", "192.168.1.48", 40000, [fmt]
        ).encode()
        negotiated = sdp.negotiate_directional(original_offer, [fmt], [fmt],
            local_capabilities=sip_listener.HA_AUDIO_CAPABILITIES)
        self.assertIsNotNone(negotiated)
        initial_answer = sdp.rewrite_sdp_origin(
            sdp.build_answer_directional(
                "192.168.1.10",
                "192.168.1.10",
                42000,
                negotiated.send,
                negotiated.recv,
                recv_formats=negotiated.recv_formats,
                dtmf_direction=negotiated.dtmf_direction,
                remote_sdp=original_offer,
            ),
            5151,
            0,
        )
        async def on_media_update(_previous, updated, _method):
            answer = sdp.build_answer_directional(
                "192.168.1.10",
                "192.168.1.10",
                42000,
                updated.send_format,
                updated.recv_format,
                recv_formats=updated.recv_formats,
                dtmf_direction=updated.dtmf_direction,
                remote_sdp=updated.remote_sdp,
            )

            async def commit() -> None:
                applied_ports.append(updated.remote_rtp_port)

            return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer, media_contract=updated, commit=commit)

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            on_media_update=on_media_update,
            send_override=lambda data, _addr: not sent.append(data),
        )
        addr = ("192.168.1.48", 5060)
        original = sip.parse_message(
            sip.build_request(
                "INVITE",
                "sip:Casa@192.168.1.10",
                [
                    ("Via", "SIP/2.0/UDP 192.168.1.48;branch=z9hG4bKinitial"),
                    ("From", "<sip:test@192.168.1.48>;tag=remote"),
                    ("To", "<sip:Casa@192.168.1.10>"),
                    ("Call-ID", "reinvite-call"),
                    ("CSeq", "1 INVITE"),
                    ("Content-Type", "application/sdp"),
                ],
                original_offer,
            )
        )
        endpoint.active_dialogs["reinvite-call"] = sip_listener._ActiveDialog(
            original,
            addr,
            "local",
            2,
            "UDP",
            answer_sdp=initial_answer,
            local_sdp_session_id=5151,
        )
        reinvite = sip.build_request(
            "INVITE",
            "sip:Casa@192.168.1.10",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48;branch=z9hG4bKrefresh"),
                ("From", "<sip:test@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>;tag=local"),
                ("Call-ID", "reinvite-call"),
                ("CSeq", "2 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            original_offer,
        )
        await endpoint._handle_datagram(reinvite, addr)
        response = sip.parse_message(sent[-1])
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"m=audio 42000", response.body)
        self.assertIn(b"o=- 5151 0 IN IP4 192.168.1.10", response.body)
        self.assertIn("reinvite-call", endpoint.active_dialogs)
        self.assertEqual(applied_ports, [40000])

        compatible_media_change = sip.build_request(
            "INVITE",
            "sip:Casa@192.168.1.10",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48;branch=z9hG4bKhold"),
                ("From", "<sip:test@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>;tag=local"),
                ("Call-ID", "reinvite-call"),
                ("CSeq", "3 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            sdp.build_offer_directional(
                "192.168.1.48",
                "192.168.1.48",
                45000,
                [fmt],
                [fmt],
                audio_direction="sendonly",
            ).encode(),
        )
        await endpoint._handle_datagram(compatible_media_change, addr)
        hold_response = sip.parse_message(sent[-1])
        self.assertEqual(hold_response.status_code, 200)
        self.assertIn(b"a=recvonly", hold_response.body)
        self.assertIn(b"o=- 5151 1 IN IP4 192.168.1.10", hold_response.body)
        self.assertEqual(
            endpoint.active_dialogs["reinvite-call"].request.body,
            original_offer,
        )
        self.assertEqual(endpoint.active_dialogs["reinvite-call"].invite.remote_rtp_port, 45000)
        self.assertEqual(applied_ports, [40000, 45000])

        incompatible_media_change = sip.build_request(
            "INVITE",
            "sip:Casa@192.168.1.10",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48;branch=z9hG4bKincompatible"),
                ("From", "<sip:test@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>;tag=local"),
                ("Call-ID", "reinvite-call"),
                ("CSeq", "4 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            sdp.build_offer(
                "192.168.1.48",
                "192.168.1.48",
                45002,
                [audio_format.AudioFormat(8000, "s16le", 1, 20)],
            ).replace("L16/8000/1", "SPEEX/8000/1").encode(),
        )
        await endpoint._handle_datagram(incompatible_media_change, addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 488)
        self.assertIn("reinvite-call", endpoint.active_dialogs)
        self.assertEqual(applied_ports, [40000, 45000])

    async def test_listener_bye_invalidates_pending_reinvite_before_media_commit(self) -> None:
        sent: list[bytes] = []
        commits: list[int] = []
        rollbacks: list[int] = []
        started = asyncio.Event()
        release = asyncio.Event()
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        negotiated = sdp.audio_format_to_rtp(fmt, 96)
        original_offer = sdp.build_offer("192.0.2.10", "192.0.2.10", 40000, [fmt]).encode()
        updated_offer = sdp.build_offer("192.0.2.10", "192.0.2.10", 41000, [fmt]).encode()
        answer = sdp.build_answer_directional(
            "192.0.2.20",
            "192.0.2.20",
            42000,
            negotiated,
            negotiated,
        )

        async def on_media_update(_previous, updated, _method):
            started.set()
            await release.wait()

            async def commit() -> None:
                commits.append(updated.remote_rtp_port)

            async def rollback() -> None:
                rollbacks.append(updated.remote_rtp_port)

            return sip_listener.SipInviteResult(
                200,
                "OK",
                answer_sdp=answer,
                commit=commit,
                rollback=rollback,
            )

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.20",
            local_rtp_port=42000,
            supported_formats=[fmt],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            on_media_update=on_media_update,
            send_override=lambda data, _addr: not sent.append(data),
        )
        addr = ("192.0.2.10", 5060)
        initial = sip.parse_message(
            sip.build_request(
                "INVITE",
                "sip:b@192.0.2.20",
                [
                    ("Via", "SIP/2.0/UDP 192.0.2.10;branch=z9hG4bKinitial"),
                    ("From", "<sip:a@192.0.2.10>;tag=remote"),
                    ("To", "<sip:b@192.0.2.20>"),
                    ("Contact", "<sip:a@192.0.2.10>"),
                    ("Call-ID", "bye-during-reinvite"),
                    ("CSeq", "1 INVITE"),
                    ("Content-Type", "application/sdp"),
                ],
                original_offer,
            )
        )
        endpoint.active_dialogs["bye-during-reinvite"] = sip_listener._ActiveDialog(
            initial,
            addr,
            "local",
            2,
            "UDP",
            answer_sdp=answer,
            invite=endpoint._parse_invite(initial, addr),
        )
        reinvite = sip.build_request(
            "INVITE",
            "sip:b@192.0.2.20",
            [
                ("Via", "SIP/2.0/UDP 192.0.2.10;branch=z9hG4bKreinvite"),
                ("From", "<sip:a@192.0.2.10>;tag=remote"),
                ("To", "<sip:b@192.0.2.20>;tag=local"),
                ("Call-ID", "bye-during-reinvite"),
                ("CSeq", "2 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            updated_offer,
        )
        bye = sip.build_request(
            "BYE",
            "sip:b@192.0.2.20",
            [
                ("Via", "SIP/2.0/UDP 192.0.2.10;branch=z9hG4bKbye"),
                ("From", "<sip:a@192.0.2.10>;tag=remote"),
                ("To", "<sip:b@192.0.2.20>;tag=local"),
                ("Call-ID", "bye-during-reinvite"),
                ("CSeq", "3 BYE"),
            ],
        )

        reinvite_task = asyncio.create_task(endpoint._handle_datagram(reinvite, addr))
        await started.wait()
        await endpoint._handle_datagram(bye, addr)
        release.set()
        await reinvite_task

        responses = [sip.parse_message(raw) for raw in sent]
        self.assertEqual(
            [(item.status_code, item.header("CSeq")) for item in responses[-2:]],
            [(200, "3 BYE"), (487, "2 INVITE")],
        )
        self.assertEqual(commits, [])
        self.assertEqual(rollbacks, [41000])
        self.assertNotIn("bye-during-reinvite", endpoint.active_dialogs)

        await endpoint._handle_datagram(reinvite, addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 487)
        self.assertEqual(commits, [])
        self.assertEqual(rollbacks, [41000])

    async def test_listener_update_requires_dialog_and_commits_once(self) -> None:
        sent: list[bytes] = []
        routed: list[str] = []
        commits: list[int] = []
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        offer = sdp.build_offer("192.0.2.10", "192.0.2.10", 40000, [fmt]).encode()

        async def on_invite(invite):
            routed.append(invite.call_id)
            return sip_listener.SipInviteResult(488, "Not Acceptable Here")

        async def on_media_update(_previous, updated, method):
            self.assertEqual(method, "UPDATE")
            answer = sdp.build_answer_directional(
                "192.0.2.20",
                "192.0.2.20",
                42000,
                updated.send_format,
                updated.recv_format,
                recv_formats=updated.recv_formats,
                dtmf_direction=updated.dtmf_direction,
                remote_sdp=updated.remote_sdp,
            )

            async def commit() -> None:
                commits.append(updated.remote_rtp_port)

            return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer, media_contract=updated, commit=commit)

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.20",
            local_rtp_port=42000,
            supported_formats=[fmt],
            on_invite=on_invite,
            on_media_update=on_media_update,
            send_override=lambda data, _addr: not sent.append(data),
        )
        addr = ("192.0.2.10", 5060)

        def update(call_id: str, *, cseq: int, branch: str, body: bytes = offer) -> bytes:
            headers = [
                ("Via", f"SIP/2.0/UDP 192.0.2.10;branch={branch}"),
                ("From", "<sip:a@192.0.2.10>;tag=remote"),
                ("To", "<sip:b@192.0.2.20>;tag=local"),
                ("Call-ID", call_id),
                ("CSeq", f"{cseq} UPDATE"),
            ]
            if body:
                headers.append(("Content-Type", "application/sdp"))
            return sip.build_request("UPDATE", "sip:b@192.0.2.20", headers, body)

        await endpoint._handle_datagram(update("unknown", cseq=2, branch="z9hG4bKunknown"), addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 481)
        self.assertEqual(routed, [])

        initial = sip.parse_message(
            sip.build_request(
                "INVITE",
                "sip:b@192.0.2.20",
                [
                    ("Via", "SIP/2.0/UDP 192.0.2.10;branch=z9hG4bKinitial"),
                    ("From", "<sip:a@192.0.2.10>;tag=remote"),
                    ("To", "<sip:b@192.0.2.20>"),
                    ("Call-ID", "active"),
                    ("CSeq", "1 INVITE"),
                    ("Content-Type", "application/sdp"),
                ],
                offer,
            )
        )
        endpoint.active_dialogs["active"] = sip_listener._ActiveDialog(
            initial,
            addr,
            "local",
            2,
            "UDP",
            answer_sdp="v=0\r\n",
        )
        request = update("active", cseq=2, branch="z9hG4bKupdate")
        await endpoint._handle_datagram(request, addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 200)
        self.assertEqual(commits, [40000])
        await endpoint._handle_datagram(request, addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 200)
        self.assertEqual(commits, [40000])

        stale_bye = sip.build_request(
            "BYE",
            "sip:b@192.0.2.20",
            [
                ("Via", "SIP/2.0/UDP 192.0.2.10;branch=z9hG4bKstale-bye"),
                ("From", "<sip:a@192.0.2.10>;tag=remote"),
                ("To", "<sip:b@192.0.2.20>;tag=local"),
                ("Call-ID", "active"),
                ("CSeq", "2 BYE"),
            ],
        )
        await endpoint._handle_datagram(stale_bye, addr)
        # RFC 3261 section 12.2.2 rejects a stale CSeq in this known dialog.
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 500)
        self.assertIn("active", endpoint.active_dialogs)

        refresh = update("active", cseq=3, branch="z9hG4bKrefresh", body=b"")
        await endpoint._handle_datagram(refresh, addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 200)
        self.assertEqual(commits, [40000])

        # A delayed UDP duplicate remains part of its original transaction
        # even after a newer in-dialog request has completed.
        await endpoint._handle_datagram(request, addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 200)
        self.assertEqual(commits, [40000])

    async def test_listener_rejects_in_dialog_video_transport_change(self) -> None:
        sent: list[bytes] = []
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)

        def offer(video_port: int) -> bytes:
            return sdp.build_offer_directional(
                "192.168.1.48",
                "192.168.1.48",
                40000,
                [fmt],
                [fmt],
                video_port=video_port,
                video_format=sdp.DEFAULT_H264_FORMAT,
            ).encode()

        def request(body: bytes, *, cseq: int, branch: str) -> bytes:
            return sip.build_request(
                "INVITE",
                "sip:Casa@192.168.1.10",
                [
                    ("Via", f"SIP/2.0/UDP 192.168.1.48;branch={branch}"),
                    ("From", "<sip:test@192.168.1.48>;tag=remote"),
                    ("To", "<sip:Casa@192.168.1.10>;tag=local"),
                    ("Call-ID", "video-reinvite-call"),
                    ("CSeq", f"{cseq} INVITE"),
                    ("Content-Type", "application/sdp"),
                ],
                body,
            )

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[fmt],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            send_override=lambda data, _addr: not sent.append(data),
            enable_video=True,
        )
        addr = ("192.168.1.48", 5060)
        original = sip.parse_message(
            request(offer(41002), cseq=1, branch="z9hG4bKvideo-initial")
        )
        endpoint.active_dialogs["video-reinvite-call"] = sip_listener._ActiveDialog(
            original,
            addr,
            "local",
            2,
            "UDP",
            answer_sdp="v=0\r\n",
        )

        changed = request(offer(41004), cseq=2, branch="z9hG4bKvideo-change")
        await endpoint._handle_datagram(changed, addr)

        self.assertEqual(sip.parse_message(sent[-1]).status_code, 488)
        self.assertEqual(
            endpoint.active_dialogs["video-reinvite-call"].request.body,
            original.body,
        )

    async def test_listener_delivers_in_dialog_sip_info_dtmf(self) -> None:
        sent: list[bytes] = []
        received: list[str] = []

        async def on_info(request, _addr, _transport) -> None:
            received.append(dtmf.parse_sip_info_digit(request.header("Content-Type"), request.body))

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 20)],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            on_info=on_info,
            send_override=lambda data, _addr: not sent.append(data),
        )
        addr = ("192.168.1.48", 5060)
        original = sip.parse_message(
            sip.build_request(
                "INVITE",
                "sip:Casa@192.168.1.10",
                [
                    ("Via", "SIP/2.0/UDP 192.168.1.48;branch=z9hG4bKinitial"),
                    ("From", "<sip:test@192.168.1.48>;tag=remote"),
                    ("To", "<sip:Casa@192.168.1.10>"),
                    ("Call-ID", "info-call"),
                    ("CSeq", "1 INVITE"),
                ],
            )
        )
        endpoint.active_dialogs["info-call"] = sip_listener._ActiveDialog(original, addr, "local", 2, "UDP")
        info = sip.build_request(
            "INFO",
            "sip:Casa@192.168.1.10",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48;branch=z9hG4bKinfo"),
                ("From", "<sip:test@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>;tag=local"),
                ("Call-ID", "info-call"),
                ("CSeq", "2 INFO"),
                ("Content-Type", "application/dtmf-relay"),
            ],
            b"Signal=6\r\nDuration=160\r\n",
        )
        await endpoint._handle_datagram(info, addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 200)
        self.assertEqual(received, ["6"])
        await endpoint._handle_datagram(info, addr)
        self.assertEqual(sip.parse_message(sent[-1]).status_code, 200)
        self.assertEqual(received, ["6"])

    def test_listener_bye_uses_contact_as_target_and_from_as_identity(self) -> None:
        sent: list[bytes] = []
        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 20)],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            send_override=lambda data, _addr: not sent.append(data),
        )
        request = sip.parse_message(
            sip.build_request(
                "INVITE",
                "sip:Casa@192.168.1.10:5060",
                [
                    ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKtarget"),
                    ("From", '"Desk" <sip:desk@192.168.1.48>;tag=remote'),
                    ("To", "<sip:Casa@192.168.1.10>"),
                    ("Contact", '"Desk phone" <sip:dialog@192.168.1.48:5090;transport=udp>'),
                    ("Call-ID", "remote-target-call"),
                    ("CSeq", "4 INVITE"),
                ],
                b"",
            )
        )
        endpoint.active_dialogs["remote-target-call"] = sip_listener._ActiveDialog(
            request,
            ("192.168.1.48", 5060),
            "local",
            5,
            "UDP",
        )

        self.assertTrue(
            asyncio.run(
                endpoint.async_send_bye("remote-target-call", timeout=0.001)
            )
        )
        bye = sip.parse_message(sent[0])
        self.assertEqual(bye.uri, "sip:dialog@192.168.1.48:5090;transport=udp")
        self.assertEqual(bye.header("To"), "<sip:desk@192.168.1.48>;tag=remote")

    async def test_listener_echoes_and_uses_incoming_record_route_set(self) -> None:
        sent: list[tuple[bytes, tuple[str, int]]] = []
        pcm = audio_format.AudioFormat(16000, "s16le", 1, 20)

        async def on_invite(invite) -> sip_listener.SipInviteResult:
            answer = sdp.build_answer_directional(
                "192.0.2.10",
                "192.0.2.10",
                41000,
                invite.send_format,
                invite.recv_format,
                recv_formats=invite.recv_formats,
                dtmf_direction=invite.dtmf_direction,
                remote_sdp=invite.remote_sdp,
            )
            return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer, media_contract=invite)

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.10",
            local_rtp_port=41000,
            supported_formats=[pcm],
            on_invite=on_invite,
            send_override=lambda data, addr: not sent.append((data, addr)),
        )
        route_field = (
            "<sip:edge@192.0.2.11:5080;lr>, "
            '"Core, proxy" <sip:core@192.0.2.12:5070;lr>'
        )
        offer = sdp.build_offer(
            "192.0.2.20",
            "192.0.2.20",
            42000,
            [pcm],
        ).encode()
        invite = sip.build_request(
            "INVITE",
            "sip:HA@192.0.2.10:5060",
            [
                ("Via", "SIP/2.0/UDP 192.0.2.20:5060;branch=z9hG4bKrouted;rport"),
                ("From", "<sip:desk@192.0.2.20>;tag=remote"),
                ("To", "<sip:HA@192.0.2.10>"),
                ("Contact", "<sip:dialog@192.0.2.20:5090>"),
                ("Record-Route", route_field),
                ("Call-ID", "routed-listener-call"),
                ("CSeq", "1 INVITE"),
                ("Content-Type", "application/sdp"),
            ],
            offer,
        )

        await endpoint._handle_datagram(invite, ("192.0.2.20", 5060))

        dialog = endpoint.active_dialogs["routed-listener-call"]
        self.assertEqual(
            dialog.route_set,
            (
                "<sip:edge@192.0.2.11:5080;lr>",
                '"Core, proxy" <sip:core@192.0.2.12:5070;lr>',
            ),
        )
        ok = next(
            sip.parse_message(raw)
            for raw, _addr in sent
            if sip.parse_message(raw).status_code == 200
        )
        self.assertEqual(ok.header_values("Record-Route"), [route_field])

        self.assertTrue(
            await endpoint.async_send_bye("routed-listener-call", timeout=0.001)
        )
        bye_raw, bye_addr = sent[-1]
        bye = sip.parse_message(bye_raw)
        self.assertEqual(bye.uri, "sip:dialog@192.0.2.20:5090")
        self.assertEqual(
            bye.header_values("Route"),
            [
                "<sip:edge@192.0.2.11:5080;lr>",
                '"Core, proxy" <sip:core@192.0.2.12:5070;lr>',
            ],
        )
        self.assertEqual(bye_addr, ("192.0.2.11", 5080))

    async def test_listener_offerless_update_refreshes_remote_target(self) -> None:
        sent: list[tuple[bytes, tuple[str, int]]] = []
        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 20)],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            send_override=lambda data, addr: not sent.append((data, addr)),
        )
        original = sip.parse_message(
            sip.build_request(
                "INVITE",
                "sip:Casa@192.168.1.10:5060",
                [
                    ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKtarget-old"),
                    ("From", "<sip:desk@192.168.1.48>;tag=remote"),
                    ("To", "<sip:Casa@192.168.1.10>"),
                    ("Contact", "<sip:desk@192.168.1.48:5060>"),
                    ("Call-ID", "target-refresh-listener"),
                    ("CSeq", "4 INVITE"),
                ],
            )
        )
        endpoint.active_dialogs["target-refresh-listener"] = sip_listener._ActiveDialog(
            original,
            ("192.168.1.48", 5060),
            "local",
            5,
            "UDP",
            remote_target_uri="sip:desk@192.168.1.48:5060",
        )
        update = sip.build_request(
            "UPDATE",
            "sip:Casa@192.168.1.10:5060",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKtarget-new"),
                ("From", "<sip:desk@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>;tag=local"),
                ("Contact", "<sip:desk@192.168.1.48:5090;transport=udp>"),
                ("Call-ID", "target-refresh-listener"),
                ("CSeq", "5 UPDATE"),
            ],
        )

        await endpoint._handle_datagram(update, ("192.168.1.48", 5060))
        self.assertEqual(sip.parse_message(sent[-1][0]).status_code, 200)
        self.assertTrue(
            await endpoint.async_send_bye(
                "target-refresh-listener", timeout=0.001
            )
        )
        bye, target = sent[-1]
        self.assertEqual(
            sip.parse_message(bye).uri,
            "sip:desk@192.168.1.48:5090;transport=udp",
        )
        self.assertEqual(target, ("192.168.1.48", 5090))

    async def test_listener_bounds_and_expires_deferred_invites(self) -> None:
        sent: list[sip.SipMessage] = []
        terminated: list[tuple[str, str]] = []
        pcm = audio_format.AudioFormat(16000, "s16le", 1, 20)

        async def on_invite(_invite) -> sip_listener.SipInviteResult:
            return sip_listener.SipInviteResult(
                180,
                "Ringing",
                defer_final=True,
            )

        async def on_terminated(call_id: str, reason: str) -> None:
            terminated.append((call_id, reason))

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[pcm],
            on_invite=on_invite,
            on_terminated=on_terminated,
            send_override=lambda data, _addr: not sent.append(sip.parse_message(data)),
            max_pending_invites=1,
            deferred_invite_timeout=0.05,
        )
        body = sdp.build_offer(
            "192.168.1.48",
            "192.168.1.48",
            41000,
            [pcm],
        ).encode()

        def invite(call_id: str, cseq: int) -> bytes:
            return sip.build_request(
                "INVITE",
                "sip:Casa@192.168.1.10:5060",
                [
                    ("Via", f"SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bK{call_id}"),
                    ("From", "<sip:desk@192.168.1.48>;tag=remote"),
                    ("To", "<sip:Casa@192.168.1.10>"),
                    ("Contact", "<sip:desk@192.168.1.48:5060>"),
                    ("Call-ID", call_id),
                    ("CSeq", f"{cseq} INVITE"),
                    ("Content-Type", "application/sdp"),
                ],
                body,
            )

        await endpoint._handle_datagram(
            invite("deferred-one", 1),
            ("192.168.1.48", 5060),
        )
        self.assertIn("deferred-one", endpoint.pending_invites)
        await endpoint._handle_datagram(
            invite("deferred-two", 2),
            ("192.168.1.48", 5060),
        )
        self.assertEqual(sent[-1].status_code, 503)
        self.assertEqual(sent[-1].header("Retry-After"), "1")

        await asyncio.sleep(0.08)
        self.assertNotIn("deferred-one", endpoint.pending_invites)
        self.assertEqual(sent[-1].status_code, 480)
        self.assertEqual(terminated, [("deferred-one", "no_answer")])
        endpoint.cancel_request_tasks()

        unlimited = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10", local_rtp_port=40000,
            supported_formats=[pcm], on_invite=on_invite,
            send_override=lambda data, _addr: not sent.append(sip.parse_message(data)),
        )
        try:
            await unlimited._handle_datagram(invite("unlimited", 3), ("192.168.1.48", 5060))
            pending = unlimited.pending_invites["unlimited"]
            self.assertIsNone(pending.expiry_task)
            self.assertEqual(sent[-1].status_code, 180)
            unlimited.send_final_response("unlimited", 480, "Temporarily Unavailable")
            self.assertNotIn("unlimited", unlimited.pending_invites)
        finally:
            unlimited.cancel_request_tasks()

    async def test_listener_rejects_invite_sdp_with_wrong_content_type(self) -> None:
        sent: list[sip.SipMessage] = []
        pcm = audio_format.AudioFormat(16000, "s16le", 1, 20)
        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.168.1.10",
            local_rtp_port=40000,
            supported_formats=[pcm],
            on_invite=lambda _: None,  # type: ignore[arg-type]
            send_override=lambda data, _addr: not sent.append(sip.parse_message(data)),
        )
        body = sdp.build_offer(
            "192.168.1.48",
            "192.168.1.48",
            41000,
            [pcm],
        ).encode()
        request = sip.build_request(
            "INVITE",
            "sip:Casa@192.168.1.10:5060",
            [
                ("Via", "SIP/2.0/UDP 192.168.1.48:5060;branch=z9hG4bKwrong-type"),
                ("From", "<sip:desk@192.168.1.48>;tag=remote"),
                ("To", "<sip:Casa@192.168.1.10>"),
                ("Contact", "<sip:desk@192.168.1.48:5060>"),
                ("Call-ID", "wrong-content-type"),
                ("CSeq", "1 INVITE"),
                ("Content-Type", "application/octet-stream"),
            ],
            body,
        )

        await endpoint._handle_datagram(request, ("192.168.1.48", 5060))

        self.assertEqual(sent[-1].status_code, 415)
        self.assertEqual(sent[-1].header("Accept"), "application/sdp")

    async def test_call_client_offerless_update_refreshes_remote_target(self) -> None:
        class FakeTransport:
            def __init__(self) -> None:
                self.sent: list[tuple[bytes, tuple[str, int]]] = []

            def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
                self.sent.append((data, addr))

        pcm = sdp.RtpPcmFormat(96, "L16", 16000, 1, 32)
        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        transport = FakeTransport()
        client.transport = transport  # type: ignore[assignment]
        client.dialog_ids.remote_tag = "remote"
        client.dialog = sip_client.SipDialog(
            target="ESP",
            remote_host="127.0.0.2",
            remote_sip_port=5060,
            remote_rtp_host="127.0.0.2",
            remote_rtp_port=42000,
            local_rtp_port=41000,
            call_id=client.dialog_ids.call_id,
            local_uri="sip:HA@127.0.0.1:5060",
            remote_uri="sip:ESP@127.0.0.2:5060",
            send_format=pcm,
            recv_format=pcm,
            remote_target_uri="sip:ESP@127.0.0.2:5060",
        )
        update = sip.parse_message(
            sip.build_request(
                "UPDATE",
                "sip:HA@127.0.0.1:5060",
                [
                    ("Via", "SIP/2.0/UDP 127.0.0.2:5060;branch=z9hG4bKrefresh"),
                    ("From", "<sip:ESP@127.0.0.2>;tag=remote"),
                    ("To", f"<sip:HA@127.0.0.1>;tag={client.dialog_ids.local_tag}"),
                    ("Contact", "<sip:ESP@127.0.0.2:5090;transport=udp>"),
                    ("Call-ID", client.dialog_ids.call_id),
                    ("CSeq", "2 UPDATE"),
                ],
            )
        )

        self.assertIsNone(
            await client._handle_dialog_media_request(update, "127.0.0.2", 5060)
        )
        assert client.dialog is not None
        self.assertEqual(
            client.dialog.remote_target_uri,
            "sip:ESP@127.0.0.2:5090;transport=udp",
        )
        self.assertTrue(client.bye())
        await asyncio.sleep(0)
        bye, target = transport.sent[-1]
        self.assertEqual(
            sip.parse_message(bye).uri,
            "sip:ESP@127.0.0.2:5090;transport=udp",
        )
        self.assertEqual(target, ("127.0.0.2", 5090))

    async def test_call_client_refer_waits_for_final_notify(self) -> None:
        sent: list[tuple[bytes, tuple[str, int]]] = []
        pcm = sdp.RtpPcmFormat(96, "L16", 16000, 1, 32)
        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        client.transport = types.SimpleNamespace(
            sendto=lambda data, addr: sent.append((data, addr)),
            close=lambda: None,
        )
        client.dialog_ids.remote_tag = "remote"
        client.dialog = sip_client.SipDialog(
            target="ESP",
            remote_host="127.0.0.2",
            remote_sip_port=5060,
            remote_rtp_host="127.0.0.2",
            remote_rtp_port=42000,
            local_rtp_port=41000,
            call_id=client.dialog_ids.call_id,
            remote_tag="remote",
            local_uri="sip:HA@127.0.0.1:5060",
            remote_uri="sip:ESP@127.0.0.2:5060",
            send_format=pcm,
            recv_format=pcm,
            remote_target_uri="sip:ESP@127.0.0.2:5060",
        )
        replaces = sip_transfer.SipReplaces(
            "consult@example.test",
            to_tag="consult-remote",
            from_tag="consult-local",
        )
        owner = asyncio.create_task(
            client.refer(
                sip_transfer.SipReferTarget(
                    "sip:desk@example.test",
                    replaces,
                ),
                timeout=0.5,
            )
        )
        refer = await self._wait_for_sent_request(sent, "REFER")
        client.queue.put_nowait(
            (
                sip.build_response(
                    202,
                    "Accepted",
                    [
                        *(('Via', value) for value in refer.header_values("Via")),
                        ("From", refer.header("From")),
                        ("To", refer.header("To")),
                        ("Call-ID", refer.header("Call-ID")),
                        ("CSeq", refer.header("CSeq")),
                    ],
                ),
                ("127.0.0.2", 5060),
            )
        )
        notify = sip.build_request(
            "NOTIFY",
            client.dialog.local_uri,
            [
                ("Via", "SIP/2.0/UDP 127.0.0.2:5060;branch=z9hG4bKnotify"),
                ("From", "<sip:ESP@127.0.0.2>;tag=remote"),
                ("To", f"<sip:HA@127.0.0.1>;tag={client.dialog_ids.local_tag}"),
                ("Call-ID", client.dialog_ids.call_id),
                ("CSeq", "2 NOTIFY"),
                ("Event", "refer"),
                ("Subscription-State", "terminated;reason=noresource"),
                ("Content-Type", "message/sipfrag"),
            ],
            b"SIP/2.0 200 OK\r\n",
        )
        client.queue.put_nowait((notify, ("127.0.0.2", 5060)))

        result = await owner

        self.assertEqual(result, sip_client.SipTransferResult(True, 200, "completed"))
        self.assertEqual(
            sip_transfer.parse_refer_to(refer.header("Refer-To")),
            sip_transfer.SipReferTarget("sip:desk@example.test", replaces),
        )
        self.assertEqual(sip.parse_message(sent[-1][0]).status_code, 200)
        client.dialog = None
        await client.close()

    async def test_call_client_reports_incoming_refer_result_with_notify(self) -> None:
        sent: list[tuple[bytes, tuple[str, int]]] = []
        pcm = sdp.RtpPcmFormat(96, "L16", 16000, 1, 32)
        client = sip_client.SipCallClient(
            local_ip="127.0.0.1",
            local_name="HA",
            local_sip_port=5060,
            local_rtp_port=41000,
        )
        client.transport = types.SimpleNamespace(
            sendto=lambda data, addr: sent.append((data, addr)),
            close=lambda: None,
        )
        client.dialog_ids.remote_tag = "remote"
        client.dialog = sip_client.SipDialog(
            target="ESP",
            remote_host="127.0.0.2",
            remote_sip_port=5060,
            remote_rtp_host="127.0.0.2",
            remote_rtp_port=42000,
            local_rtp_port=41000,
            call_id=client.dialog_ids.call_id,
            remote_tag="remote",
            local_uri="sip:HA@127.0.0.1:5060",
            remote_uri="sip:ESP@127.0.0.2:5060",
            send_format=pcm,
            recv_format=pcm,
            remote_target_uri="sip:ESP@127.0.0.2:5060",
        )
        handled: list[sip_transfer.SipReferTarget] = []

        async def handle(target: sip_transfer.SipReferTarget) -> int:
            handled.append(target)
            return 200

        client.on_refer = handle
        request = sip.parse_message(
            sip.build_request(
                "REFER",
                client.dialog.local_uri,
                [
                    ("Via", "SIP/2.0/UDP 127.0.0.2:5060;branch=z9hG4bKrefer"),
                    ("From", "<sip:ESP@127.0.0.2>;tag=remote"),
                    ("To", f"<sip:HA@127.0.0.1>;tag={client.dialog_ids.local_tag}"),
                    ("Call-ID", client.dialog_ids.call_id),
                    ("CSeq", "2 REFER"),
                    ("Refer-To", "<sip:desk@example.test>"),
                ],
            )
        )

        self.assertIsNone(
            await client._dispatch_in_dialog_request(request, ("127.0.0.2", 5060))
        )
        self.assertEqual(sip.parse_message(sent[0][0]).status_code, 200)
        for notify_count, expected in enumerate((100, 200), start=1):
            for _ in range(100):
                notifications = [
                    message
                    for raw, _addr in sent
                    if (message := sip.parse_message(raw)).method == "NOTIFY"
                ]
                if len(notifications) >= notify_count:
                    notify = notifications[-1]
                    break
                await asyncio.sleep(0)
            else:
                raise AssertionError("expected NOTIFY was not sent")
            status = sip_transfer.parse_sipfrag_status(notify.body)
            self.assertEqual(status, expected)
            client.queue.put_nowait(
                (
                    sip.build_response(
                        200,
                        "OK",
                        [
                            *(('Via', value) for value in notify.header_values("Via")),
                            ("From", notify.header("From")),
                            ("To", notify.header("To")),
                            ("Call-ID", notify.header("Call-ID")),
                            ("CSeq", notify.header("CSeq")),
                        ],
                    ),
                    ("127.0.0.2", 5060),
                )
            )
            if expected == 100:
                while not handled:
                    await asyncio.sleep(0)
        assert client._incoming_refer_task is not None
        await client._incoming_refer_task

        self.assertEqual(handled, [sip_transfer.SipReferTarget("sip:desk@example.test")])
        client.dialog = None
        await client.close()

    def test_diagnostic_reason_text_cannot_override_final_sip_status(self) -> None:
        msg = sip.SipMessage(
            status_code=486,
            reason="Busy Here",
            headers=(
                ("Reason", 'SIP;cause=486;text="DND"'),
            ),
        )
        self.assertEqual(sip_client_types._sip_decline_reason(msg), "busy")

    def test_roster_target_matching_ignores_spaces_and_underscores(self) -> None:
        entries = [
            roster.RosterEntry(
                id="Spotpear Ball v2",
                name="Spotpear Ball v2",
                address="192.168.1.31",
                metadata={"sip_port": 5060},
            ),
            roster.RosterEntry(
                id="Casa",
                name="Casa",
                address="192.168.1.10",
                metadata={"sip_port": 5060},
            ),
        ]
        decision = router.resolve_esp_origin("Spotpear_Ball_v2", entries, "sip:Spotpear_Ball_v2@192.168.1.10:5060")
        self.assertEqual(decision.action, router.RouteAction.DIRECT)
        self.assertIsNotNone(decision.entry)
        assert decision.entry is not None
        self.assertEqual(decision.entry.address, "192.168.1.31")

    def test_esp_roster_entry_with_address_is_direct_even_without_transport_param(self) -> None:
        entries = [
            roster.RosterEntry(
                id="Casa",
                name="Casa",
                address="192.168.1.10",
                metadata={"sip_port": 5060, "sip_transport": "tcp"},
            ),
            roster.RosterEntry(
                id="Cucina",
                name="Cucina",
                address="192.168.1.31",
                metadata={"sip_port": 5060},
            ),
        ]
        decision = router.resolve_esp_origin("Cucina", entries, "sip:Cucina@192.168.1.10:5060;transport=tcp")
        self.assertEqual(decision.action, router.RouteAction.DIRECT)
        self.assertEqual(decision.sip_uri, "sip:Cucina@192.168.1.31")

    async def test_dahua_receive_only_h264_without_fmtp_survives_answer_and_redial(self) -> None:
        """A legacy answer must not require a browser camera or fake sendrecv offer."""
        requests = []

        class DoorStation(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, raw, address):
                request = sip.parse_message(raw)
                requests.append(request)
                if request.method not in {"INVITE", "BYE"}:
                    return
                headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
                to = request.header("To")
                headers.append(("To", to if ";tag=" in to else to + ";tag=door"))
                body = b""
                if request.method == "INVITE":
                    port = self.transport.get_extra_info("sockname")[1]
                    headers.extend([
                        ("Contact", f"<sip:door@127.0.0.1:{port}>"),
                        ("Content-Type", "application/sdp"),
                    ])
                    # Reported by issue #115: no H.264 fmtp, sendrecv even
                    # when HA offers recvonly. Keep the wire answer independent
                    # of our offer builder and codec negotiation helpers.
                    body = (
                        "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Door\r\n"
                        "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                        "m=audio 45000 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=sendrecv\r\n"
                        "m=video 45002 RTP/AVP 105\r\na=rtpmap:105 H264/90000\r\na=sendrecv\r\n"
                    ).encode()
                self.transport.sendto(sip.build_response(200, "OK", headers, body), address)

        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            DoorStation, local_addr=("127.0.0.1", 0),
        )
        port = transport.get_extra_info("sockname")[1]
        audio = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
        video = sdp.RtpVideoFormat(
            payload_type=105, profile_level_id="42001f",
            packetization_mode=0, level_asymmetry_allowed=False,
        )
        try:
            for _ in range(2):
                requests.clear()
                client = sip_client.SipCallClient(
                    local_ip="127.0.0.1", local_name="Browser", local_sip_port=0,
                    local_rtp_port=41000, supported_send_rtp_formats=(audio,),
                    supported_recv_rtp_formats=(audio,), local_video_rtp_port=41002,
                    video_formats=(video,), video_direction="recvonly",
                )
                try:
                    result = await client.invite(
                        target="door", remote_host="127.0.0.1", remote_sip_port=port,
                        request_uri=f"sip:door@127.0.0.1:{port}", timeout=2,
                    )
                    self.assertEqual(result, "in_call")
                    self.assertIsNotNone(client.dialog)
                    self.assertEqual(client.dialog.local_audio_direction, "sendrecv")
                    self.assertEqual(client.dialog.local_video_direction, "recvonly")
                    self.assertEqual(client.dialog.video_format.packetization_mode, 0)
                    self.assertTrue(sdp.browser_video_receive_supported(client.dialog.video_format))
                    self.assertFalse(sdp.browser_video_send_supported(client.dialog.video_format))
                    self.assertIn(b"a=recvonly", requests[0].body)
                    self.assertFalse(any(request.method == "BYE" for request in requests))
                    await client.terminate(timeout=2)
                finally:
                    await client.close()
                self.assertIsNone(client.transport)
                self.assertIsNone(client.dialog)
        finally:
            transport.close()
