"""Real UDP witnesses shared by endpoint local-offer regression tests.

The repository protocol bootstrap isolates HA imports only. The listener/client,
parser, SDP negotiator, SIP requests, responses and acknowledgements are real.
No test patches production signaling or negotiation methods.
"""

import asyncio
from dataclasses import replace
import socket

from ..voip_phase1_support import audio_format, sdp, sip, sip_listener, sip_client
from custom_components.voip_stack.core.codec_policy import CodecPolicy


def udp():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.setblocking(False)
    return sock


def description(port=41000, payload=0, frame_ms=20):
    encoding = "PCMU" if payload == 0 else "PCMA"
    return ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {port} RTP/AVP {payload}\r\na=rtpmap:{payload} {encoding}/8000\r\n"
            f"a=ptime:{frame_ms}\r\na=sendrecv\r\n").encode()


async def observe_listener_offer(mode, *, compensate=False):
    loop = asyncio.get_running_loop()
    bound, peer = udp(), udp()
    local_port, peer_port = bound.getsockname()[1], peer.getsockname()[1]
    call_id = "architectural-outcome-" + mode
    terminated = []

    async def on_invite(invite):
        answer = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", 40000,
            invite.send_format, invite.recv_format, recv_formats=invite.recv_formats,
            send_formats=invite.send_formats, dtmf_direction=invite.dtmf_direction,
            remote_sdp=invite.remote_sdp)
        return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer, media_contract=invite)

    async def on_terminated(identity, reason):
        terminated.append([identity, reason])

    owner = sip_listener.SipUdpEndpoint(local_ip="127.0.0.1", local_sip_port=local_port,
        local_rtp_port=40000, supported_formats=[audio_format.AudioFormat(8000)],
        on_invite=on_invite, on_terminated=on_terminated)
    transport, _ = await loop.create_datagram_endpoint(lambda: owner, sock=bound)
    methods, targets, prack_routes = [], [], []

    async def receive(predicate, timeout=2):
        async with asyncio.timeout(timeout):
            while True:
                raw, _ = await loop.sock_recvfrom(peer, 65536)
                message = sip.parse_message(raw)
                if message.method:
                    methods.append(message.method)
                    targets.append((message.method, message.uri))
                if predicate(message):
                    return message

    task = None
    try:
        headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{peer_port};branch=z9hG4bK-{mode};rport"),
            ("From", "<sip:peer@127.0.0.1>;tag=peer"), ("To", "<sip:desk@127.0.0.1>"),
            ("Call-ID", call_id), ("CSeq", "1 INVITE"),
            ("Contact", f"<sip:peer@127.0.0.1:{peer_port}>"), ("Content-Type", "application/sdp")]
        if mode == "reliable_routed":
            headers.append(("Record-Route", f"<sip:proxy@127.0.0.1:{peer_port};lr>"))
        await loop.sock_sendto(peer, sip.build_request("INVITE", f"sip:desk@127.0.0.1:{local_port}",
            headers, description()), ("127.0.0.1", local_port))
        initial = await receive(lambda x: x.status_code == 200)
        ack_headers = [(name, initial.header(name)) for name in ("Via", "From", "To", "Call-ID")]
        ack_headers.append(("CSeq", "1 ACK"))
        await loop.sock_sendto(peer, sip.build_request("ACK", f"sip:desk@127.0.0.1:{local_port}", ack_headers),
                               ("127.0.0.1", local_port))
        current = owner.active_dialogs[call_id]
        previous = current.invite
        previous_local_sdp = current.local_sdp_body or current.answer_sdp
        kwargs = {"expected_invite": replace(previous)} if mode == "superseded" else {}
        if mode == "not_sent":
            await current.update_lock.acquire()
        task = asyncio.create_task(owner.async_prepare_local_offer(call_id,
            local_video_rtp_port=0, video_formats=(), session_refresh=mode != "not_sent_invalid",
            timeout=.05 if mode == "not_sent" else .3, **kwargs))
        if mode in {"not_sent", "not_sent_invalid", "superseded"}:
            try:
                outcome = await asyncio.wait_for(task, 1)
            finally:
                if mode == "not_sent":
                    current.update_lock.release()
            return {"outcome": outcome.status.value, "sent": outcome.sent,
                "blocked_by": outcome.blocked_by,
                "candidate": outcome.candidate is not None, "candidate_audio_port": None,
                "dialog_retained": call_id in owner.active_dialogs,
                "previous_contract_retained": current.invite is previous,
                "old_audio_port": current.invite.remote_rtp_port,
                "prepared": current.prepared_video_reinvite is not None,
                "wire_methods": methods}
        request = await receive(lambda x: x.method == "INVITE")
        if mode not in {"timeout", "cancelled"}:
            status = {"rejected488": 488, "glare491": 491, "lost481": 481, "timeout408": 408,
                      "reliable_answer": 183}.get(mode, 200)
            body = {"accepted": description(42000), "audio_rejected": description(0),
                    "changed_contact_invalid": description(0),
                    "unoffered_codec": description(42000, payload=8), "empty_answer": b"",
                    "wrong_content_type": description(42000),
                    "reliable_answer": description(42000)}.get(mode, b"")
            if mode.startswith("reliable_"):
                status, body = 183, description(42000)
            response_headers = [(name, request.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
            user = "replacement" if mode == "changed_contact_invalid" else "peer"
            response_headers.append(("Contact", f"<sip:{user}@127.0.0.1:{peer_port}>"))
            if body:
                response_headers.append(("Content-Type", "text/plain" if mode == "wrong_content_type" else "application/sdp"))
            if mode.startswith("reliable_"):
                response_headers.extend((("Require", "100rel"),
                    ("RSeq", "invalid" if mode == "reliable_invalid_rseq" else "7")))
            await loop.sock_sendto(peer, sip.build_response(status, "OK" if status == 200 else "Rejected", response_headers, body),
                                   ("127.0.0.1", local_port))
            if mode.startswith("reliable_"):
                try:
                    prack = await receive(lambda x: x.method == "PRACK", timeout=.15)
                except TimeoutError:
                    prack = None
                if prack is not None and mode != "reliable_prack_timeout":
                    prack_routes.extend(prack.header_values("Route"))
                    assert prack.header("RAck") == f"7 {sip.parse_cseq(request.header('CSeq')).number} INVITE"
                    prack_headers = [(name, prack.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
                    await loop.sock_sendto(peer, sip.build_response(200, "OK", prack_headers), ("127.0.0.1", local_port))
                    if mode in {"reliable_duplicate", "reliable_out_of_order"}:
                        sequence = "7" if mode == "reliable_duplicate" else "9"
                        repeated = [(name, sequence if name == "RSeq" else value) for name, value in response_headers]
                        await loop.sock_sendto(peer, sip.build_response(183, "Session Progress", repeated, description(43000)),
                                               ("127.0.0.1", local_port))
                    final_headers = [(name, value) for name, value in response_headers
                                     if name not in {"Content-Type", "Require", "RSeq"}]
                    final_status = 488 if mode == "reliable_final_488" else 200
                    final_body = description(43000) if mode == "reliable_final_changed" else b""
                    if final_body:
                        final_headers.append(("Content-Type", "application/sdp"))
                    await loop.sock_sendto(peer, sip.build_response(final_status, "Final", final_headers, final_body),
                                           ("127.0.0.1", local_port))
                    await receive(lambda x: x.method == "ACK")
            else:
                await receive(lambda x: x.method == "ACK")
        async def acknowledge_bye():
            bye = await receive(lambda x: x.method == "BYE")
            headers = [(name, bye.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
            await loop.sock_sendto(peer, sip.build_response(200, "OK", headers),
                                   ("127.0.0.1", local_port))

        monitor = asyncio.create_task(acknowledge_bye())
        try:
            if mode == "cancelled":
                task.cancel()
            try:
                outcome = await asyncio.wait_for(task, 2)
                candidate = outcome.candidate
            except asyncio.CancelledError:
                assert mode == "cancelled"
                outcome, candidate = None, None
        finally:
            if not monitor.done():
                monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        compensation = {}
        identity_rejected = True
        if candidate is not None:
            identity_rejected = not owner.commit_prepared_reinvite(call_id, previous, replace(candidate))
        if compensate:
            restoring = asyncio.create_task(owner.restore_prepared_reinvite(
                call_id, previous, candidate, previous_local_sdp=previous_local_sdp, commit=False))
            request = await receive(lambda x: x.method == "INVITE")
            headers = [(name, request.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
            headers.extend((("Contact", f"<sip:peer@127.0.0.1:{peer_port}>"),
                            ("Content-Type", "application/sdp")))
            await loop.sock_sendto(peer, sip.build_response(200, "OK", headers, description(43000, frame_ms=40)),
                                   ("127.0.0.1", local_port))
            await receive(lambda x: x.method == "ACK")
            restored = await asyncio.wait_for(restoring, 2)
            compensation = {"compensated_port": restored.remote_rtp_port if restored else None,
                "compensated_frame_ms": restored.send_format.frame_ms if restored else None,
                "accepted_baseline_retained": current.invite is candidate,
                "compensation_staged": current.prepared_video_reinvite is not None}
            assert restored is not None
            assert owner.commit_prepared_reinvite(call_id, candidate, restored)
            compensation["published_port"] = current.invite.remote_rtp_port
        return {"identity_rejected": identity_rejected, **compensation,
            "owner": "UAS", "case": mode,
            "outcome": outcome.status.value if outcome else "cancelled",
            "sent": outcome.sent if outcome else "INVITE" in methods,
            "candidate": candidate is not None,
            "candidate_audio_port": candidate.remote_rtp_port if candidate else None,
            "dialog_retained": call_id in owner.active_dialogs,
            "previous_contract_retained": current.invite is previous,
            "old_audio_port": current.invite.remote_rtp_port,
            "prepared": current.prepared_video_reinvite is not None,
            "wire_methods": methods, "wire_targets": targets, "prack_routes": prack_routes,
            "terminated": terminated}
    finally:
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        transport.close()
        await owner.wait_closed()
        peer.close()
        assert not owner._request_tasks
        assert not owner._maintenance_tasks


async def observe_client_offer(mode, *, compensate=False):
    methods, requests, targets, prack_routes = [], [], [], []
    bye_seen = asyncio.Event()
    offer_seen = asyncio.Event()

    class Peer(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, raw, address):
            request = sip.parse_message(raw)
            methods.append(request.method)
            targets.append((request.method, request.uri))
            if request.method not in {"INVITE", "BYE", "PRACK"}:
                return
            headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
            to = request.header("To")
            headers.append(("To", to if ";tag=" in to else to + ";tag=peer"))
            body = b""
            status = 200
            if request.method == "PRACK":
                prack_routes.extend(request.header_values("Route"))
                assert request.header("RAck") == f"7 {sip.parse_cseq(self.pending_final.header('CSeq')).number} INVITE"
                if mode == "reliable_prack_timeout":
                    return
                self.transport.sendto(sip.build_response(200, "OK", headers), address)
                final_headers = [(name, self.pending_final.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
                if mode in {"reliable_duplicate", "reliable_out_of_order"}:
                    sequence = "7" if mode == "reliable_duplicate" else "9"
                    repeated = [*final_headers, ("Require", "100rel"), ("RSeq", sequence), ("Content-Type", "application/sdp")]
                    self.transport.sendto(sip.build_response(183, "Session Progress", repeated, description(43000)), address)
                final_status = 488 if mode == "reliable_final_488" else 200
                final_body = description(43000) if mode == "reliable_final_changed" else b""
                if final_body:
                    final_headers.append(("Content-Type", "application/sdp"))
                self.transport.sendto(sip.build_response(final_status, "Final", final_headers, final_body), address)
                return
            if request.method == "INVITE":
                requests.append(request)
                if len(requests) > 1:
                    offer_seen.set()
                    if mode in {"timeout", "cancelled"}:
                        return
                user = "replacement" if mode == "changed_contact_invalid" and len(requests) > 1 else "peer"
                headers.append(("Contact", f"<sip:{user}@127.0.0.1:{self.transport.get_extra_info('sockname')[1]}>"))
                if len(requests) == 1:
                    body = description()
                    if mode == "reliable_routed":
                        headers.append(("Record-Route", f"<sip:proxy@127.0.0.1:{self.transport.get_extra_info('sockname')[1]};lr>"))
                else:
                    status = {"rejected488": 488, "glare491": 491, "lost481": 481, "timeout408": 408,
                              "reliable_answer": 183}.get(mode, 200)
                    body = {"accepted": description(42000), "audio_rejected": description(0),
                            "changed_contact_invalid": description(0),
                            "unoffered_codec": description(42000, 8), "empty_answer": b"",
                            "wrong_content_type": description(42000),
                            "reliable_answer": description(42000)}.get(mode, b"")
                    if mode.startswith("reliable_"):
                        status, body = 183, description(42000)
                        headers.extend((("Require", "100rel"),
                            ("RSeq", "invalid" if mode == "reliable_invalid_rseq" else "7")))
                        self.pending_final = request
                if compensate and len(requests) == 3:
                    status, body = 200, description(43000, frame_ms=40)
                if body:
                    headers.append(("Content-Type", "text/plain" if mode == "wrong_content_type" and len(requests) > 1 else "application/sdp"))
            else:
                bye_seen.set()
            self.transport.sendto(sip.build_response(status, "OK" if status == 200 else "Rejected", headers, body), address)

    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(Peer, local_addr=("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="MediaAudit", local_sip_port=0,
        local_rtp_port=40000, supported_formats=[audio_format.AudioFormat(8000)],
        include_common_codecs=True, codec_policy=CodecPolicy(audio=("PCMU",)))
    try:
        assert await client.invite(target="peer", remote_host="127.0.0.1", remote_sip_port=port,
            request_uri=f"sip:peer@127.0.0.1:{port}", timeout=2) == "in_call"
        previous = client.dialog
        methods.clear()
        targets.clear()
        kwargs = {"expected_dialog": replace(previous)} if mode == "superseded" else {}
        if mode == "not_sent":
            await client._local_offer_lock.acquire()
        try:
            preparing = asyncio.create_task(client.async_prepare_local_offer(local_video_rtp_port=0,
                video_formats=(), session_refresh=mode != "not_sent_invalid",
                timeout=.05 if mode == "not_sent" else .3, **kwargs))
            if mode == "cancelled":
                await asyncio.wait_for(offer_seen.wait(), 1)
                preparing.cancel()
            try:
                outcome = await preparing
            except asyncio.CancelledError:
                assert mode == "cancelled"
                outcome = None
        finally:
            if mode == "not_sent":
                client._local_offer_lock.release()
        candidate = outcome.candidate if outcome else None
        try:
            await asyncio.wait_for(bye_seen.wait(), .08)
        except TimeoutError:
            pass
        compensation = {}
        identity_rejected = True
        if candidate is not None:
            identity_rejected = not client.commit_prepared_reinvite(previous, replace(candidate))
        if compensate:
            restored = await client.restore_prepared_reinvite(previous, candidate, commit=False)
            compensation = {"compensated_port": restored.remote_rtp_port if restored else None,
                "compensated_frame_ms": restored.send_format.frame_ms if restored else None,
                "accepted_baseline_retained": client.dialog is candidate,
                "compensation_staged": client._prepared_reinvite is not None}
            assert restored is not None
            assert client.commit_prepared_reinvite(candidate, restored)
            compensation["published_port"] = client.dialog.remote_rtp_port
        return {"identity_rejected": identity_rejected, **compensation,
            "owner": "UAC", "case": mode,
            "outcome": outcome.status.value if outcome else "cancelled",
            "blocked_by": outcome.blocked_by if outcome else None,
            "sent": outcome.sent if outcome else "INVITE" in methods,
            "candidate": candidate is not None,
            "candidate_audio_port": candidate.remote_rtp_port if candidate else None,
            "dialog_retained": client.dialog is not None,
            "previous_contract_retained": client.dialog is previous,
            "old_audio_port": client.dialog.remote_rtp_port if client.dialog else None,
            "prepared": client._prepared_reinvite is not None,
            "wire_methods": methods.copy(), "wire_targets": targets.copy(), "prack_routes": prack_routes}
    finally:
        # Snapshot above excludes this deliberate test teardown BYE.
        await client.close()
        transport.close()
