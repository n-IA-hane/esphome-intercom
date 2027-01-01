#!/usr/bin/env python3
"""SDP and PCM offer-answer contracts."""

from __future__ import annotations

from tests import media_negotiation_inputs as media_inputs

from custom_components.voip_stack.core.media.capability import AnswerOrder, DirectionalAudioPreference, MediaCompatibility

import numpy as np

from .voip_phase1_support import (
    _load_intercom_module,
    asyncio,
    audio_format,
    audio_pcm,
    codec_capabilities,
    sdp,
    sip,
    sip_client,
    sip_listener,
    unittest,
)
from custom_components.voip_stack.pbx.plan.peer_media_profile import legacy_pcm_compatibility


class SdpPcmProfileTest(unittest.TestCase):
    def test_standard_rtp_audio_capability_parser(self) -> None:
        opus = sdp.parse_rtp_audio_capability("opus/48000/2/20", 106)
        self.assertEqual(opus, sdp.RtpPcmFormat(106, "OPUS", 48000, 2, 20))
        self.assertEqual(opus.audio_format.wire_token(), "48000:s16le:1:20")
        with self.assertRaises(sdp.SdpError):
            sdp.parse_rtp_audio_capability("opus/16000/1/20")

    def test_known_video_target_gets_narrow_codec_offer(self) -> None:
        jpeg = sdp.video_offer_formats_for_target_codec("jpeg")
        h264 = sdp.video_offer_formats_for_target_codec("h264")

        self.assertEqual(len(jpeg), 1)
        self.assertEqual(jpeg[0].encoding, "JPEG")
        self.assertEqual(len(h264), 1)
        self.assertEqual(h264[0].encoding, "H264")
        self.assertTrue(h264[0].profile_level_id.lower().startswith("42c0"))

    def test_unknown_video_target_preserves_complete_offer(self) -> None:
        self.assertEqual(
            sdp.video_offer_formats_for_target_codec(""),
            sdp.DEFAULT_VIDEO_FORMATS,
        )

    def test_explicit_rtp_formats_preserve_numbers_with_standard_alternatives(self) -> None:
        wide = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10)
        narrow = sdp.RtpPcmFormat(97, "L16", 16000, 1, 10)
        local = [wide.audio_format, narrow.audio_format]
        offer = media_inputs.build_offer_directional("192.0.2.1", "192.0.2.1", 40000,
            local, local, audio_rtp_formats=(narrow, wide))
        self.assertIn("m=audio 40000 RTP/AVP 97 96", offer)
        self.assertNotIn("a=x-", offer)
        self.assertEqual([item.sample_rate for item in sdp.offered_pcm_formats(offer)], [16000, 48000])

    def test_explicit_offer_advertises_one_payload_per_rtp_encoding(self) -> None:
        opus_20 = sdp.RtpPcmFormat(98, "OPUS", 48000, 2, 20)
        opus_10 = sdp.RtpPcmFormat(96, "OPUS", 48000, 2, 10)
        pcm_10 = sdp.RtpPcmFormat(97, "L16", 16000, 1, 10)

        offer = media_inputs.build_offer_directional(
            "192.0.2.1",
            "192.0.2.1",
            40000,
            [opus_20.audio_format, opus_10.audio_format, pcm_10.audio_format],
            [opus_20.audio_format, opus_10.audio_format, pcm_10.audio_format],
            send_rtp_formats=(opus_20, opus_10, pcm_10),
            recv_rtp_formats=(opus_20, opus_10, pcm_10),
        )

        self.assertEqual(offer.count(" opus/48000/2\r\n"), 1)
        # Every advertised mapping accepts the same media-level receiver preference.
        self.assertIn("a=ptime:10\r\n", offer)
        self.assertIn(" L16/16000/1\r\n", offer)
        self.assertEqual([(fmt.payload_type,fmt.encoding) for fmt in sdp.offered_pcm_formats(offer)],
                         [(98,"OPUS"),(97,"L16")])

    def test_opus_answers_use_the_registered_spelling_without_remapping_payloads(self):
        # The SIP stack can accept a case-insensitive name while its audio
        # backend uses a case-sensitive codec lookup. Exercise both spellings.
        for pt, name in ((98, "OPUS"), (111, "opus"), (107, "OpUs")):
            with self.subTest(payload=pt, name=name):
                remote = (
                    "v=0\r\no=- 1 1 IN IP4 192.0.2.2\r\ns=Phone\r\nc=IN IP4 192.0.2.2\r\nt=0 0\r\n"
                    f"m=audio 11852 RTP/AVP {pt}\r\na=rtpmap:{pt} {name}/48000/2\r\n"
                    "a=ptime:20\r\na=sendrecv\r\n"
                )
                (opus,) = sdp.offered_pcm_formats(remote)
                self.assertEqual(opus.encoding, "OPUS")
                answer = sdp.build_answer_directional("192.0.2.1", "192.0.2.1", 40000,
                    opus, opus, remote_sdp=remote)
                self.assertIn(f"a=rtpmap:{pt} opus/48000/2\r\n", answer)
                self.assertIn("a=ptime:20\r\n", answer)
                self.assertIn(f"a=fmtp:{pt} ", answer)

    def test_video_offer_has_one_mapping_per_payload_type(self) -> None:
        local = [audio_format.AudioFormat(16000, "s16le", 1, 20)]
        offer = media_inputs.build_offer_directional(
            "192.0.2.20",
            "192.0.2.20",
            40000,
            local,
            local,
            video_port=40002,
            video_formats=(
                sdp.RtpVideoFormat(
                    payload_type=103,
                    encoding="H264",
                    fmtp="profile-level-id=42c00c;packetization-mode=1",
                ),
                sdp.RtpVideoFormat(
                    payload_type=103,
                    encoding="H264",
                    fmtp="profile-level-id=42c01f;packetization-mode=1",
                ),
            ),
        )

        self.assertIn("m=video 40002 RTP/AVP 103\r\n", offer)
        self.assertEqual(offer.count("a=rtpmap:103 H264/90000\r\n"), 1)
        self.assertEqual(offer.count("a=fmtp:103 "), 1)

    def test_ipv6_offer_and_answer_preserve_address_family(self) -> None:
        local = [audio_format.AudioFormat(16000, "s16le", 1, 20)]
        offer = media_inputs.build_offer_directional(
            "2001:db8::10",
            "2001:db8::10",
            40000,
            local,
            local,
        )
        selected = media_inputs.negotiate_directional(offer, local, local)

        self.assertIn("o=- 0 0 IN IP6 2001:db8::10", offer)
        self.assertIn("c=IN IP6 2001:db8::10", offer)
        self.assertEqual(sdp.parse_sdp(offer)["connection_ip"], "2001:db8::10")
        self.assertIsNotNone(selected)
        assert selected is not None
        answer = sdp.build_answer_directional(
            "2001:db8::20",
            "2001:db8::20",
            41000,
            selected.send,
            selected.recv,
            remote_sdp=offer,
        )
        self.assertIn("o=- 0 0 IN IP6 2001:db8::20", answer)
        self.assertIn("c=IN IP6 2001:db8::20", answer)

    def test_dahua_pcm_is_profile_gated_and_preserves_little_endian_samples(
        self,
    ) -> None:
        offer = (
            "v=0\r\n"
            "o=- 0 0 IN IP4 192.0.2.10\r\n"
            "s=Dahua\r\n"
            "c=IN IP4 192.0.2.10\r\n"
            "t=0 0\r\n"
            "m=audio 20000 RTP/AVP 97 0\r\n"
            "a=rtpmap:97 PCM/16000\r\n"
            "a=rtpmap:0 PCMU/8000\r\n"
            "a=ptime:20\r\n"
            "a=sendrecv\r\n"
        )
        local = [audio_format.AudioFormat(16000, "s16le", 1, 20)]

        self.assertIsNone(media_inputs.negotiate_directional(offer, local, local))
        selected = media_inputs.negotiate_directional(
            offer,
            local,
            local,
            compatibility=legacy_pcm_compatibility(True),
        )

        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected.send.encoding, "PCM")
        self.assertEqual(selected.send.audio_format, local[0])
        samples = b"\xf7\xff\x0c\x00\x0e\x00\xf3\xff"
        self.assertEqual(sip_client.pcm_to_rtp_payload(samples, selected.send), samples)
        self.assertEqual(sip_client.rtp_payload_to_pcm(samples, selected.recv), samples)

    def test_dahua_pcm_offer_is_explicit_and_does_not_replace_standard_l16(
        self,
    ) -> None:
        local = [audio_format.AudioFormat(16000, "s16le", 1, 20)]

        standard = media_inputs.build_offer_directional(
            "192.0.2.20",
            "192.0.2.20",
            40000,
            local,
            local,
        )
        dahua = media_inputs.build_offer_directional(
            "192.0.2.20",
            "192.0.2.20",
            40000,
            local,
            local,
            compatibility=legacy_pcm_compatibility(True),
        )

        self.assertNotIn(" PCM/16000", standard)
        self.assertIn(" L16/16000/1", standard)
        self.assertIn(" PCM/16000/1", dahua)
        self.assertIn(" L16/16000/1", dahua)
        self.assertEqual(
            [
                item.encoding
                for item in sdp.offered_pcm_formats(
                    dahua,
                    optional_mappings=legacy_pcm_compatibility(True).optional_mappings,
                )
            ],
            ["PCM", "L16"],
        )

    def test_reoffer_preserves_negotiated_wire_codec_and_payload(self) -> None:
        pcma = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)

        offer = media_inputs.build_offer_directional(
            "192.0.2.20",
            "192.0.2.20",
            40000,
            [pcma.audio_format],
            [pcma.audio_format],
            audio_rtp_formats=(pcma,),
        )

        # P2 uses 101 for the free 8 kHz event mapping; CC-4 keeps PCMA's 8 kHz clock.
        self.assertIn("m=audio 40000 RTP/AVP 8 101", offer)
        self.assertIn("a=rtpmap:8 PCMA/8000/1", offer)
        self.assertIn("a=rtpmap:101 telephone-event/8000\r\n", offer)
        self.assertIn("a=fmtp:101 0-15\r\n", offer)
        self.assertNotIn("L16/8000", offer)

    def test_dahua_pcm_rejects_wrong_rate_channels_and_static_payload(self) -> None:
        template = (
            "v=0\r\n"
            "c=IN IP4 192.0.2.10\r\n"
            "t=0 0\r\n"
            "m=audio 20000 RTP/AVP {payload}\r\n"
            "a=rtpmap:{payload} PCM/{rate}/{channels}\r\n"
            "a=ptime:20\r\n"
        )
        for payload, rate, channels in (
            (97, 8000, 1),
            (97, 16000, 2),
            (0, 16000, 1),
        ):
            with self.subTest(payload=payload, rate=rate, channels=channels):
                self.assertEqual(
                    sdp.offered_pcm_formats(
                        template.format(
                            payload=payload,
                            rate=rate,
                            channels=channels,
                        ),
                        optional_mappings=legacy_pcm_compatibility(True).optional_mappings,
                    ),
                    [],
                )

    def test_dahua_user_agent_detection_is_narrow(self) -> None:
        self.assertTrue(
            codec_capabilities.supports_dahua_pcm("Dahua UAC/3.0")
        )
        self.assertTrue(
            codec_capabilities.supports_dahua_pcm("  dahua uac/4.1 ")
        )
        self.assertFalse(codec_capabilities.supports_dahua_pcm("baresip v4.6.0"))
        self.assertFalse(codec_capabilities.supports_dahua_pcm("Dahua Camera/1.0"))

    def test_listener_accepts_dahua_pcm_only_for_the_dahua_uac_profile(self) -> None:
        local = audio_format.AudioFormat(16000, "s16le", 1, 20)
        body = (
            "v=0\r\n"
            "o=- 0 0 IN IP4 192.0.2.85\r\n"
            "s=Dahua\r\n"
            "c=IN IP4 192.0.2.85\r\n"
            "t=0 0\r\n"
            "m=audio 20000 RTP/AVP 97\r\n"
            "a=rtpmap:97 PCM/16000\r\n"
            "a=ptime:20\r\n"
            "a=sendrecv\r\n"
        ).encode()

        def request(user_agent: str) -> sip.SipMessage:
            return sip.parse_message(
                sip.build_request(
                    "INVITE",
                    "sip:HA@192.0.2.10",
                    [
                        ("Via", "SIP/2.0/UDP 192.0.2.85:5060;branch=z9hG4bKdahua"),
                        ("From", "<sip:100@VDP>;tag=dahua"),
                        ("To", "<sip:HA@192.0.2.10>"),
                        ("Call-ID", f"dahua-{user_agent}"),
                        ("CSeq", "1 INVITE"),
                        ("Contact", "<sip:100@192.0.2.85:5060>"),
                        ("User-Agent", user_agent),
                        ("Content-Type", "application/sdp"),
                    ],
                    body,
                )
            )

        async def on_invite(_invite):
            return sip_listener.SipInviteResult(486, "Busy Here")

        endpoint = sip_listener.SipUdpEndpoint(
            local_ip="192.0.2.10",
            local_sip_port=5060,
            local_rtp_port=40000,
            supported_formats=[local],
            on_invite=on_invite,
        )

        accepted = endpoint._parse_invite(
            request("Dahua UAC/3.0"),
            ("192.0.2.85", 5060),
        )
        rejected = endpoint._parse_invite(
            request("Generic SIP Phone/1.0"),
            ("192.0.2.85", 5060),
        )

        self.assertIsNotNone(accepted)
        assert accepted is not None
        self.assertEqual(accepted.peer_profile, "dahua")
        self.assertEqual(accepted.send_format.encoding, "PCM")
        self.assertIsNone(rejected)

    def test_answer_remap_without_any_common_codec_is_rejected(self) -> None:
        offer = (
            "v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\n"
            "s=offer\r\nc=IN IP4 192.0.2.10\r\nt=0 0\r\n"
            "m=audio 40000 RTP/AVP 96\r\n"
            "a=rtpmap:96 L16/16000/1\r\na=sendrecv\r\n"
        )
        answer = (
            "v=0\r\no=- 2 1 IN IP4 192.0.2.20\r\n"
            "s=answer\r\nc=IN IP4 192.0.2.20\r\nt=0 0\r\n"
            "m=audio 41000 RTP/AVP 96\r\n"
            "a=rtpmap:96 L16/48000/1\r\na=sendrecv\r\n"
        )

        with self.assertRaisesRegex(sdp.SdpError, "selected no offered codec"):
            sdp.validate_sdp_answer(offer, answer)

    def test_answer_may_use_a_different_payload_for_the_same_audio_codec(self) -> None:
        audio = audio_format.AudioFormat(16000, "s16le", 1, 20)
        offer = media_inputs.build_offer_directional(
            "192.0.2.10",
            "192.0.2.10",
            40000,
            [audio],
            [audio],
        )
        offered = sdp.offered_pcm_formats(offer)[0]
        answer = (
            "v=0\r\no=- 2 1 IN IP4 192.0.2.20\r\n"
            "s=answer\r\nc=IN IP4 192.0.2.20\r\nt=0 0\r\n"
            "m=audio 41000 RTP/AVP 120 121\r\n"
            "a=rtpmap:120 L16/16000/1\r\n"
            "a=rtpmap:121 telephone-event/8000\r\n"
            "a=fmtp:121 0-16\r\na=sendrecv\r\n"
        )

        sdp.validate_sdp_answer(offer, answer)
        selected = media_inputs.negotiate_answer_directional(
            answer,
            [audio],
            [audio],
            local_offer_sdp=offer,
        )

        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected.send.payload_type, 120)
        self.assertEqual(selected.recv.payload_type, offered.payload_type)
        offered_dtmf = sdp.offered_dtmf_formats(offer)[0]
        selected_dtmf = media_inputs.negotiate_dtmf_answer(answer, offer)
        self.assertIsNotNone(selected_dtmf)
        assert selected_dtmf is not None
        self.assertEqual(selected_dtmf.payload_type, offered_dtmf.payload_type)
        self.assertEqual(selected_dtmf.events, frozenset(range(16)))

    def test_zoiper_directional_telephone_event_remap_is_accepted(self) -> None:
        offer = (
            "v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\n"
            "s=offer\r\nc=IN IP4 192.0.2.10\r\nt=0 0\r\n"
            "m=audio 40000 RTP/AVP 98 9 8 0 96 97 99\r\n"
            "a=rtpmap:98 OPUS/48000/2\r\n"
            "a=rtpmap:9 G722/8000\r\n"
            "a=rtpmap:8 PCMA/8000\r\n"
            "a=rtpmap:0 PCMU/8000\r\n"
            "a=rtpmap:96 L16/16000/1\r\n"
            "a=rtpmap:97 L16/8000/1\r\n"
            "a=rtpmap:99 telephone-event/8000\r\n"
            "a=fmtp:99 0-16\r\na=ptime:20\r\na=sendrecv\r\n"
        )
        answer = (
            "v=0\r\no=- 2 1 IN IP4 192.0.2.20\r\n"
            "s=answer\r\nc=IN IP4 192.0.2.20\r\nt=0 0\r\n"
            "m=audio 41000 RTP/AVP 98 9 0 8 99 101\r\n"
            "a=rtpmap:98 OPUS/48000/2\r\n"
            "a=rtpmap:9 G722/8000\r\n"
            "a=rtpmap:0 PCMU/8000\r\n"
            "a=rtpmap:8 PCMA/8000\r\n"
            "a=rtpmap:99 telephone-event/48000\r\n"
            "a=fmtp:99 0-16\r\n"
            "a=rtpmap:101 telephone-event/8000\r\n"
            "a=fmtp:101 0-16\r\na=ptime:20\r\na=sendrecv\r\n"
        )

        sdp.validate_sdp_answer(offer, answer)
        dtmf = media_inputs.negotiate_dtmf_answer_directional(answer, offer)

        self.assertIsNotNone(dtmf)
        assert dtmf is not None
        self.assertEqual(dtmf.send.payload_type, 101)
        self.assertEqual(dtmf.send.sample_rate, 8000)
        self.assertEqual(dtmf.recv.payload_type, 99)
        self.assertEqual(dtmf.recv.sample_rate, 8000)

    def test_dtmf_negotiation_restricts_events_to_remote_fmtp(self) -> None:
        audio = audio_format.AudioFormat(8000, "s16le", 1, 20)
        offer = media_inputs.build_offer("192.0.2.10", "192.0.2.10", 40000, [audio])
        answer = (
            "v=0\r\no=- 2 1 IN IP4 192.0.2.20\r\n"
            "s=answer\r\nc=IN IP4 192.0.2.20\r\nt=0 0\r\n"
            "m=audio 41000 RTP/AVP 96 97\r\n"
            "a=rtpmap:96 L16/8000/1\r\n"
            "a=rtpmap:97 telephone-event/8000\r\n"
            "a=fmtp:97 1,3-4\r\na=sendrecv\r\n"
        )
        negotiated = media_inputs.negotiate_dtmf_answer(answer, offer)
        self.assertIsNotNone(negotiated)
        assert negotiated is not None
        self.assertEqual(negotiated.events, frozenset({1, 3, 4}))

    def test_first_offered_dtmf_format_preserves_remote_order(self) -> None:
        offer = (
            "v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\n"
            "s=offer\r\nc=IN IP4 192.0.2.10\r\nt=0 0\r\n"
            "m=audio 40000 RTP/AVP 96 121 101\r\n"
            "a=rtpmap:96 L16/8000/1\r\n"
            "a=rtpmap:121 telephone-event/16000\r\n"
            "a=rtpmap:101 telephone-event/8000\r\n"
        )

        selected = media_inputs.first_offered_dtmf_format(offer)

        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected.payload_type, 121)
        self.assertEqual(selected.sample_rate, 16000)
        audio_only = (
            "v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\n"
            "s=offer\r\nc=IN IP4 192.0.2.10\r\nt=0 0\r\n"
            "m=audio 40000 RTP/AVP 96\r\n"
            "a=rtpmap:96 L16/8000/1\r\n"
        )
        self.assertIsNone(media_inputs.first_offered_dtmf_format(audio_only))

    def test_answer_tolerates_rtcp_mux_but_rejects_unoffered_feedback(self) -> None:
        offer = (
            "v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\n"
            "s=offer\r\nc=IN IP4 192.0.2.10\r\nt=0 0\r\n"
            "m=video 40002 RTP/AVPF 103\r\n"
            "a=rtpmap:103 H264/90000\r\n"
            "a=fmtp:103 packetization-mode=1;profile-level-id=42801f\r\n"
            "a=rtcp-fb:103 nack pli\r\na=sendrecv\r\n"
        )
        base_answer = offer.replace("192.0.2.10", "192.0.2.20").replace(
            "m=video 40002", "m=video 41002"
        )

        with self.subTest("rtcp-mux"):
            sdp.validate_sdp_answer(
                offer,
                base_answer.replace("a=sendrecv", "a=rtcp-mux\r\na=sendrecv"),
            )
        with self.subTest("rtcp-feedback"), self.assertRaisesRegex(
            sdp.SdpError, "unoffered RTCP feedback"
        ):
            sdp.validate_sdp_answer(
                offer,
                base_answer.replace(
                    "a=rtcp-fb:103 nack pli",
                    "a=rtcp-fb:103 nack pli\r\na=rtcp-fb:103 ccm fir",
                ),
            )

    def test_answer_feedback_can_use_an_offered_wildcard(self) -> None:
        offer = (
            "v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\n"
            "s=offer\r\nc=IN IP4 192.0.2.10\r\nt=0 0\r\n"
            "m=video 40002 RTP/AVPF 103\r\n"
            "a=rtpmap:103 H264/90000\r\n"
            "a=rtcp-fb:* nack pli\r\na=sendrecv\r\n"
        )
        answer = offer.replace("192.0.2.10", "192.0.2.20").replace(
            "m=video 40002", "m=video 41002"
        ).replace("a=rtcp-fb:* nack pli", "a=rtcp-fb:103 nack pli")

        sdp.validate_sdp_answer(offer, answer)

    def test_avp_answer_retains_explicit_peer_feedback_capability(self) -> None:
        offer = (
            "v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\n"
            "s=offer\r\nc=IN IP4 192.0.2.10\r\nt=0 0\r\n"
            "m=video 40002 RTP/AVP 103\r\n"
            "a=rtpmap:103 H264/90000\r\n"
            "a=fmtp:103 packetization-mode=1;profile-level-id=42801f\r\n"
            "a=sendrecv\r\n"
        )
        answer = (
            "v=0\r\no=- 2 1 IN IP4 192.0.2.20\r\n"
            "s=answer\r\nc=IN IP4 192.0.2.20\r\nt=0 0\r\n"
            "m=video 41002 RTP/AVP 103\r\n"
            "a=rtpmap:103 H264/90000\r\n"
            "a=fmtp:103 packetization-mode=1;profile-level-id=42801f\r\n"
            "a=rtcp-fb:103 nack pli\r\n"
            "a=sendrecv\r\n"
        )

        sdp.validate_sdp_answer(offer, answer)
        selected = sdp.offered_video_formats(answer)
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0].transport_profile, "RTP/AVP")
        self.assertEqual(selected[0].rtcp_feedback, ("nack pli",))
        self.assertEqual(sdp.offered_video_formats(offer)[0].rtcp_feedback, ())

    def test_answer_must_preserve_media_count_order_transport_and_formats(self) -> None:
        audio = audio_format.AudioFormat(16000, "s16le", 1, 20)
        offer = media_inputs.build_offer_directional(
            "192.0.2.10",
            "192.0.2.10",
            40000,
            [audio],
            [audio],
            video_port=40002,
            video_formats=(sdp.DEFAULT_H264_FORMAT,),
        )
        answer = sdp.build_answer_directional(
            "192.0.2.20",
            "192.0.2.20",
            41000,
            sdp.audio_format_to_rtp(audio, 96),
            sdp.audio_format_to_rtp(audio, 96),
            remote_sdp=offer,
            video_port=41002,
            video_format=sdp.DEFAULT_H264_FORMAT,
        )
        sdp.validate_sdp_answer(offer, answer)

        _session, _direction, sections = sdp.parse_media_sections(answer)
        self.assertEqual([item["media"] for item in sections], ["audio", "video"])
        cases = {
            "missing": "\r\n".join(
                line
                for line in answer.split("\r\n")
                if not line.startswith(("m=video", "a=rtpmap:103", "a=fmtp:103", "a=rtcp:41003"))
            ),
            "reordered": answer[answer.index("m=video") :] + answer[: answer.index("m=video")],
            "media-type": answer.replace("m=video ", "m=application ", 1),
            "transport": answer.replace("m=video 41002 RTP/AVP", "m=video 41002 RTP/AVPF", 1),
            "payload": answer.replace("m=video 41002 RTP/AVP 103", "m=video 41002 RTP/AVP 120", 1),
        }
        for name, invalid in cases.items():
            with self.subTest(name=name), self.assertRaises(sdp.SdpError):
                sdp.validate_sdp_answer(offer, invalid)

    def test_uac_interop_may_treat_omitted_trailing_video_as_rejected(self) -> None:
        audio = audio_format.AudioFormat(8000, "s16le", 1, 20)
        offer = media_inputs.build_offer_directional(
            "192.0.2.10",
            "192.0.2.10",
            40000,
            [audio],
            [audio],
            video_port=40002,
            video_formats=(sdp.DEFAULT_H264_FORMAT,),
        )
        payload = sdp.offered_pcm_formats(offer)[0]
        audio_only_answer = sdp.build_answer_directional(
            "192.0.2.20",
            "192.0.2.20",
            41000,
            payload,
            payload,
            remote_sdp=media_inputs.build_offer_directional(
                "192.0.2.10",
                "192.0.2.10",
                40000,
                [audio],
                [audio],
            ),
        )

        with self.assertRaisesRegex(sdp.SdpError, "count and order"):
            sdp.validate_sdp_answer(offer, audio_only_answer)
        sdp.validate_sdp_answer(
            offer,
            audio_only_answer,
            allow_omitted_trailing_media=True,
        )
        for invalid_offer in (
            offer.replace("m=video ", "m=audio "),
            offer.replace("m=video ", "m=application "),
            offer + "m=application 42000 UDP example\r\n",
        ):
            with self.subTest(offer=invalid_offer), self.assertRaises(sdp.SdpError):
                sdp.validate_sdp_answer(invalid_offer, audio_only_answer, allow_omitted_trailing_media=True)

    def test_uac_interop_may_keep_inactive_port_for_removed_video(self) -> None:
        audio = audio_format.AudioFormat(8000, "s16le", 1, 20)
        offer = media_inputs.build_offer_directional(
            "192.0.2.10",
            "192.0.2.10",
            40000,
            [audio],
            [audio],
            video_port=0,
            video_formats=(sdp.DEFAULT_H264_FORMAT,),
            video_direction="inactive",
        )
        legacy_inactive_answer = offer.replace(
            "m=video 0 RTP/AVP",
            "m=video 41002 RTP/AVP",
        )

        with self.assertRaisesRegex(sdp.SdpError, "accepted a rejected offer"):
            sdp.validate_sdp_answer(offer, legacy_inactive_answer)
        sdp.validate_sdp_answer(
            offer,
            legacy_inactive_answer,
            allow_inactive_rejected_media_port=True,
        )
        with self.assertRaisesRegex(sdp.SdpError, "accepted a rejected offer"):
            sdp.validate_sdp_answer(
                offer,
                legacy_inactive_answer.replace("a=inactive", "a=sendrecv"),
                allow_inactive_rejected_media_port=True,
            )

    def test_local_hold_echo_is_clamped_before_normal_answer_validation(self) -> None:
        from custom_components.voip_stack.drivers.sip.reinvite_request import local_hold_answer

        base = ("v=0\r\no=- 1 1 IN IP4 192.0.2.1\r\ns=-\r\nc=IN IP4 192.0.2.1\r\nt=0 0\r\n"
                "m=audio 4000 RTP/AVP 0\r\n")
        for direction, expected in (("sendonly", "recvonly"), ("recvonly", "sendonly"), ("inactive", "inactive")):
            offer = base + f"a={direction}\r\n"
            for echo in ("", "a=sendrecv\r\n"):
                original = sip.SipMessage(headers=(("Content-Type", "application/sdp"),),
                    body=(base + echo).encode())
                with self.assertRaises(sdp.SdpError):
                    sdp.validate_sdp_answer(offer, original.body)
                answer = local_hold_answer(offer, original)
                self.assertEqual(sdp.parse_sdp(answer.body)["direction"], expected)
                sdp.validate_sdp_answer(offer, answer.body)
                self.assertEqual(original.body, (base + echo).encode())
                self.assertIs(local_hold_answer(base + "a=sendrecv\r\n", original), original)

    def test_pcmu_avpf_preserves_profile_rtcp_and_declines_feedback(self) -> None:
        from custom_components.voip_stack.drivers.sip.audio_rtcp import remote_audio_rtcp_fields

        offer = ("v=0\r\no=- 1 1 IN IP4 192.0.2.1\r\ns=-\r\nc=IN IP4 192.0.2.1\r\nt=0 0\r\n"
                 "m=audio 4000 RTP/AVPF 0\r\nb=RS:0\r\nb=RR:0\r\na=rtcp:4999 IN IP4 192.0.2.3\r\n"
                 "a=rtcp-fb:* nack\r\na=sendrecv\r\n")
        pcmu, = sdp.offered_pcm_formats(offer)
        self.assertEqual(pcmu.encoding, "PCMU")
        self.assertEqual(remote_audio_rtcp_fields(offer), {
            "remote_audio_rtcp_host": "192.0.2.3", "remote_audio_rtcp_port": 4999,
            "audio_rtcp_allowed": False,
        })
        for extra in ("", "m=video 4100 RTP/AVP 26\r\n"):
            answer = sdp.build_answer_directional("192.0.2.2", "192.0.2.2", 5000,
                pcmu, pcmu, remote_sdp=offer + extra)
            self.assertIn("m=audio 5000 RTP/AVPF 0\r\n", answer)
            self.assertIn("b=RS:0\r\nb=RR:0", answer)
            self.assertNotIn("a=rtcp-fb:", answer)
            sdp.validate_sdp_answer(offer + extra, answer)
            with self.assertRaisesRegex(sdp.SdpError, "transport profile"):
                sdp.validate_sdp_answer(offer + extra, answer.replace("RTP/AVPF", "RTP/AVP"))
        with self.assertRaises(sdp.SdpError):
            sdp.parse_sdp(offer + "a=rtcp-mux-only\r\n")
        for transport in ("RTP/SAVP", "RTP/SAVPF", "UDP/TLS/RTP/SAVPF"):
            with self.assertRaises(sdp.SdpError):
                sdp.parse_sdp(offer.replace("RTP/AVPF", transport))

    def test_answer_direction_matrix_matches_rfc3264(self) -> None:
        audio = audio_format.AudioFormat(16000, "s16le", 1, 20)
        inverse = {
            "sendrecv": {"sendrecv", "sendonly", "recvonly", "inactive"},
            "sendonly": {"recvonly", "inactive"},
            "recvonly": {"sendonly", "inactive"},
            "inactive": {"inactive"},
        }
        for offer_direction, allowed in inverse.items():
            offer = media_inputs.build_offer_directional(
                "192.0.2.10",
                "192.0.2.10",
                40000,
                [audio],
                [audio],
                audio_direction=offer_direction,
            )
            payload = sdp.offered_pcm_formats(offer)[0]
            for answer_direction in ("sendrecv", "sendonly", "recvonly", "inactive"):
                answer = sdp.build_answer_directional(
                    "192.0.2.20",
                    "192.0.2.20",
                    41000,
                    payload,
                    payload,
                    remote_sdp=offer,
                    audio_direction=answer_direction,
                )
                if answer_direction in allowed:
                    sdp.validate_sdp_answer(offer, answer)
                else:
                    with self.assertRaises(sdp.SdpError):
                        sdp.validate_sdp_answer(offer, answer)
                    with self.assertRaises(sdp.SdpError):
                        sdp.validate_sdp_answer(
                            offer, answer, allow_video_direction_capability=True,
                        )

    def test_video_direction_capability_intersection_keeps_strict_default(self) -> None:
        audio = audio_format.AudioFormat(16000, "s16le", 1, 20)
        for direction in ("sendonly", "recvonly"):
            offer = media_inputs.build_offer_directional(
                "192.0.2.10", "192.0.2.10", 40000, [audio], [audio],
                video_port=40002, video_formats=sdp.DEFAULT_VIDEO_FORMATS,
                video_direction=direction,
            )
            pcm = sdp.offered_pcm_formats(offer)[0]
            video = sdp.offered_video_formats(offer)[0]
            answer = sdp.build_answer_directional(
                "192.0.2.20", "192.0.2.20", 41000, pcm, pcm,
                remote_sdp=offer, video_port=41002, video_format=video,
                video_direction=direction,
            )
            with self.assertRaisesRegex(sdp.SdpError, "direction"):
                sdp.validate_sdp_answer(offer, answer)
            sdp.validate_sdp_answer(offer, answer, allow_video_direction_capability=True)
            self.assertEqual(sdp.constrained_video_direction(
                direction, allow_send=direction == "sendonly",
                allow_receive=direction == "recvonly",
            ), "inactive")
            # This opt-in does not permit a peer to revive explicitly inactive video.
            inactive_offer = offer.rsplit("a=" + direction, 1)[0] + "a=inactive\r\n"
            with self.assertRaisesRegex(sdp.SdpError, "direction"):
                sdp.validate_sdp_answer(inactive_offer, answer, allow_video_direction_capability=True)

    def test_sdp_origin_rewrite_preserves_identity_and_detects_real_changes(self) -> None:
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        initial = sdp.rewrite_sdp_origin(
            media_inputs.build_offer("192.0.2.10", "192.0.2.10", 40000, [fmt]),
            123456,
            0,
        )
        refresh = sdp.rewrite_sdp_origin(initial, 123456, 1)
        held = refresh.replace("a=sendrecv", "a=inactive")

        self.assertIn("o=- 123456 0 IN IP4 192.0.2.10", initial)
        self.assertIn("o=- 123456 1 IN IP4 192.0.2.10", refresh)
        self.assertFalse(sdp.sdp_description_changed(initial, refresh))
        self.assertTrue(sdp.sdp_description_changed(refresh, held))

    def test_static_audio_payload_type_cannot_be_remapped(self) -> None:
        invalid = (
            "v=0\r\nc=IN IP4 192.0.2.10\r\nt=0 0\r\n"
            "m=audio 40000 RTP/AVP 0\r\n"
            "a=rtpmap:0 L16/16000/1\r\na=ptime:20\r\n"
        )
        self.assertEqual(sdp.offered_pcm_formats(invalid), [])

        canonical = invalid.replace("L16/16000/1", "PCMU/8000/1")
        offered = sdp.offered_pcm_formats(canonical)
        self.assertEqual(
            [(item.payload_type, item.encoding, item.sample_rate) for item in offered],
            [(0, "PCMU", 8000)],
        )

    def test_audio_direction_is_parsed_and_answered_per_rfc3264(self) -> None:
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        selected = sdp.audio_format_to_rtp(fmt, 96)

        for remote_direction, local_direction in (
            ("sendrecv", "sendrecv"),
            ("sendonly", "recvonly"),
            ("recvonly", "sendonly"),
            ("inactive", "inactive"),
        ):
            with self.subTest(remote_direction=remote_direction):
                offer = media_inputs.build_offer_directional(
                    "192.0.2.10",
                    "192.0.2.10",
                    40000,
                    [fmt],
                    [fmt],
                    audio_direction=remote_direction,
                )
                self.assertEqual(sdp.parse_sdp(offer)["direction"], remote_direction)
                answer = sdp.build_answer_directional(
                    "192.0.2.20",
                    "192.0.2.20",
                    41000,
                    selected,
                    selected,
                    remote_sdp=offer,
                )
                audio = sdp.parse_sdp(answer)
                self.assertEqual(audio["direction"], local_direction)

    def test_audio_direction_defaults_to_sendrecv_and_rejects_bad_values(self) -> None:
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        offer = media_inputs.build_offer("192.0.2.10", "192.0.2.10", 40000, [fmt])
        self.assertEqual(sdp.parse_sdp(offer)["direction"], "sendrecv")
        with self.assertRaises(sdp.SdpError):
            media_inputs.build_offer_directional(
                "192.0.2.10",
                "192.0.2.10",
                40000,
                [fmt],
                [fmt],
                audio_direction="sideways",
            )

    def test_legacy_zero_connection_hold_suppresses_only_local_send(self) -> None:
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        selected = sdp.audio_format_to_rtp(fmt, 96)

        for remote_direction, local_direction in (
            ("sendrecv", "recvonly"),
            ("sendonly", "recvonly"),
            ("recvonly", "inactive"),
            ("inactive", "inactive"),
        ):
            with self.subTest(remote_direction=remote_direction):
                offer = media_inputs.build_offer_directional(
                    "192.0.2.10",
                    "192.0.2.10",
                    40000,
                    [fmt],
                    [fmt],
                    audio_direction=remote_direction,
                ).replace("c=IN IP4 192.0.2.10", "c=IN IP4 0.0.0.0")
                parsed = sdp.parse_sdp(offer)
                self.assertTrue(parsed["connection_held"])
                self.assertEqual(parsed["media_port"], 40000)
                self.assertEqual(parsed["direction"], remote_direction)

                answer = sdp.build_answer_directional(
                    "192.0.2.20",
                    "192.0.2.20",
                    41000,
                    selected,
                    selected,
                    remote_sdp=offer,
                    # Exercise the explicit-direction fail-safe as well.
                    audio_direction=sdp.local_direction_for_remote(remote_direction),
                )
                self.assertEqual(sdp.parse_sdp(answer)["direction"], local_direction)
                self.assertIn("m=audio 41000", answer)

    def test_media_connection_override_can_resume_one_held_stream(self) -> None:
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        offer = media_inputs.build_offer_directional(
            "192.0.2.10",
            "192.0.2.10",
            40000,
            [fmt],
            [fmt],
            video_port=42000,
            video_formats=sdp.DEFAULT_VIDEO_FORMATS[:1],
        ).replace("c=IN IP4 192.0.2.10", "c=IN IP4 0.0.0.0", 1)
        offer = offer.replace(
            "m=video 42000 RTP/AVP 103\r\n",
            "m=video 42000 RTP/AVP 103\r\nc=IN IP4 192.0.2.30\r\n",
        )

        self.assertTrue(sdp.parse_sdp(offer)["connection_held"])
        video = sdp.parse_video_sdp(offer)
        self.assertIsNotNone(video)
        assert video is not None
        self.assertFalse(video["connection_held"])
        self.assertEqual(video["connection_ip"], "192.0.2.30")

    def test_negotiate_l16_48k(self) -> None:
        offer = media_inputs.build_offer_directional(
            "192.168.1.20",
            "192.168.1.20",
            40000,
            [
                audio_format.AudioFormat(48000, "s16le", 1, 10),
                audio_format.AudioFormat(16000, "s16le", 1, 20),
            ],
            # An independent 10 ms receiver cannot be inferred from the
            # transmitter's 48 kHz/10 and 16 kHz/20 packet capabilities.
            [audio_format.AudioFormat(rate, "s16le", 1, 10) for rate in (48000, 16000)],
        )
        self.assertNotIn("a=fmtp:96", offer)
        self.assertIn("telephone-event/8000", offer)
        # CC-4/P2: event mappings have their negotiated clock and do not
        # overwrite the explicit L16 mapping on 97.
        self.assertIn("a=rtpmap:101 telephone-event/8000\r\n", offer)
        self.assertIn("a=fmtp:101 0-15\r\n", offer)
        self.assertNotIn("a=fmtp:97", offer)
        self.assertEqual([(event.sample_rate,event.payload_type) for event in sdp.offered_dtmf_formats(offer)],
                         [(8000,101),(48000,98),(16000,99)])
        self.assertIn("a=maxptime:10", offer)
        selected_direction = media_inputs.negotiate_directional(
            offer,
            [
                audio_format.AudioFormat(16000, "s16le", 1, 20),
                audio_format.AudioFormat(48000, "s16le", 1, 10),
            ],
            [
                audio_format.AudioFormat(16000, "s16le", 1, 20),
                audio_format.AudioFormat(48000, "s16le", 1, 10),
            ],
        )
        self.assertIsNotNone(selected_direction)
        assert selected_direction is not None
        selected = selected_direction.send
        self.assertEqual(selected.encoding, "L16")
        self.assertEqual(selected.sample_rate, 48000)
        self.assertEqual(selected.payload_type, 96)

    def test_negotiate_missing_ptime_prefers_best_local_pcm(self) -> None:
        offer = (
            "v=0\r\n"
            "o=- 0 0 IN IP4 192.168.1.48\r\n"
            "s=pjmedia\r\n"
            "c=IN IP4 192.168.1.48\r\n"
            "t=0 0\r\n"
            "m=audio 40760 RTP/AVP 96 97 98\r\n"
            "a=rtpmap:96 L16/16000\r\n"
            "a=rtpmap:97 L16/48000\r\n"
            "a=rtpmap:98 opus/48000/2\r\n"
            "a=sendrecv\r\n"
        )
        selected_direction = media_inputs.negotiate_directional(
            offer,
            [
                audio_format.AudioFormat(48000, "s16le", 1, 10),
                audio_format.AudioFormat(16000, "s16le", 1, 20),
            ],
            [
                audio_format.AudioFormat(48000, "s16le", 1, 10),
                audio_format.AudioFormat(16000, "s16le", 1, 20),
            ],
        )
        self.assertIsNotNone(selected_direction)
        assert selected_direction is not None
        selected = selected_direction.send
        # Without ptime, the first feasible peer codec keeps its local quantum.
        self.assertEqual(selected.payload_type, 96)
        self.assertEqual(selected.audio_format, audio_format.AudioFormat(16000, "s16le", 1, 20))

        answer = sdp.build_answer_directional(
            "192.168.1.10", "192.168.1.10", 40000, selected, selected
        )
        self.assertIn("m=audio 40000 RTP/AVP 96", answer)
        self.assertIn("a=rtpmap:96 L16/16000/1", answer)
        self.assertIn("a=ptime:20", answer)

    def test_negotiate_l24_from_s24(self) -> None:
        offer = media_inputs.build_offer(
            "192.168.1.20",
            "192.168.1.20",
            40000,
            [audio_format.AudioFormat(16000, "s24le", 1, 20)],
        )
        offered = sdp.offered_pcm_formats(offer)
        self.assertEqual(offered[0].encoding, "L24")
        self.assertEqual(offered[0].sample_rate, 16000)

    def test_sendrecv_offer_and_negotiation_use_one_common_wire_format(self) -> None:
        tx_preferred = audio_format.AudioFormat(48000, "s16le", 1, 10)
        rx_preferred = audio_format.AudioFormat(32000, "s16le", 1, 10)
        common = audio_format.AudioFormat(16000, "s16le", 1, 10)
        offer = media_inputs.build_offer_directional(
            "192.168.1.10",
            "192.168.1.10",
            40020,
            [tx_preferred, common],
            [rx_preferred, common],
        )
        offered = sdp.offered_pcm_formats(offer)
        self.assertEqual([fmt.audio_format for fmt in offered], [common])

        selected = media_inputs.negotiate_directional(
            offer,
            [common],
            [common],
        )
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected.send, selected.recv)
        self.assertEqual(selected.send.audio_format, common)

        answer = sdp.build_answer_directional(
            "192.168.1.47",
            "192.168.1.47",
            40000,
            selected.send,
            selected.recv,
            remote_sdp=offer,
        )
        self.assertIn("L16/16000/1", answer)
        self.assertEqual(
            sdp.parse_sdp(answer)["payload_order"],
            [selected.send.payload_type],
        )
        self.assertNotIn("a=fmtp:", answer)
        self.assertIn("a=maxptime:10", answer)

    def test_directional_offer_requires_common_ptime(self) -> None:
        with self.assertRaises(sdp.SdpError):
            media_inputs.build_offer_directional(
                "192.168.1.10",
                "192.168.1.10",
                40020,
                [audio_format.AudioFormat(16000, "s16le", 1, 16)],
                [audio_format.AudioFormat(48000, "s16le", 1, 10)],
            )

    def test_sendrecv_negotiation_rejects_disjoint_directional_formats(self) -> None:
        ha_to_esp = audio_format.AudioFormat(48000, "s16le", 1, 10)
        esp_to_ha = audio_format.AudioFormat(16000, "s16le", 1, 10)
        answer = (
            "v=0\r\n"
            "o=- 0 0 IN IP4 192.168.1.47\r\n"
            "s=VoIP Stack\r\n"
            "c=IN IP4 192.168.1.47\r\n"
            "t=0 0\r\n"
            "m=audio 40000 RTP/AVP 96 97\r\n"
            "a=rtpmap:96 L16/48000/1\r\n"
            "a=rtpmap:97 L16/16000/1\r\n"
            "a=ptime:10\r\n"
            "a=maxptime:10\r\n"
            "a=sendrecv\r\n"
        )
        selected = media_inputs.negotiate_answer_directional(
            answer,
            [ha_to_esp],
            [esp_to_ha],
        )
        self.assertIsNone(selected)

    def test_one_way_audio_uses_only_the_active_local_capability(self) -> None:
        local_send = audio_format.AudioFormat(48000, "s16le", 1, 10)
        local_recv = audio_format.AudioFormat(16000, "s16le", 1, 20)

        send_offer = media_inputs.build_offer_directional(
            "192.0.2.10",
            "192.0.2.10",
            40000,
            [local_send],
            [local_recv],
            audio_direction="sendonly",
        )
        recv_offer = media_inputs.build_offer_directional(
            "192.0.2.10",
            "192.0.2.10",
            40000,
            [local_send],
            [local_recv],
            audio_direction="recvonly",
        )
        self.assertEqual(
            sdp.offered_pcm_formats(send_offer)[0].audio_format,
            local_send,
        )
        self.assertEqual(
            sdp.offered_pcm_formats(recv_offer)[0].audio_format,
            local_recv,
        )

        recv_selected = media_inputs.negotiate_directional(
            send_offer,
            [local_recv],
            [local_send],
        )
        send_selected = media_inputs.negotiate_directional(
            recv_offer,
            [local_recv],
            [local_send],
        )
        self.assertIsNotNone(recv_selected)
        self.assertIsNotNone(send_selected)
        assert recv_selected is not None and send_selected is not None
        self.assertEqual(recv_selected.recv.audio_format, local_send)
        self.assertEqual(send_selected.send.audio_format, local_recv)

        recv_answer = sdp.build_answer_directional(
            "192.0.2.20",
            "192.0.2.20",
            41000,
            recv_selected.send,
            recv_selected.recv,
            remote_sdp=send_offer,
        )
        send_answer = sdp.build_answer_directional(
            "192.0.2.20",
            "192.0.2.20",
            41000,
            send_selected.send,
            send_selected.recv,
            remote_sdp=recv_offer,
        )
        self.assertEqual(sdp.parse_sdp(recv_answer)["direction"], "recvonly")
        self.assertEqual(sdp.parse_sdp(send_answer)["direction"], "sendonly")
        self.assertEqual(len(sdp.offered_pcm_formats(recv_answer)), 1)
        self.assertEqual(len(sdp.offered_pcm_formats(send_answer)), 1)

    def test_inactive_answer_format_list_follows_original_offer_direction(self) -> None:
        send = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10)
        recv = sdp.RtpPcmFormat(97, "L16", 16000, 1, 10)

        def remote_offer(direction: str) -> str:
            return (
                "v=0\r\n"
                "o=- 0 0 IN IP4 192.0.2.10\r\n"
                "s=-\r\n"
                "c=IN IP4 192.0.2.10\r\n"
                "t=0 0\r\n"
                "m=audio 40000 RTP/AVP 96 97\r\n"
                "a=rtpmap:96 L16/48000/1\r\n"
                "a=rtpmap:97 L16/16000/1\r\n"
                "a=ptime:10\r\n"
                f"a={direction}\r\n"
            )

        for direction, expected_payload in (("sendonly", 97), ("recvonly", 96)):
            with self.subTest(direction=direction):
                answer = sdp.build_answer_directional(
                    "192.0.2.20",
                    "192.0.2.20",
                    41000,
                    send,
                    recv,
                    remote_sdp=remote_offer(direction),
                    audio_direction="inactive",
                )
                parsed = sdp.parse_sdp(answer)
                self.assertEqual(parsed["direction"], "inactive")
                self.assertEqual(parsed["payload_order"], [expected_payload])

        for direction in ("sendrecv", "inactive"):
            with self.subTest(direction=direction):
                answer = sdp.build_answer_directional(
                    "192.0.2.20", "192.0.2.20", 41000, send, recv,
                    remote_sdp=remote_offer(direction), audio_direction="inactive",
                )
                parsed = sdp.parse_sdp(answer)
                self.assertEqual(parsed["direction"], "inactive")
                self.assertEqual(set(parsed["payload_order"]), {96, 97})
                self.assertEqual({fmt.sample_rate for fmt in sdp.offered_pcm_formats(answer)}, {16000, 48000})

    def test_inactive_answer_negotiation_uses_local_offer_capability_direction(self) -> None:
        local_send = audio_format.AudioFormat(48000, "s16le", 1, 10)
        local_recv = audio_format.AudioFormat(16000, "s16le", 1, 10)
        inactive_answer = (
            "v=0\r\n"
            "o=- 0 0 IN IP4 192.0.2.20\r\n"
            "s=-\r\n"
            "c=IN IP4 192.0.2.20\r\n"
            "t=0 0\r\n"
            "m=audio 41000 RTP/AVP 96 97\r\n"
            "a=rtpmap:96 L16/48000/1\r\n"
            "a=rtpmap:97 L16/16000/1\r\n"
            "a=ptime:10\r\n"
            "a=inactive\r\n"
        )
        sendonly = media_inputs.negotiate_answer_directional(
            inactive_answer,
            [local_send],
            [local_recv],
            local_offer_direction="sendonly",
        )
        recvonly = media_inputs.negotiate_answer_directional(
            inactive_answer,
            [local_send],
            [local_recv],
            local_offer_direction="recvonly",
        )
        sendrecv = media_inputs.negotiate_answer_directional(
            inactive_answer,
            [local_send],
            [local_recv],
        )
        self.assertIsNotNone(sendonly)
        self.assertIsNotNone(recvonly)
        assert sendonly is not None and recvonly is not None
        self.assertEqual(sendonly.send.audio_format, local_send)
        self.assertEqual(recvonly.recv.audio_format, local_recv)
        self.assertIsNone(sendrecv)

    def test_standard_softphone_answer_uses_one_common_payload_when_profiles_are_symmetric(self) -> None:
        answer = (
            "v=0\r\n"
            "o=- 0 0 IN IP4 192.168.1.48\r\n"
            "s=baresip\r\n"
            "c=IN IP4 192.168.1.48\r\n"
            "t=0 0\r\n"
            "m=audio 45686 RTP/AVP 96 98\r\n"
            "a=rtpmap:96 L16/48000\r\n"
            "a=rtpmap:98 L16/16000\r\n"
            "a=minptime:10\r\n"
            "a=ptime:10\r\n"
            "a=sendrecv\r\n"
        )
        selected = media_inputs.negotiate_answer_directional(
            answer,
            list(audio_format.HA_SIP_PCM_FORMATS),
            list(audio_format.HA_SIP_PCM_FORMATS),
        )
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected.send.payload_type, 96)
        self.assertEqual(selected.recv.payload_type, 96)
        self.assertEqual(selected.send.audio_format, audio_format.AudioFormat(48000, "s16le", 1, 10))
        self.assertEqual(selected.recv.audio_format, audio_format.AudioFormat(48000, "s16le", 1, 10))

    def test_rejects_oversized_pcm_rtp_frame(self) -> None:
        with self.assertRaises(sdp.SdpError):
            media_inputs.build_offer(
                "192.168.1.20",
                "192.168.1.20",
                40000,
                [audio_format.AudioFormat(48000, "s16le", 1, 20)],
            )

    def test_accepts_g711_trunk_offer_as_pcm_edge_codec(self) -> None:
        offer = (
            "v=0\r\n"
            "o=- 0 0 IN IP4 192.168.1.20\r\n"
            "s=Phone\r\n"
            "c=IN IP4 192.168.1.20\r\n"
            "t=0 0\r\n"
            "m=audio 40000 RTP/AVP 0 8 96\r\n"
            "a=rtpmap:0 PCMU/8000\r\n"
            "a=rtpmap:8 PCMA/8000\r\n"
            "a=rtpmap:96 opus/48000/2\r\n"
            "a=ptime:20\r\n"
        )
        preferred = [audio_format.AudioFormat(8000, "s16le", 1, 20)]
        selected_direction = media_inputs.negotiate_directional(offer, preferred, preferred,
            compatibility=MediaCompatibility(answer_order=AnswerOrder.PEER))
        self.assertIsNotNone(selected_direction)
        assert selected_direction is not None
        selected = selected_direction.send
        self.assertEqual(selected.encoding, "PCMU")
        self.assertEqual(selected.payload_type, 0)
        self.assertEqual(selected.audio_format, audio_format.AudioFormat(8000, "s16le", 1, 20))

    def test_prefers_l16_48k_over_g711_when_both_are_offered(self) -> None:
        offer = (
            "v=0\r\n"
            "o=- 0 0 IN IP4 192.168.1.20\r\n"
            "s=Phone\r\n"
            "c=IN IP4 192.168.1.20\r\n"
            "t=0 0\r\n"
            "m=audio 40000 RTP/AVP 0 96 8\r\n"
            "a=rtpmap:96 L16/48000/1\r\n"
            "a=ptime:10\r\n"
        )
        preferred = [
            audio_format.AudioFormat(48000, "s16le", 1, 10),
            audio_format.AudioFormat(8000, "s16le", 1, 20),
        ]
        selected_direction = media_inputs.negotiate_directional(
            offer,
            preferred,
            preferred,
            compatibility=MediaCompatibility(answer_order=AnswerOrder.PEER),
        )
        self.assertIsNotNone(selected_direction)
        assert selected_direction is not None
        selected = selected_direction.send
        # The receiver lists PCMU first. Its fixed local source produces20ms.
        self.assertEqual(selected.encoding, "PCMU")
        self.assertEqual(selected.payload_type, 0)
        self.assertEqual(selected.sample_rate, 8000)
        self.assertEqual(selected.frame_ms, 20)

    def test_negotiate_48k_tx10_rx20_when_softphone_offers_20ms_with_minptime_10(self) -> None:
        offer = (
            "v=0\r\n"
            "o=- 0 0 IN IP4 192.168.1.48\r\n"
            "s=baresip\r\n"
            "c=IN IP4 192.168.1.48\r\n"
            "t=0 0\r\n"
            "m=audio 12456 RTP/AVP 96 97 8 0 101\r\n"
            "a=rtpmap:96 L16/48000\r\n"
            "a=rtpmap:97 L16/16000\r\n"
            "a=rtpmap:8 PCMA/8000\r\n"
            "a=rtpmap:0 PCMU/8000\r\n"
            "a=rtpmap:101 telephone-event/8000\r\n"
            "a=fmtp:101 0-15\r\n"
            "a=sendrecv\r\n"
            "a=minptime:10\r\n"
            "a=ptime:20\r\n"
        )
        selected = media_inputs.negotiate_directional(
            offer,
            list(audio_format.HA_SIP_PCM_FORMATS),
            list(audio_format.HA_SIP_PCM_FORMATS),
            compatibility=MediaCompatibility(audio_preference=DirectionalAudioPreference(
                send_formats=(audio_format.AudioFormat(48000, "s16le", 1, 10),),
                receive_formats=(audio_format.AudioFormat(48000, "s16le", 1, 20),))),
        )
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected.send.audio_format, audio_format.AudioFormat(48000, "s16le", 1, 10))
        # R1/CC-2: the existing receive envelope admits 20 ms independently of TX.
        self.assertEqual(selected.recv.audio_format, audio_format.AudioFormat(48000, "s16le", 1, 20))
        answer = sdp.build_answer_directional("192.168.1.10", "192.168.1.10", 40000, selected.send, selected.recv)
        self.assertIn("a=rtpmap:96 L16/48000/1", answer)
        self.assertIn("a=ptime:20", answer)

    def test_g711_rtp_payload_converts_to_internal_s16le(self) -> None:
        pcm = b"\x00\x00\x00\x10\x00\xf0"
        alaw = sip_client.pcm_to_rtp_payload(pcm, sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20))
        ulaw = sip_client.pcm_to_rtp_payload(pcm, sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20))
        self.assertEqual(len(alaw), 3)
        self.assertEqual(len(ulaw), 3)
        self.assertEqual(len(sip_client.rtp_payload_to_pcm(alaw, sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20))), len(pcm))
        self.assertEqual(len(sip_client.rtp_payload_to_pcm(ulaw, sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20))), len(pcm))

    def test_linear_pcm_rtp_endianness_round_trips_exactly(self) -> None:
        vectors = (
            (audio_format.AudioFormat(16000, "s16le", 1, 20), b"\x01\x02\xfe\xff", b"\x02\x01\xff\xfe"),
            (
                audio_format.AudioFormat(16000, "s24le", 1, 20),
                b"\x01\x02\x03\xfe\xfd\xfc",
                b"\x03\x02\x01\xfc\xfd\xfe",
            ),
            (
                audio_format.AudioFormat(16000, "s24le_in_s32", 1, 20),
                b"\x56\x34\x12\x00\x01\x00\x80\xff",
                b"\x12\x34\x56\x80\x00\x01",
            ),
        )
        for fmt, pcm, wire in vectors:
            with self.subTest(fmt=fmt.pcm_format):
                self.assertEqual(sip_client.pcm_to_rtp_payload(pcm, fmt), wire)
                self.assertEqual(sip_client.rtp_payload_to_pcm(wire, fmt), pcm)

    def test_s24_in_s32_bridge_conversion_is_right_aligned(self) -> None:
        s24 = audio_format.AudioFormat(16000, "s24le_in_s32", 1, 10)
        s16 = audio_format.AudioFormat(16000, "s16le", 1, 10)
        s24_pair = b"\x00\x00\x40\x00\x00\x00\xc0\xff"
        source = s24_pair * (s24.nominal_frame_samples // 2)

        converted = audio_pcm.PcmFrameConverter(s24, s16).convert(source)
        self.assertEqual(len(converted), 1)
        self.assertEqual(converted[0][:4], b"\x00\x40\x00\xc0")

        restored = audio_pcm.PcmFrameConverter(s16, s24).convert(converted[0])
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0][:8], s24_pair)

    def test_pcm_converter_reframes_shorter_same_format_rtp_packets(self) -> None:
        negotiated = audio_format.AudioFormat(16000, "s16le", 1, 16)
        assist = audio_format.AudioFormat(16000, "s16le", 1, 20)
        converter = audio_pcm.PcmFrameConverter(negotiated, assist)
        ten_ms = bytes(320)

        self.assertEqual(converter.convert(ten_ms), [])
        self.assertEqual(converter.convert(ten_ms), [bytes(640)])

    def test_pcm_converter_preserves_level_when_upsampling(self) -> None:
        destination = audio_format.AudioFormat(48000, "s16le", 1, 10)
        for source_rate in (8000, 16000):
            with self.subTest(source_rate=source_rate):
                source = audio_format.AudioFormat(source_rate, "s16le", 1, 10)
                converter = audio_pcm.PcmFrameConverter(source, destination)
                frame = np.full(
                    source.nominal_frame_samples, 2000, dtype="<i2"
                ).tobytes()

                converted = [converter.convert(frame)[0] for _ in range(8)]
                steady = np.frombuffer(b"".join(converted[3:]), dtype="<i2")

                self.assertLess(abs(float(np.mean(steady)) - 2000.0), 2.0)
                self.assertLessEqual(int(np.max(np.abs(steady))), 2002)

    def test_bounded_sip_udp_queue_keeps_freshest_datagram(self) -> None:
        queue: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue(maxsize=2)
        protocol = sip_client.SipDatagramQueueProtocol(queue)
        protocol.datagram_received(b"one", ("127.0.0.1", 1))
        protocol.datagram_received(b"two", ("127.0.0.1", 2))
        protocol.datagram_received(b"three", ("127.0.0.1", 3))

        self.assertEqual(protocol.dropped_packets, 1)
        self.assertEqual(queue.get_nowait()[0], b"two")
        self.assertEqual(queue.get_nowait()[0], b"three")

    def test_rejects_s32_wire_mapping(self) -> None:
        with self.assertRaises(sdp.SdpError):
            sdp.audio_format_to_rtp(audio_format.AudioFormat(48000, "s32le", 1, 20), 96)

    def test_offer_filters_non_rtp_mappable_pcm_formats(self) -> None:
        offer = media_inputs.build_offer_directional(
            "192.168.1.10",
            "192.168.1.10",
            40020,
            [
                audio_format.AudioFormat(48000, "s32le", 1, 10),
                audio_format.AudioFormat(48000, "s16le", 1, 10),
                audio_format.AudioFormat(16000, "s16le", 1, 10),
            ],
            [
                audio_format.AudioFormat(48000, "s16le", 1, 10),
                audio_format.AudioFormat(48000, "s16le", 2, 10),
                audio_format.AudioFormat(16000, "s16le", 1, 10),
            ],
        )
        offered = sdp.offered_pcm_formats(offer)
        self.assertEqual(
            [(fmt.encoding, fmt.sample_rate, fmt.channels, fmt.frame_ms) for fmt in offered],
            [("L16", 48000, 1, 10), ("L16", 16000, 1, 10)],
        )

    def test_offer_caps_payloads_to_compact_udp_safe_profile_without_losing_esp_baseline(self) -> None:
        from custom_components.voip_stack.drivers.sip.sip_invite_exchange import InviteExchange
        from custom_components.voip_stack.core.sip_transport import (
            SIP_UDP_MAX_REQUEST_BYTES, SIP_UDP_SAFE_REQUEST_BYTES,
        )
        browser_tx_formats = [
            audio_format.AudioFormat(rate, fmt, 1, frame_ms)
            for rate in sorted(audio_format.SUPPORTED_SAMPLE_RATES)
            for frame_ms in sorted(audio_format.SUPPORTED_FRAME_MS)
            if (rate * frame_ms) % 1000 == 0
            for fmt in audio_format.PcmFormat
        ]
        browser_rx_formats = [
            audio_format.AudioFormat(rate, fmt, channels, frame_ms)
            for rate in sorted(audio_format.SUPPORTED_SAMPLE_RATES)
            for frame_ms in sorted(audio_format.SUPPORTED_FRAME_MS)
            if (rate * frame_ms) % 1000 == 0
            for fmt in audio_format.PcmFormat
            for channels in (1, 2)
        ]
        browser_rx_formats.sort(key=lambda fmt: fmt.frame_ms != 20)
        offer = media_inputs.build_offer_directional(
            "192.168.1.10",
            "192.168.1.10",
            40020,
            browser_tx_formats,
            browser_rx_formats,
        )
        offered = sdp.offered_pcm_formats(offer)
        self.assertLessEqual(len(offered), 12)
        self.assertEqual(len({fmt.payload_type for fmt in offered}), len(offered))
        events = sdp.offered_dtmf_formats(offer)
        self.assertEqual(len({fmt.payload_type for fmt in events}), len(events))
        self.assertTrue(all(fmt.events == frozenset(range(16)) for fmt in events))
        client = sip_client.SipCallClient(local_ip="192.168.1.10", local_name="HA",
            local_sip_port=5060, local_rtp_port=40020)
        client.dialog_ids = sip.SipDialogIds(call_id="complete-request-budget", local_tag="local",
            remote_tag="", cseq=1, branch="z9hG4bK-complete-request")
        client._pending_request_uri = "sip:peer@192.0.2.20:5060"
        client._pending_remote_uri = client._pending_request_uri
        client._pending_local_uri = "sip:HA@192.168.1.10:5060"
        client._pending_contact_uri = client._pending_local_uri
        client._pending_invite_body = offer.encode()
        raw = client._build_pending_invite()
        message = sip.parse_message(raw)
        self.assertEqual(message.body, offer.encode())
        self.assertEqual(int(message.header("Content-Length")), len(message.body))
        self.assertLessEqual(len(raw), SIP_UDP_MAX_REQUEST_BYTES)
        exchange = InviteExchange.for_target("peer", "192.0.2.20", 5060, client._pending_request_uri, "UDP")
        exchange.request = raw
        # RFC 3261 sizes the complete request. The existing transport owner
        # covers reliable delivery and refused-TCP fallback, not an SDP-only cap.
        self.assertEqual(exchange.needs_tcp("UDP"), len(raw) > SIP_UDP_SAFE_REQUEST_BYTES)
        client.use_reused_signaling_flow(send=lambda _raw: True, responses=asyncio.Queue(),
            close=lambda: None, udp_next_hop=("192.0.2.20", 5060))
        registered_flow = client._reused_flow_send
        self.assertIsNone(asyncio.run(client._prepare_invite_request_transport(exchange)))
        self.assertEqual(client.signaling_transport, "UDP")
        self.assertIs(client._reused_flow_send, registered_flow)
        asyncio.run(client.close())
        # An unconfigured codec policy preserves the input catalog order.
        # The explicit receiver preference is 20 ms; transmit quanta stay independent.
        self.assertEqual(offered[0].audio_format, audio_format.AudioFormat(8000, "s16le", 1, 20))
        self.assertIn(audio_format.AudioFormat(16000, "s16le", 1, 20),
                      [fmt.audio_format for fmt in offered])
        baseline=next(fmt for fmt in offered if (fmt.encoding,fmt.sample_rate,fmt.channels)==("L16",16000,1))
        peer=("v=0\r\no=- 1 1 IN IP4 192.0.2.2\r\ns=Independent 10 ms sender\r\n"
              "c=IN IP4 192.0.2.2\r\nt=0 0\r\n"
              f"m=audio 41000 RTP/AVP {baseline.payload_type}\r\n"
              f"a=rtpmap:{baseline.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n")
        selected=media_inputs.negotiate_answer_directional(peer,browser_tx_formats,browser_rx_formats,local_offer_sdp=offer)
        self.assertIsNotNone(selected)
        self.assertEqual((selected.send.frame_ms,selected.recv.frame_ms),(10,20))
        receiver=_load_intercom_module("core.media.rtp_audio_receiver").RtpAudioReceiver(selected.recv,selected.recv_formats)
        try:
            self.assertEqual(receiver.decode(baseline.payload_type,bytes(320)),[bytes(320)])
        finally:
            receiver.close()

    def test_ha_sip_profile_rejects_browser_only_sample_rates(self) -> None:
        offer = media_inputs.build_offer_directional(
            "192.168.1.48",
            "192.168.1.48",
            40020,
            [audio_format.AudioFormat(44100, "s16le", 1, 10)],
            [audio_format.AudioFormat(44100, "s16le", 1, 10)],
        )
        selected = media_inputs.negotiate_directional(
            offer,
            list(audio_format.HA_SIP_PCM_TX_FORMATS),
            list(audio_format.HA_SIP_PCM_RX_FORMATS),
        )
        self.assertIsNone(selected)

    def test_ha_sip_profile_keeps_esp_baseline_16k_16ms(self) -> None:
        baseline = audio_format.AudioFormat(16000, "s16le", 1, 16)
        offer = media_inputs.build_offer_directional(
            "192.168.1.48",
            "192.168.1.48",
            40020,
            [baseline],
            [baseline],
        )
        selected = media_inputs.negotiate_directional(
            offer,
            list(audio_format.HA_SIP_PCM_TX_FORMATS),
            list(audio_format.HA_SIP_PCM_RX_FORMATS),
        )
        self.assertIsNotNone(selected)
        self.assertEqual(selected.send.audio_format, baseline)

    def test_standard_multiformat_answer_keeps_asymmetric_preferences(self) -> None:
        from custom_components.voip_stack.core.audio_capabilities import HA_AUDIO_CAPABILITIES

        wide = audio_format.AudioFormat(48000, "s16le", 1, 10)
        narrow = audio_format.AudioFormat(16000, "s16le", 1, 20)
        offer = media_inputs.build_offer_directional("192.0.2.10", "192.0.2.10", 40000,
            [wide, narrow], [narrow, wide], local_capabilities=HA_AUDIO_CAPABILITIES)
        selected = media_inputs.negotiate_directional(offer,
            [narrow, wide], [wide, narrow], local_capabilities=HA_AUDIO_CAPABILITIES)
        self.assertIsNotNone(selected)
        # TX follows the peer first48k mapping; local RX remains independently48k.
        self.assertEqual((selected.send.sample_rate, selected.recv.sample_rate), (48000, 48000))
        answer = sdp.build_answer_directional("192.0.2.20", "192.0.2.20", 40002,
            selected.send, selected.recv, recv_formats=selected.recv_formats, remote_sdp=offer)
        self.assertNotIn("a=x-", answer)
        selected_by_ha = media_inputs.negotiate_answer_directional(answer, [wide, narrow], [narrow, wide],
            local_offer_sdp=offer, local_capabilities=HA_AUDIO_CAPABILITIES)
        self.assertIsNotNone(selected_by_ha)
        self.assertEqual((selected_by_ha.send.sample_rate, selected_by_ha.recv.sample_rate), (48000, 16000))
        self.assertEqual({fmt.sample_rate for fmt in selected_by_ha.recv_formats}, {16000, 48000})

    def test_sendrecv_offer_omits_a_mapping_missing_from_one_local_direction(self) -> None:
        wide = audio_format.AudioFormat(48000, "s16le", 1, 10)
        narrow = audio_format.AudioFormat(16000, "s16le", 1, 10)
        offer = media_inputs.build_offer_directional("192.0.2.10", "192.0.2.10", 40000,
            [wide, narrow], [narrow])
        self.assertEqual([fmt.sample_rate for fmt in sdp.offered_pcm_formats(offer)], [16000])
        self.assertNotIn("a=x-", offer)

    def test_sendrecv_offer_rejects_disjoint_actual_capabilities(self) -> None:
        wide = audio_format.AudioFormat(48000, "s16le", 1, 10)
        narrow = audio_format.AudioFormat(16000, "s16le", 1, 10)
        with self.assertRaises(sdp.SdpError):
            media_inputs.build_offer_directional("192.0.2.10", "192.0.2.10", 40000, [wide], [narrow])
