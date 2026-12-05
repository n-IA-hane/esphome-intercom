"""The serialized SIP response cannot accept an obsolete media preparation."""

from tests import media_negotiation_inputs as media_inputs

import asyncio

import pytest

from . import test_sip_protocol as protocol
from .voip_phase1_support import audio_format, sdp, sip, sip_client, sip_listener


@pytest.mark.parametrize("method", ["INVITE", "UPDATE"])
def test_client_refuses_stale_media_before_success_response_and_accepts_fresh_retry(method):
    async def run():
        client, previous, sent, negotiated = protocol.SipProtocolBugFixAsyncTest._confirmed_audio_client()
        owner = [object()]
        operations = []
        invalidate = True

        async def prepare(_previous, candidate, _method):
            captured = owner[0]
            def validate():
                if owner[0] is not captured:
                    raise RuntimeError("The prepared connection was replaced")
            async def commit():
                validate()
                operations.append(("commit", candidate.remote_rtp_port))
            async def rollback():
                operations.append(("rollback", candidate.remote_rtp_port))
            if invalidate:
                owner[0] = object()
            return sip_client.PreparedDialogMediaUpdate(commit, rollback, validate=validate)

        client.on_media_update = prepare
        body = media_inputs.build_offer_directional("127.0.0.2", "127.0.0.2", 43000,
            [negotiated.audio_format], [negotiated.audio_format])
        try:
            for sequence, status in ((2, 488), (3, 200)):
                request = protocol.SipProtocolBugFixAsyncTest._remote_dialog_request(
                    client, method, sequence, body=body)
                await client._dispatch_in_dialog_request(sip.parse_message(request), ("127.0.0.2", 5060))
                replies = [sip.parse_message(raw) for raw, _ in sent]
                reply = next(item for item in reversed(replies)
                    if item.is_response and item.header("CSeq") == f"{sequence} {method}")
                assert reply.status_code == status
                assert not any(item.method == "BYE" for item in replies)
                if status == 488:
                    assert not reply.body
                    assert client.dialog is previous
                    assert operations == [("rollback", 43000)]
                else:
                    assert client.dialog is not previous
                    assert client.dialog.remote_rtp_port == 43000
                    assert operations == [("rollback", 43000), ("commit", 43000)]
                invalidate = False
        finally:
            client.dialog = None
            client.transport = None
            await client.close()
    asyncio.run(run())


@pytest.mark.parametrize("phase,method", [("initial", "INVITE"), ("dialog", "INVITE"), ("dialog", "UPDATE")])
def test_listener_refuses_stale_media_before_success_response(phase, method):
    async def run():
        sent, operations = [], []
        owner = [object()]
        audio = audio_format.AudioFormat(8000)
        call_id = f"preflight-{phase}-{method}"

        async def prepare(invite, *, stale):
            captured = owner[0]
            def validate():
                if owner[0] is not captured:
                    raise RuntimeError("The prepared connection was replaced")
            async def commit():
                validate()
                operations.append(("commit", invite.remote_rtp_port))
            async def rollback():
                operations.append(("rollback", invite.remote_rtp_port))
            answer = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", 40000,
                invite.send_format, invite.recv_format, recv_formats=invite.recv_formats,
                send_formats=invite.send_formats, dtmf_direction=invite.dtmf_direction,
                remote_sdp=invite.remote_sdp)
            if stale:
                owner[0] = object()
            return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer,
                media_contract=invite, commit=commit, rollback=rollback, validate=validate)

        async def initial(invite):
            return await prepare(invite, stale=phase == "initial")
        async def updated(_previous, candidate, _method):
            return await prepare(candidate, stale=True)
        endpoint = sip_listener.SipUdpEndpoint(local_ip="127.0.0.1", local_sip_port=5060,
            local_rtp_port=40000, supported_formats=[audio], on_invite=initial,
            on_media_update=updated, send_override=lambda raw, _addr: not sent.append(raw))

        def request(sequence, request_method, *, tag="", port=42000):
            body = media_inputs.build_offer_directional("127.0.0.2", "127.0.0.2", port, [audio], [audio])
            headers = [("Via", f"SIP/2.0/UDP 127.0.0.2:5060;branch=z9hG4bK-guard-{sequence}"),
                ("From", "<sip:peer@127.0.0.2>;tag=peer"),
                ("To", "<sip:desk@127.0.0.1>" + (f";tag={tag}" if tag else "")),
                ("Call-ID", call_id), ("CSeq", f"{sequence} {request_method}"),
                ("Contact", "<sip:peer@127.0.0.2:5060>"), ("Content-Type", "application/sdp")]
            return sip.build_request(request_method, "sip:desk@127.0.0.1", headers,
                b"" if request_method == "ACK" else body.encode())

        async def send(sequence, request_method, **options):
            await endpoint._handle_datagram(request(sequence, request_method, **options), ("127.0.0.2", 5060))
            async with asyncio.timeout(1):
                while True:
                    replies = [sip.parse_message(raw) for raw in sent]
                    for reply in reversed(replies):
                        if reply.is_response and reply.header("CSeq") == f"{sequence} {request_method}" and reply.status_code >= 200:
                            return reply
                    await asyncio.sleep(0)

        try:
            response = await send(1, "INVITE")
            if phase == "dialog":
                assert response.status_code == 200
                tag = sip.extract_tag(response.header("To"))
                await endpoint._handle_datagram(request(1, "ACK", tag=tag), ("127.0.0.2", 5060))
                active = endpoint.active_dialogs[call_id]
                previous = active.invite
                response = await send(2, method, tag=tag, port=43000)
                assert endpoint.active_dialogs[call_id] is active
                assert active.invite is previous
                assert operations == [("commit", 42000), ("rollback", 43000)]
            else:
                assert call_id not in endpoint.active_dialogs
                async with asyncio.timeout(1):
                    while not operations:
                        await asyncio.sleep(0)
                assert operations == [("rollback", 42000)]
            assert response.status_code == 488
            assert not response.body
            assert not any(sip.parse_message(raw).method == "BYE" for raw in sent)
        finally:
            endpoint.connection_lost(None)
            await endpoint.wait_closed()
    asyncio.run(run())
