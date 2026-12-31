"""Whole-message INVITE budgets preserve SIP identity and SDP media contracts."""

import hashlib
import re

import pytest

from .voip_phase1_support import sip, sip_auth, sip_client
from custom_components.voip_stack.core.sdp_parser import parse_media_sections, section_rtpmap
from custom_components.voip_stack.core.sip_invite_size import (
    DigestBudget,
    InviteSizeError,
    InviteSizePolicy,
    choose_invite_transport,
    compact_invite,
    normalized_invite_size_config,
)
from custom_components.voip_stack.drivers.sip.sip_invite_exchange import InviteExchange


MINIMAL_SDP = (
    "v=0\r\no=- 99 4 IN IP4 192.0.2.10\r\ns=-\r\n"
    "c=IN IP4 192.0.2.10\r\nt=0 0\r\n"
    "m=audio 40000 RTP/AVP 9\r\na=rtpmap:9 G722/8000\r\na=ptime:20\r\n"
).encode()
MULTIMEDIA_SDP = (
    "v=0\r\no=- 99 4 IN IP4 192.0.2.10\r\n"
    "s=Reception voice and optional remote camera session\r\nt=0 0\r\n"
    "a=sendrecv\r\n"
    "m=audio 40000 RTP/AVP 0 8 9 111 112 101 110\r\n"
    "c=IN IP4 198.51.100.10\r\n"
    "a=rtcp:40001 IN IP4 198.51.100.10\r\n"
    "a=rtpmap:0 PCMU/8000\r\na=rtpmap:8 PCMA/8000/1\r\n"
    "a=rtpmap:9 G722/8000\r\na=rtpmap:111 opus/48000/2\r\n"
    "a=fmtp:111 minptime=10;useinbandfec=1\r\n"
    "a=rtpmap:112 L16/48000/1\r\n"
    "a=rtpmap:101 telephone-event/8000\r\na=fmtp:101 0-16\r\n"
    "a=rtpmap:110 telephone-event/48000\r\na=fmtp:110 0-16\r\n"
    "a=ptime:10\r\na=maxptime:20\r\na=sendrecv\r\n"
    "m=video 40002 RTP/AVP 96 26\r\nc=IN IP4 198.51.100.10\r\n"
    "a=rtcp:40003 IN IP4 198.51.100.10\r\n"
    "a=rtpmap:96 H264/90000\r\n"
    "a=fmtp:96 packetization-mode=1;profile-level-id=42e01f\r\n"
    "a=rtcp-fb:96 nack pli\r\na=rtpmap:26 JPEG/90000\r\na=recvonly\r\n"
).encode()


def _request(body=MINIMAL_SDP, *, authorization=(), cseq=1, icon="", transport="UDP", answer="", alert="",
             caller_image_header=""):
    return InviteExchange.compose_request(
        request_uri="sip:003901234567@provider.example.org;user=phone",
        route_set=("<sip:proxy.example.org:5060;lr>",),
        local_uri="sip:line@provider.example.org",
        remote_uri="sip:003901234567@provider.example.org;user=phone",
        dialog=sip.SipDialogIds(
            call_id="budget-call@192.0.2.10", local_tag="budget-tag",
            branch="z9hG4bK-budget", cseq=cseq,
        ),
        contact_uri="sip:line@192.0.2.10:5060;transport=udp;ob",
        body=body, transport=transport, via_sent_by=("192.0.2.10", 5060),
        caller_icon=icon, caller_image_header=caller_image_header, answer_mode=answer, alert_info=alert,
        local_name='Reception "North"', target_display_name="External number",
        authorization_headers=authorization,
    )


def _with_size(request, size):
    """Use a legal opaque extension header to place a complete message exactly."""
    message = sip.parse_message(request)
    headers = [*message.headers, ("X-Interop-Note", "")]
    empty = sip.build_request("INVITE", message.uri, headers, message.body)
    assert len(empty) <= size
    headers[-1] = ("X-Interop-Note", "x" * (size - len(empty)))
    result = sip.build_request("INVITE", message.uri, headers, message.body)
    assert len(result) == size
    return result


def _media_contract(body):
    """Resolve inherited defaults before comparing the two wire descriptions."""
    _connection, _direction, sections = parse_media_sections(body)
    return [(
        section["media"], section["port"], section["transport"],
        section["connection_ip"], section["direction"], section["formats"],
        [section_rtpmap(section, int(payload)) for payload in section["formats"]],
        section["fmtp"], section["rtcp_feedback"], section["rtcp_bandwidth"],
        section["rtcp_port"] or section["port"] + 1,
        section["rtcp_address"] or section["connection_ip"],
        section["rtcp_mux"], section["rtcp_mux_only"], section["image_attributes"],
    ) for section in sections]


@pytest.mark.parametrize("size", [1299, 1300])
def test_compaction_starts_at_1300_and_stops_after_the_first_sufficient_stage(size):
    raw = _with_size(_request(), size)
    compacted = compact_invite(raw)
    if size == 1299:
        assert compacted.request == raw
        assert compacted.stages == ()
    else:
        assert len(compacted.request) < 1300
        assert compacted.stages == ("token_whitespace",)
        assert b"Content-Length:" in compacted.request
        assert compacted.body == MINIMAL_SDP


@pytest.mark.parametrize("size", [1299, 1300, 1469, 1470, 1619, 2190, 65507])
def test_pinned_udp_can_send_a_complete_invite_that_needs_ip_fragmentation(size):
    raw = _with_size(_request(), size)
    assert choose_invite_transport(raw, policy=InviteSizePolicy(), transport="UDP", flow_bound=True) == "UDP"


def test_request_larger_than_one_udp_datagram_still_needs_a_reliable_transport():
    raw = _with_size(_request(), 65508)
    policy = InviteSizePolicy(allow_large_tcp=True)
    assert choose_invite_transport(raw, policy=policy, transport="UDP") == "TCP"
    with pytest.raises(InviteSizeError, match="datagram"):
        choose_invite_transport(raw, policy=policy, transport="UDP", flow_bound=True)


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("permission", [False, True])
def test_tcp_requires_permission_and_cannot_replace_a_binding_flow(bound, permission):
    raw = _with_size(_request(), 1470)
    policy = InviteSizePolicy(allow_large_tcp=permission)
    if permission and not bound:
        assert choose_invite_transport(raw, policy=policy, transport="UDP") == "TCP"
    else:
        assert choose_invite_transport(raw, policy=policy, transport="UDP", flow_bound=bound) == "UDP"
    assert choose_invite_transport(raw, policy=policy, transport="TCP", flow_bound=bound) == "TCP"
    assert choose_invite_transport(raw, policy=policy, transport="TLS", flow_bound=bound) == "TLS"


@pytest.mark.parametrize("ip_headers,maximum", [(20, 1172), (40, 1152), (28, 1164)])
def test_known_path_mtu_subtracts_the_actual_ip_and_udp_headers(ip_headers, maximum):
    policy = InviteSizePolicy(path_mtu=1200, ip_header_bytes=ip_headers)
    assert policy.compact_at == maximum + 1
    assert choose_invite_transport(_with_size(_request(), maximum), policy=policy, transport="UDP", flow_bound=True) == "UDP"
    assert choose_invite_transport(_with_size(_request(), maximum + 1), policy=policy, transport="UDP", flow_bound=True) == "UDP"
    assert compact_invite(_with_size(_request(), maximum + 1), policy=policy).stages


@pytest.mark.parametrize(("params", "compacted_params"), [
    ("stereo=0;sprop-stereo=0;maxaveragebitrate=28000", "maxaveragebitrate=28000"),
    ("stereo=1;sprop-stereo=0;useinbandfec=1", "stereo=1;useinbandfec=1"),
    ("stereo=0;sprop-stereo=0", None),
    ("stereo=1;stereo=0", "stereo=1;stereo=0"),
])
def test_large_invite_omits_only_unambiguous_opus_mono_defaults(params, compacted_params):
    opus = f"a=fmtp:111 {params}\r\n".encode()
    video = b"a=fmtp:96 stereo=0;profile-level-id=42e01f\r\n"
    body = MULTIMEDIA_SDP.replace(b"a=fmtp:111 minptime=10;useinbandfec=1\r\n", opus)
    body = body.replace(b"a=fmtp:96 packetization-mode=1;profile-level-id=42e01f\r\n", video)
    result = compact_invite(_with_size(_request(body), 2500))
    expected = [] if compacted_params is None else [f"a=fmtp:111 {compacted_params}".encode()]
    assert [line for line in result.body.splitlines() if line.startswith(b"a=fmtp:111 ")] == expected
    assert video in result.body
    assert b"a=rtpmap:9 G722/8000\r\n" in result.body


def test_all_compaction_stages_preserve_identity_nat_codec_order_and_recvonly_video():
    raw = _with_size(_request(MULTIMEDIA_SDP), 2600)
    compacted = compact_invite(raw)
    assert compacted.stages == (
        "token_whitespace", "sdp_session_name", "sdp_connection", "sdp_rtcp",
        "sdp_direction", "compact_headers", "static_rtpmap",
    )
    before, after = sip.parse_message(raw), sip.parse_message(compacted.request)
    assert after.uri == before.uri
    for header in ("Via", "From", "To", "Call-ID", "CSeq", "Route", "Contact", "Max-Forwards", "X-Interop-Note"):
        assert after.header_values(header) == before.header_values(header)
    assert _media_contract(after.body) == _media_contract(before.body)
    assert b"s=-\r\n" in after.body
    assert after.body.count(b"c=IN IP4 198.51.100.10\r\n") == 1
    assert b"a=rtcp:" not in after.body
    assert b"a=sendrecv" not in after.body
    assert b"a=recvonly\r\n" in after.body
    assert b"a=rtpmap:0 " not in after.body and b"a=rtpmap:8 " not in after.body
    assert b"a=rtpmap:9 G722/8000\r\n" in after.body
    assert b"a=ptime:10\r\na=maxptime:20\r\n" in after.body
    assert b"v: SIP/2.0/UDP " in compacted.request
    assert after.header("Content-Length") == str(len(after.body))
    assert compact_invite(compacted.request).request == compacted.request


@pytest.mark.parametrize("replacement", [
    b"a=rtcp:41001 IN IP4 198.51.100.10",
    b"a=rtcp:40001 IN IP4 203.0.113.20",
])
def test_nat_rtcp_override_is_not_mistaken_for_the_implicit_endpoint(replacement):
    body = MULTIMEDIA_SDP.replace(b"a=rtcp:40001 IN IP4 198.51.100.10", replacement)
    result = compact_invite(_with_size(_request(body), 2600))
    assert replacement + b"\r\n" in result.body
    assert _media_contract(result.body) == _media_contract(body)


def test_distinct_media_addresses_and_session_recvonly_override_survive():
    body = MULTIMEDIA_SDP.replace(b"a=sendrecv\r\nm=audio", b"a=recvonly\r\nm=audio")
    body = body.replace(b"m=video 40002 RTP/AVP 96 26\r\nc=IN IP4 198.51.100.10", b"m=video 40002 RTP/AVP 96 26\r\nc=IN IP4 203.0.113.20")
    result = compact_invite(_with_size(_request(body), 2600))
    connections = [line for line in result.body.splitlines() if line.startswith(b"c=")]
    assert connections == [b"c=IN IP4 198.51.100.10", b"c=IN IP4 203.0.113.20"]
    assert b"a=sendrecv\r\n" in result.body
    assert _media_contract(result.body) == _media_contract(body)


@pytest.mark.parametrize("mapping", [b"PCMU/16000", b"PCMU/8000/2", b"PCMA/8000"])
def test_static_payload_rtpmap_is_removed_only_for_the_exact_default(mapping):
    body = MULTIMEDIA_SDP.replace(b"a=rtpmap:0 PCMU/8000", b"a=rtpmap:0 " + mapping)
    result = compact_invite(_with_size(_request(body), 2600))
    assert b"a=rtpmap:0 " + mapping + b"\r\n" in result.body


def test_audio_only_delayed_offer_and_opaque_body_do_not_acquire_video():
    for body in (MINIMAL_SDP, b"", b"opaque body without SDP semantics"):
        result = compact_invite(_with_size(_request(body), 2000))
        assert b"m=video" not in result.body
        assert result.body == body


@pytest.mark.parametrize("status,header", [(401, "Authorization"), (407, "Proxy-Authorization")])
@pytest.mark.parametrize("qop", ["auth", "auth-int"])
def test_digest_challenge_is_signed_again_on_the_final_compacted_body(status, header, qop):
    initial = sip.parse_message(_request(MULTIMEDIA_SDP))
    challenge = f'Digest realm="provider.example.org", nonce="independent-nonce", opaque="route-token", algorithm=MD5, qop="{qop}"'
    response = sip.build_uas_response(initial, status, "Unauthorized" if status == 401 else "Proxy Authentication Required")
    response_message = sip.parse_message(response)
    challenge_name = "WWW-Authenticate" if status == 401 else "Proxy-Authenticate"
    response = sip.build_response(status, response_message.reason, [*response_message.headers, (challenge_name, challenge)])
    body = initial.body
    for _attempt in range(8):
        authorization = sip_auth.build_digest_authorization(
            challenge_header=sip.parse_message(response).header(challenge_name),
            username="line", password="fixture-only", method="INVITE", uri=initial.uri,
            nonce_count=1, cnonce="fixed-client-nonce", body=body,
        )
        raw = _with_size(_request(body, authorization=((header, authorization),), cseq=2), 2800)
        result = compact_invite(raw)
        if result.body == body:
            break
        body = result.body
    else:
        pytest.fail("INVITE body compaction did not converge")
    final = sip.parse_message(result.request)
    values = dict((key, value.strip('"')) for key, value in re.findall(r'(\w+)=("[^"]*"|[^, ]+)', final.header(header)))
    def md5(value):
        return hashlib.md5(value if isinstance(value, bytes) else value.encode()).hexdigest()

    a2 = "INVITE:" + final.uri + (":" + md5(final.body) if qop == "auth-int" else "")
    expected = md5(f'{md5("line:provider.example.org:fixture-only")}:independent-nonce:00000001:fixed-client-nonce:{qop}:{md5(a2)}')
    assert values["response"] == expected
    assert values["nc"] == "00000001"
    assert final.body != initial.body
    assert final.header("Content-Length") == str(len(final.body))
    assert _media_contract(final.body) == _media_contract(initial.body)
    for identity in ("From", "To", "Call-ID", "Contact", "Route"):
        assert final.header_values(identity) == initial.header_values(identity)


@pytest.mark.parametrize("values", [
    {"trunk_path_mtu": 575}, {"trunk_path_mtu": 65536},
    {"trunk_path_mtu": True}, {"trunk_path_mtu": 1200.5},
    {"trunk_allow_large_invite_tcp": "false"},
])
def test_invalid_size_configuration_is_rejected_before_transport_use(values):
    with pytest.raises(ValueError):
        normalized_invite_size_config(values)


def test_legacy_defaults_and_large_pmtu_keep_the_compaction_target():
    assert normalized_invite_size_config({}) == {"trunk_allow_large_invite_tcp": False, "trunk_path_mtu": 0}
    assert InviteSizePolicy(path_mtu=0) == InviteSizePolicy(path_mtu=None)
    assert InviteSizePolicy(path_mtu=65535).compact_at == 1300


def test_known_smaller_path_reliable_margin_only_applies_to_a_permitted_unbound_flow():
    policy = InviteSizePolicy(allow_large_tcp=True, path_mtu=1400)
    raw = _with_size(_request(), 1200)
    assert compact_invite(raw, policy=policy).request == raw
    assert choose_invite_transport(raw, policy=policy, transport="UDP") == "TCP"
    assert choose_invite_transport(raw, policy=policy, transport="UDP", flow_bound=True) == "UDP"


def test_digest_projection_counts_bytes_without_retaining_registration_data():
    assert DigestBudget.from_registration({}, "sip:example.org") is None
    headers = {"Authorization": 'Digest username="café", uri="sip:example.org", nonce="private"'}
    budget = DigestBudget.from_registration(headers, "sip:example.org")
    assert budget is not None
    expected = 'Proxy-Authorization: Digest username="café", uri="sip:office@example.org", nonce="private"\r\n'
    assert budget.for_invite("sip:office@example.org") == len(expected.encode())
    assert "private" not in repr(budget)


@pytest.mark.parametrize("mtu, threshold", [(0, 1300), (1492, 1292)])
def test_retry_projection_preserves_udp_if_equivalent_compaction_fits(mtu, threshold):
    raw = _with_size(_request(), 1150)
    policy = InviteSizePolicy(allow_large_tcp=True, path_mtu=mtu)
    smallest = compact_invite(raw, policy=policy, reserved_bytes=threshold)
    assert len(smallest.request) < len(raw)
    assert _media_contract(smallest.body) == _media_contract(MINIMAL_SDP)
    margin = threshold - len(smallest.request)
    assert choose_invite_transport(raw, policy=policy, transport="UDP", reserved_bytes=margin - 1) == "UDP"
    assert choose_invite_transport(raw, policy=policy, transport="UDP", reserved_bytes=margin) == "TCP"
    assert choose_invite_transport(raw, policy=policy, transport="UDP", reserved_bytes=margin, flow_bound=True) == "UDP"
    assert choose_invite_transport(raw, policy=InviteSizePolicy(), transport="UDP", reserved_bytes=1300) == "UDP"


@pytest.mark.parametrize("options,field", [({}, "Call-Info"), ({"caller_image_header": "X-Picture"}, "X-Picture")])
def test_invite_client_selects_one_caller_image_header(options, field):
    url = "https://ha.example.org/api/voip_stack/contact_photo/one/photo.jpg"
    client = sip_client.SipCallClient(local_ip="192.0.2.10", local_name="Reception",
        local_sip_port=5060, local_rtp_port=40000, caller_icon=url, **options)
    client._pending_request_uri = client._pending_remote_uri = "sip:desk@192.0.2.11"
    client._pending_contact_uri = client._pending_local_uri = "sip:reception@192.0.2.10"
    client._pending_invite_body = MINIMAL_SDP
    raw = client._build_pending_invite()
    expected = url if field == "X-Picture" else f"<{url}>;purpose=icon"
    assert sip.parse_message(raw).header(field) == expected
    assert raw.count(url.encode()) == 1
    assert raw.endswith(MINIMAL_SDP)


def test_registered_icon_preserves_automatic_answer_and_complete_media_offer():
    url = "https://ha.example.org/api/voip_stack/contact_photo/one/photo.jpg"
    plain = _request(answer="Auto")
    with_icon = _request(answer="Auto", icon=url)
    header = f"Call-Info: <{url}>;purpose=icon\r\n".encode()
    assert header in with_icon and with_icon.replace(header, b"") == plain
    assert b";answer-after=0" in with_icon
    # Extra call information cannot change codec order or force a TCP retry.
    full = MULTIMEDIA_SDP + b"a=x-description:" + b"A" * 140 + b"\r\n"
    assert _request(body=full, icon=url) == _request(body=full)
    assert header in _request(body=full, icon=url, transport="TCP")
    assert _request(icon=url + "\r\nX-Header: extra") == _request()


def test_registered_portrait_fits_udp_after_equivalent_audio_video_compaction():
    icon = "http://pbx.example:8123/api/voip_stack/contact_photo/" + "A" * 43 + "/" + "f" * 40 + ".jpg"
    original = _request(body=MULTIMEDIA_SDP)
    decorated = _request(body=MULTIMEDIA_SDP, icon=icon)
    assert len(decorated) <= 1300
    sent = sip.parse_message(decorated)
    assert sent.header("Call-Info") == f"<{icon}>;purpose=icon"
    assert _media_contract(sent.body) == _media_contract(MULTIMEDIA_SDP)
    for header in ("From", "To", "Contact", "Via", "Call-ID", "CSeq"):
        assert sent.header(header) == sip.parse_message(original).header(header)


def test_local_alert_is_optional_and_never_changes_auto_answer_or_udp_budget():
    line = b"Alert-Info: <http://127.0.0.1>;info=front_desk-7\r\n"
    decorated = _request(alert="front_desk-7")
    assert line in decorated and decorated.replace(line, b"") == _request()
    assert _request(answer="Auto", alert="front_desk-7") == _request(answer="Auto")
    multimedia = _request(body=MULTIMEDIA_SDP, alert="front_desk-7")
    assert len(multimedia) <= 1300 and line in multimedia
    assert _media_contract(sip.parse_message(multimedia).body) == _media_contract(MULTIMEDIA_SDP)
    large = MULTIMEDIA_SDP + b"a=x-description:" + b"A" * 250 + b"\r\n"
    assert _request(body=large, alert="front_desk-7") == _request(body=large)
    assert line in _request(body=large, transport="TCP", alert="front_desk-7")
    for key in ("alert-autoanswer", "https://example.test/tone", "bad\r\nX-Header: extra"):
        with pytest.raises(ValueError, match="invalid_alert_info"):
            _request(alert=key)


def test_caller_image_keeps_autoanswer_and_rejects_unsafe_or_oversized_hints():
    url = "https://ha.example.org/photo.jpg"
    image = f"X-Picture: {url}\r\n".encode()
    decorated = _request(answer="Auto", icon=url, caller_image_header="X-Picture")
    assert image in decorated and decorated.replace(image, b"") == _request(answer="Auto")
    assert b";answer-after=0" in decorated and b";purpose=icon" not in decorated
    for invalid in ("", "file:///image", url + "\r\nX-Fake: extra", url + " ", url + ">", url + "è", url + "a" * 512):
        assert _request(icon=invalid, caller_image_header="X-Picture") == _request()
    full = MULTIMEDIA_SDP + b"a=x-description:" + b"A" * 250 + b"\r\n"
    assert _request(body=full, icon=url, caller_image_header="X-Picture") == _request(body=full)
    assert image in _request(body=full, icon=url, transport="TCP", caller_image_header="X-Picture")
    auth = (("Authorization", "Digest " + "x" * 200),)
    signed = _request(body=MULTIMEDIA_SDP, icon=url, caller_image_header="X-Picture", authorization=auth)
    assert signed.endswith(MULTIMEDIA_SDP) and image not in signed
