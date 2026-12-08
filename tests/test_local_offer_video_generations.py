"""Accepted audio is authoritative even when optional video is declined.

All negotiations use real UDP peers. This checks the complete candidate handed
back to the media owner; it does not claim physical audio or video playback.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

from .voip_phase1_support import audio_format, sdp, sip, sip_client
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.core.media.local_offer import LocalOfferStatus


def jpeg_with_bounds():
    attributes = sdp.parse_imageattr("26 send [x=320,y=240] recv [x=320,y=240]")
    assert attributes is not None
    return replace(sdp.DEFAULT_VIDEO_FORMATS[3], image_attributes=attributes[1])


class VideoPeer(asyncio.DatagramProtocol):
    """A wire peer with explicit, independently chosen answer generations."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.requests = []
        self.responses = []
        self.invites = []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, raw, address):
        request = sip.parse_message(raw)
        self.requests.append(request)
        if request.method not in {"INVITE", "BYE"}:
            return
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        to = request.header("To")
        headers.append(("To", to if ";tag=" in to else to + ";tag=peer"))
        body, status = "", 200
        if request.method == "INVITE":
            self.invites.append(request)
            answer = self.answers[len(self.invites) - 1]
            status = answer.get("status", 200)
            headers.append(("Contact", f"<sip:peer@127.0.0.1:{self.transport.get_extra_info('sockname')[1]}>"))
            if status == 200:
                selected = sdp.offered_pcm_formats(request.body)[0]
                selected = replace(selected, frame_ms=answer.get("frame_ms", 20))
                body = sdp.build_answer_directional(
                    "127.0.0.1", "127.0.0.1", answer["audio_port"], selected, selected,
                    remote_sdp=sdp.remove_image_attributes(request.body),
                    video_port=answer.get("video_port", 0), video_format=sdp.DEFAULT_VIDEO_FORMATS[3],
                    video_direction="sendrecv" if answer.get("video_port", 0) else "inactive",
                )
                if answer.get("incompatible_imageattr"):
                    body += "a=imageattr:26 send [x=640,y=480] recv [x=640,y=480]\r\n"
                headers.append(("Content-Type", "application/sdp"))
        self.responses.append((status, body))
        self.transport.sendto(sip.build_response(status, "OK" if status == 200 else "Not Acceptable Here", headers, body.encode()), address)


@asynccontextmanager
async def video_client(answers, *, initial_video=True):
    peer = VideoPeer(answers)
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: peer, local_addr=("127.0.0.1", 0),
    )
    port = transport.get_extra_info("sockname")[1]
    jpeg = sdp.DEFAULT_VIDEO_FORMATS[3]
    client = sip_client.SipCallClient(
        local_ip="127.0.0.1", local_name="VideoGenerations", local_sip_port=0,
        local_rtp_port=40000, local_video_rtp_port=43000 if initial_video else 0,
        supported_formats=[audio_format.AudioFormat(8000)], include_common_codecs=True,
        codec_policy=CodecPolicy(audio=("PCMU",)),
        video_formats=(jpeg,) if initial_video else (), video_direction="sendrecv",
    )
    try:
        assert await client.invite(target="peer", remote_host="127.0.0.1", remote_sip_port=port,
            request_uri=f"sip:peer@127.0.0.1:{port}", timeout=2) == "in_call"
        yield client, peer
    finally:
        await client.close()
        transport.close()


async def test_port_zero_video_answer_keeps_capabilities_and_commits_changed_audio():
    answers = [
        {"audio_port": 41000, "video_port": 44000},
        {"audio_port": 42000, "video_port": 0, "frame_ms": 30},
        {"audio_port": 42000, "video_port": 45000, "frame_ms": 30},
    ]
    async with video_client(answers) as (client, peer):
        jpeg = sdp.DEFAULT_VIDEO_FORMATS[3]
        previous = client.dialog
        assert previous.remote_rtp_port == 41000
        result = await client.async_prepare_local_offer(
            local_video_rtp_port=43000, video_formats=(jpeg,), video_direction="sendrecv", timeout=2,
        )
        assert result.status is LocalOfferStatus.ACCEPTED
        candidate = result.candidate
        assert candidate is not None and candidate.video_format is None
        assert candidate.remote_rtp_port == 42000
        assert candidate.send_format.frame_ms == 30
        assert client.dialog is previous
        assert client.commit_prepared_reinvite(previous, candidate)
        assert client.dialog is candidate
        assert client.video_formats == ()
        assert client.video_offer_formats == (jpeg,)
        assert client.video_receive_allowed
        assert candidate.local_video_rtp_port == 0

        # Admission capabilities survived. A media owner can reserve a fresh
        # port for a peer's subsequent offer without inventing codecs again.
        remote_sdp = sdp.build_video_reoffer(peer.responses[-1][1], video_port=45000,
            video_formats=(jpeg,), video_direction="sendrecv")
        request = sip.parse_message(sip.build_request("INVITE", "sip:local@127.0.0.1",
            [("Content-Type", "application/sdp")], remote_sdp.encode()))
        parsed = client._answer_remote_offer(request, local_video_rtp_port=43000)
        assert parsed is not None and parsed[0].video_format is not None
        assert parsed[0].video_format.encoding == "JPEG"

        resumed = await client.async_prepare_local_offer(
            local_video_rtp_port=43000, video_formats=client.video_offer_formats,
            video_direction="sendrecv", timeout=2,
        )
        assert resumed.status is LocalOfferStatus.ACCEPTED
        assert resumed.candidate.video_format.encoding == "JPEG"
        assert client.commit_prepared_reinvite(candidate, resumed.candidate)
        assert client.dialog.remote_rtp_port == 42000
        assert client.dialog.remote_video_rtp_port == 45000
        assert all(request.method != "BYE" for request in peer.requests)


async def test_refused_image_attribute_retry_stages_the_already_accepted_generation():
    answers = [
        {"audio_port": 41000},
        {"audio_port": 42000, "video_port": 44000, "frame_ms": 30, "incompatible_imageattr": True},
        {"status": 488},
    ]
    async with video_client(answers, initial_video=False) as (client, peer):
        previous = client.dialog
        assert previous.remote_rtp_port == 41000
        assert previous.send_format.frame_ms == 20
        result = await client.async_prepare_local_offer(
            local_video_rtp_port=43000, video_formats=(jpeg_with_bounds(),), timeout=2,
        )
        assert [status for status, _ in peer.responses[:3]] == [200, 200, 488]
        assert b"a=imageattr:" in peer.invites[1].body
        assert b"a=imageattr:" not in peer.invites[2].body
        assert "m=audio 42000" in peer.responses[1][1]
        assert "a=ptime:30" in peer.responses[1][1]
        # The 488 rejects only the second offer. It cannot undo the first 200.
        assert result.status is LocalOfferStatus.ACCEPTED
        candidate = result.candidate
        assert candidate is not None
        assert candidate.remote_rtp_port == 42000
        assert candidate.send_format.frame_ms == 30
        assert candidate.remote_video_rtp_port == 44000
        assert candidate.local_sdp_body.encode() == peer.invites[1].body
        assert client.dialog is previous
        assert client.commit_prepared_reinvite(previous, candidate)
        assert client.dialog is candidate
        assert all(request.method != "BYE" for request in peer.requests)
