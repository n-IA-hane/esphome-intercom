"""Production SIP candidates retain both receivers' retired RTP meanings."""

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient, SipDialog
from dataclasses import replace
import pytest

pytestmark = pytest.mark.ha


def description(*mappings, video=""):
    payloads = " ".join(str(number) for number, _ in mappings)
    maps = "".join(f"a=rtpmap:{number} {mapping}\r\n" for number, mapping in mappings)
    return ("v=0\r\no=- 1 1 IN IP4 192.0.2.2\r\ns=Independent peer\r\n"
            "c=IN IP4 192.0.2.2\r\nt=0 0\r\n"
            f"m=audio 40000 RTP/AVP {payloads}\r\n{maps}a=ptime:20\r\na=sendrecv\r\n" + video)


def dialog(send, receive, **extra):
    return SipDialog(target="Door", remote_host="192.0.2.2", remote_sip_port=5060,
        remote_rtp_host="192.0.2.2", remote_rtp_port=40000, local_rtp_port=40002,
        call_id="payload-lifetime", local_uri="sip:HA@192.0.2.1", remote_uri="sip:Door@192.0.2.2",
        remote_target_uri="sip:Door@192.0.2.2", send_format=send, recv_format=receive,
        recv_formats=(receive,), send_formats=(send,), **extra)


def answer_candidate(client, current, offer, body, *, video=()):
    answer = sip.parse_message(sip.build_response(200, "OK", [
        ("Content-Type", "application/sdp"), ("Contact", "<sip:Door@192.0.2.2>")], body.encode()))
    return client._dialog_candidate_from_answer(current, offer, answer,
        local_video_rtp_port=40004 if video else 0, offered_video_formats=video,
        video_direction="sendrecv" if video else "inactive", session_version=2)


@pytest.mark.parametrize("offerer", ["local", "remote"])
def test_retired_peer_receive_number_cannot_change_codec_after_offerer_changes(offerer):
    client = SipCallClient(local_ip="192.0.2.1", local_name="HA", local_sip_port=5060,
        local_rtp_port=40002, supported_formats=[AudioFormat(rate, frame_ms=20) for rate in (8000, 16000)],
        peer_user_agent="Dahua UAC/1.0")
    original = dialog(sdp.RtpPcmFormat(120, "PCM", 16000, 1, 20),
                      sdp.RtpPcmFormat(96, "PCM", 16000, 1, 20))
    client.dialog = original
    retired = answer_candidate(client, original, description((96, "PCM/16000"), (0, "PCMU/8000")),
                               description((0, "PCMU/8000")))
    assert retired is not None and retired.send_format.payload_type == retired.recv_format.payload_type == 0
    client.dialog = retired
    if offerer == "local":
        changed = answer_candidate(client, retired, description((97, "L16/16000")),
                                   description((120, "L16/16000")))
    else:
        request = sip.parse_message(sip.build_request("INVITE", "sip:HA@192.0.2.1",
            [("Content-Type", "application/sdp"), ("Contact", "<sip:Door@192.0.2.2>")],
            description((120, "L16/16000")).encode()))
        changed = client._answer_remote_offer(request)
    assert changed is None
    assert client.dialog is retired and retired.send_format.encoding == "PCMU"
    restored = answer_candidate(client, retired, description((96, "PCM/16000")),
                                description((120, "PCM/16000")))
    assert restored is not None and (restored.send_format.payload_type, restored.recv_format.payload_type) == (120, 96)


def video_section(payload, codec, *, fps=10, port=42000):
    parameters = (f"a=fmtp:{payload} packetization-mode=1;profile-level-id=42c01e;level-asymmetry-allowed=1\r\n"
                  if codec == "H264" else "")
    return (f"m=video {port} RTP/AVP {payload}\r\na=rtpmap:{payload} {codec}/90000\r\n"
            f"{parameters}a=framerate:{fps}\r\na=sendrecv\r\n")


def video_client():
    formats = (sdp.RtpVideoFormat(103, profile_level_id="42c01e", max_framerate=10),
               sdp.RtpVideoFormat(104, encoding="VP8", max_framerate=10),
               sdp.RtpVideoFormat(26, encoding="JPEG", max_framerate=10))
    client = SipCallClient(local_ip="192.0.2.1", local_name="HA", local_sip_port=5060, local_rtp_port=40002,
        supported_formats=[AudioFormat(8000, frame_ms=20)], local_video_rtp_port=40004,
        video_formats=formats, generic_video_relay=True)
    return client, formats


@pytest.mark.parametrize("index,remote_payload", [(0, 120), (1, 121), (2, 26)], ids=["h264", "vp8", "jpeg"])
def test_video_answer_numbers_belong_to_their_own_receive_namespace(index, remote_payload):
    client, formats = video_client()
    offered = formats[index]
    pcmu = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    original = dialog(pcmu, pcmu)
    candidate = answer_candidate(client, original,
        description((0, "PCMU/8000"), video=video_section(offered.payload_type, offered.encoding)),
        description((0, "PCMU/8000"), video=video_section(remote_payload, offered.encoding)), video=(offered,))
    assert candidate is not None
    assert candidate.video_format.payload_type == remote_payload
    assert candidate.local_video_format.payload_type == offered.payload_type
    identity = (offered.encoding, 90000, 1)
    assert candidate.video_payloads.send == {remote_payload: identity}
    assert candidate.video_payloads.receive == {offered.payload_type: identity}
    if remote_payload != offered.payload_type:
        assert remote_payload not in candidate.video_payloads.receive


@pytest.mark.parametrize("remapped", [103, 120], ids=["local-receive-history", "peer-receive-history"])
def test_video_removal_keeps_both_histories_and_optional_remap_preserves_audio(remapped):
    client, formats = video_client()
    pcmu = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    original = dialog(pcmu, pcmu, video_format=replace(formats[0], payload_type=120), local_video_format=formats[0])
    removed = answer_candidate(client, original,
        description((0, "PCMU/8000"), video="m=video 0 RTP/AVP 103\r\n"),
        description((0, "PCMU/8000"), video="m=video 0 RTP/AVP 103\r\n"))
    assert removed is not None and removed.video_format is None
    assert not removed.video_payloads.send and not removed.video_payloads.receive
    assert removed.video_payloads.send_history[120] == removed.video_payloads.receive_history[103] == ("H264", 90000, 1)
    client.dialog = removed
    request = sip.parse_message(sip.build_request("INVITE", "sip:HA@192.0.2.1", [
        ("Content-Type", "application/sdp"), ("Contact", "<sip:Door@192.0.2.2>")],
        description((0, "PCMU/8000"), video=video_section(remapped, "VP8")).encode()))
    prepared = client._answer_remote_offer(request)
    assert prepared is not None
    candidate, answer = prepared
    assert candidate.send_format.encoding == candidate.recv_format.encoding == "PCMU"
    assert candidate.video_format is None and f"m=video 0 RTP/AVP {remapped}" in answer
    assert candidate.video_payloads.send_history == removed.video_payloads.send_history
    assert candidate.video_payloads.receive_history == removed.video_payloads.receive_history
    assert client.dialog is removed


def test_incompatible_video_answer_cannot_commit_over_retired_payload_meaning():
    client, formats = video_client()
    pcmu = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    original = dialog(pcmu, pcmu, video_format=replace(formats[0], payload_type=120), local_video_format=formats[0])
    removed = replace(original, video_format=None, local_video_format=None)
    client.dialog = removed
    assert answer_candidate(client, removed,
        description((0, "PCMU/8000"), video=video_section(104, "VP8")),
        description((0, "PCMU/8000"), video=video_section(120, "VP8")), video=(formats[1],)) is None
    assert client.dialog is removed


def test_video_rate_recommendation_does_not_change_the_payloads_codec_identity():
    client, formats = video_client()
    pcmu = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    original = dialog(pcmu, pcmu, video_format=formats[0], local_video_format=formats[0])
    candidate = answer_candidate(client, original,
        description((0, "PCMU/8000"), video=video_section(103, "H264", fps=10)),
        description((0, "PCMU/8000"), video=video_section(103, "H264", fps=15)), video=(formats[0],))
    assert candidate is not None
    assert candidate.video_payloads is original.video_payloads


async def test_remote_video_upgrade_keeps_both_receivers_telephone_event_numbers():
    """Audio accepted without video, then the answerer offers H.264 in the same dialog."""
    from custom_components.voip_stack.core.audio_format import HA_TRUNK_AUDIO_FORMATS

    opus = (98, "opus/48000/2")
    local = description(opus, (9, "G722/8000"), (101, "telephone-event/8000"),
                        (96, "telephone-event/48000"), video=(
                            "m=video 40004 RTP/AVP 26 105\r\na=rtpmap:26 JPEG/90000\r\n"
                            "a=rtpmap:105 H264/90000\r\na=fmtp:105 profile-level-id=42c01f;packetization-mode=1\r\n"))
    remote = description(opus, (9, "G722/8000"), (101, "telephone-event/48000"),
                         (97, "telephone-event/8000"), video=(
                             "m=video 0 RTP/AVP 105 116\r\na=rtpmap:105 H264/90000\r\n"
                             "a=fmtp:105 profile-level-id=42e020;packetization-mode=1\r\n"
                             "a=rtpmap:116 VP8/90000\r\na=sendrecv\r\n"))
    client = SipCallClient(local_name="Home", local_ip="192.0.2.1", local_sip_port=5060, local_rtp_port=40002,
                           local_video_rtp_port=40004, video_direction="sendrecv",
                           video_formats=tuple(sdp.offered_video_formats(local)),
                           supported_formats=list(HA_TRUNK_AUDIO_FORMATS))
    client._send_ack = lambda *a, **k: True
    client._local_sdp_body = local
    answer = sip.parse_message(sip.build_response(200, "OK", [
        ("Content-Type", "application/sdp"), ("To", "<sip:peer@192.0.2.2>;tag=peer"),
        ("Contact", "<sip:peer@192.0.2.2>")], remote.encode()))
    assert await client._commit_200_ok(answer, "peer", "192.0.2.2", 5060, "sip:peer@192.0.2.2",
                                       "sip:home@192.0.2.1", "sip:peer@192.0.2.2")
    assert client.dialog.video_format is None
    def reoffer(body):
        request = sip.parse_message(sip.build_request("INVITE", "sip:home@192.0.2.1",
            [("Content-Type", "application/sdp")], body.encode()))
        return client._answer_remote_offer(request, advertise_media=False)

    upgrade = remote.replace("m=video 0 ", "m=video 41002 ")
    result = reoffer(upgrade)
    assert result is not None
    updated, response = result
    assert updated.video_format.encoding == "H264"
    assert {(f.payload_type, f.sample_rate) for f in updated.send_dtmf_formats} == {(101, 48000), (97, 8000)}
    assert {(f.payload_type, f.sample_rate) for f in sdp.offered_dtmf_formats(response)} == {(96, 48000), (101, 8000)}
    assert updated.send_dtmf_payload_type == 101 and updated.dtmf_payload_type == 96
    assert reoffer(upgrade.replace("telephone-event/48000", "telephone-event/16000")) is None


def _video_set(h264, vp8=None, *, extra=False, direction="sendrecv"):
    video = video_section(h264, "H264")
    if vp8 is not None:
        pts = f"{h264} {vp8}" + (" 118" if extra else "")
        video = video.replace(f"RTP/AVP {h264}", "RTP/AVP " + pts)
        mappings = f"a=rtpmap:{vp8} VP8/90000\r\n"
        if extra:
            mappings += ("a=rtpmap:118 H264/90000\r\n"
                         "a=fmtp:118 packetization-mode=0;profile-level-id=42c01e\r\n")
        video = video.replace("a=framerate:", mappings + "a=framerate:")
    return description((0, "PCMU/8000"), video=video.replace("a=sendrecv", f"a={direction}"))


async def test_multiple_video_formats_follow_local_numbers_and_retire_on_reinvite():
    from custom_components.voip_stack.drivers.sip.application_source import application_source_from_dialog
    from custom_components.voip_stack.drivers.sip.bridge_contract import negotiated_video_rtp_peer
    from custom_components.voip_stack.drivers.sip.video_media_leg import VideoMediaLeg
    from custom_components.voip_stack.drivers.sip.sip_local_media import same_media_contract
    from types import SimpleNamespace

    client, formats = video_client()
    client._send_ack = lambda *a, **k: True
    client._local_sdp_body = local = _video_set(103, 104)
    remote = _video_set(120, 116, extra=True)
    answer = sip.parse_message(sip.build_response(200, "OK", [
        ("Content-Type", "application/sdp"), ("To", "<sip:peer@192.0.2.2>;tag=peer"),
        ("Contact", "<sip:peer@192.0.2.2>")], remote.encode()))
    assert await client._commit_200_ok(answer, "peer", "192.0.2.2", 5060, "sip:peer@192.0.2.2",
        "sip:home@192.0.2.1", "sip:peer@192.0.2.2")
    accepted = client.dialog
    assert accepted.video_payloads.send == {120: ("H264", 90000, 1), 116: ("VP8", 90000, 1)}
    assert accepted.video_payloads.receive == {103: ("H264", 90000, 1), 104: ("VP8", 90000, 1)}
    assert accepted.remote_video_payload_types == (120, 116, 118)
    source = application_source_from_dialog(accepted, call_id="retained", caller="peer", allow_video=True)
    for contract in (accepted, source):
        peer = negotiated_video_rtp_peer(contract)
        assert peer.send_format.payload_type == 120
        assert peer.send_formats == accepted.send_video_formats
        assert [(fmt.payload_type, fmt.encoding) for fmt in peer.send_formats] == [(120, "H264"), (116, "VP8")]
        assert peer.recv_format == accepted.recv_video_format
        assert peer.recv_formats == accepted.recv_video_formats
        assert [(fmt.payload_type, fmt.encoding) for fmt in peer.recv_formats] == [(103, "H264"), (104, "VP8")]
    active = VideoMediaLeg(SimpleNamespace(media_generation=0))
    active.accept(peer)
    narrowed = answer_candidate(client, accepted, local, _video_set(120), video=formats[:2])
    assert narrowed is not None
    assert narrowed.video_payloads.receive == {103: ("H264", 90000, 1)}
    assert narrowed.video_payloads.receive_history[104] == ("VP8", 90000, 1)
    assert narrowed.video_payloads.send == {120: ("H264", 90000, 1)}
    assert narrowed.video_payloads.send_history[116] == ("VP8", 90000, 1)
    assert answer_candidate(client, narrowed, _video_set(103), _video_set(116), video=(formats[0],)) is None
    replacement = negotiated_video_rtp_peer(narrowed)
    assert replacement.recv_formats == (replacement.recv_format,)
    assert replacement.send_formats == (replacement.send_format,)
    legacy = replace(narrowed, recv_video_formats=(), send_video_formats=())
    assert same_media_contract(narrowed, legacy)
    assert client._same_dialog_media(narrowed, legacy)
    assert not client._same_dialog_media(accepted, narrowed)
    assert active.retained_peer(replacement).receive_state is not peer.receive_state
    active.accept(replacement)
    assert active.stream.media_generation == 2
    active.accept(negotiated_video_rtp_peer(legacy))
    assert active.stream.media_generation == 2
    assert client.dialog is accepted and len(peer.recv_formats) == 2
    reassigned = replace(formats[0], payload_type=104)
    assert answer_candidate(client, narrowed, _video_set(104), _video_set(120), video=(reassigned,)) is None


async def test_listener_local_video_reoffer_limits_all_received_alternatives_and_drops_retired():
    import asyncio
    from custom_components.voip_stack.core.rtp_payload_map import PayloadConflict
    from custom_components.voip_stack.drivers.sip.bridge_contract import negotiated_video_rtp_peer
    from custom_components.voip_stack.drivers.sip.sip_server_offers import SipServerOffers
    from custom_components.voip_stack.drivers.sip.sip_server_state import SipInvite, _ActiveDialog

    pcm = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    initial = SipInvite("192.0.2.2", 5060, sip.parse_sip_uri("sip:home@192.0.2.1"), None,
        "home", "peer", "incoming", "1 INVITE", description((0, "PCMU/8000")).encode(),
        pcm, pcm, "192.0.2.2", 40000)
    offer = _video_set(103, 104, direction="recvonly")
    request = sip.parse_message(sip.build_request("INVITE", "sip:home@192.0.2.1",
        [("Content-Type", "application/sdp")], initial.remote_sdp))
    active = _ActiveDialog(request, ("192.0.2.2", 5060), "tag", 1, "UDP", invite=initial)

    async def candidate(previous, body):
        response = sip.parse_message(sip.build_response(200, "OK", [
            ("Content-Type", "application/sdp")], body.encode()))
        return await SipServerOffers()._local_offer_answer_candidate("incoming",
            active, previous, offer, response,
            current_audio_formats=(pcm,), local_video_rtp_port=40004,
            video_formats=tuple(sdp.offered_video_formats(offer)),
            deadline=asyncio.get_running_loop().time() + 2)

    original = await candidate(initial, _video_set(120, 116, extra=True))
    peer = negotiated_video_rtp_peer(original)
    assert peer.send_format.payload_type == 120
    assert [(fmt.payload_type, fmt.direction) for fmt in peer.recv_formats] == [(103, "sendonly"), (104, "sendonly")]
    assert [(fmt.payload_type, fmt.direction) for fmt in peer.send_formats] == [(120, "sendonly"), (116, "sendonly")]
    active.install_invite(original)
    withdrawn = await candidate(original, _video_set(120).replace("m=video 42000", "m=video 0"))
    assert withdrawn.recv_video_formats == () and withdrawn.recv_video_format is None
    assert withdrawn.send_video_formats == () and withdrawn.send_video_format is None
    active.install_invite(withdrawn)
    assert not active.video_payloads.receive and not active.video_payloads.send
    assert active.video_payloads.receive_history[104] == active.video_payloads.send_history[116] == ("VP8", 90000, 1)
    with pytest.raises(PayloadConflict):
        await candidate(withdrawn, _video_set(116))
    assert active.invite is withdrawn


@pytest.mark.parametrize("selection", [(0,), (1,), (1, 0)])
def test_listener_uses_only_the_formats_published_in_its_actual_answer(selection):
    from custom_components.voip_stack.drivers.sip.bridge_contract import negotiated_video_rtp_peer
    from custom_components.voip_stack.drivers.sip.sip_server_state import SipInvite, answered_media_contract, _PendingInvite
    from custom_components.voip_stack.drivers.sip.sip_server_invite import SipIncomingInvites

    pcm = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    offer = _video_set(103, 104)
    primary = sdp.negotiate_video_offer_directional(offer)
    assert primary is not None
    proposal = SipInvite("192.0.2.2", 5060, sip.parse_sip_uri("sip:home@192.0.2.1"), None,
        "home", "peer", "incoming", "1 INVITE", offer.encode(), pcm, pcm, "192.0.2.2", 40000,
        video_format=primary.send, local_video_format=primary.recv, video_answer_format=primary.answer_format,
        video_offer_alternatives=primary.offer_alternatives)
    assert not proposal.send_video_formats and not proposal.recv_video_formats
    pairs = (primary, *primary.offer_alternatives)
    chosen = [pairs[i].answer_format for i in selection]
    answer = sdp.build_answer_directional("192.0.2.1", "192.0.2.1", 41000, pcm, pcm,
        remote_sdp=offer, video_port=41002, video_format=chosen[0], video_alternatives=tuple(chosen[1:]))
    accepted = answered_media_contract(proposal, answer)
    assert not accepted.video_offer_alternatives
    peer = negotiated_video_rtp_peer(accepted)
    expected = [fmt.payload_type for fmt in chosen]
    assert [fmt.payload_type for fmt in peer.send_formats or (peer.send_format,)] == expected
    assert [fmt.payload_type for fmt in peer.recv_formats or (peer.recv_format,)] == expected
    assert accepted == answered_media_contract(accepted, answer)
    request = sip.parse_message(sip.build_request("INVITE", "sip:home@192.0.2.1",
        [("Content-Type", "application/sdp"), ("Call-ID", proposal.call_id)], proposal.remote_sdp))
    pending = _PendingInvite(request, ("192.0.2.2", 5060), "tag", "UDP", identity=proposal)
    assert SipIncomingInvites()._stage_answer_contract(pending, answer, proposal)
    assert pending.media_contract == accepted
    with pytest.raises(sdp.SdpError):
        answered_media_contract(proposal, answer.replace("VP8/90000", "H265/90000").replace("H264/90000", "H265/90000"))
