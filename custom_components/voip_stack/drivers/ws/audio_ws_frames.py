# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Audio frame decoding, source tracking and browser capture playout."""

from dataclasses import dataclass
import logging

from ...core import rtp

_LOGGER = logging.getLogger("custom_components.voip_stack.audio_ws_view")


@dataclass(frozen=True, slots=True)
class DeferredAudioFrames:
    receiver: object
    frames: tuple[bytes, ...]
    gap_ms: float


class BrowserAudioReceiver:
    """Track the RTP peer and continuity of audio delivered to the browser."""

    def __init__(self, remote_host, remote_port):
        self.reset(remote_host, remote_port)

    def reset(self, remote_host, remote_port):
        self.remote_host = str(remote_host)
        self.remote_port = int(remote_port)
        self.source = None
        self.ssrc = None
        self.received_format = None
        self.logged_first = False

    def decode(
        self,
        data,
        addr,
        session,
        *,
        decoder,
        encoder,
        dtmf_decoder,
        dtmf_send_lock,
        counters,
    ):
        """Return the decoded frames and silence-resume marker for an accepted packet."""
        if str(addr[0]) not in {self.remote_host, str(getattr(session, "remote_rtp_host", "")),
                                str(getattr(session, "signaling_host", ""))}:
            counters["drop_addr"] += 1
            return None
        packet = rtp.parse_packet(data)
        if (
            dtmf_decoder is not None
            and dtmf_decoder.accepts(packet.payload_type)
        ):
            report = dtmf_decoder.decode_report(data)
            from ...core.dtmf import observe_validated_event
            observe_validated_event(getattr(session, "audio_rtcp", None), dtmf_decoder)
            digit = report.digit if report is not None and report.first else ""
            if report is not None and report.shared_audio:
                if report.source_changed:
                    decoder.reset_source()
                decoder.observe_non_audio_sequence(packet.sequence)
                self.ssrc = report.ssrc
                self.source = (str(addr[0]), int(addr[1]))
                self.remote_host, self.remote_port = self.source
            if (
                digit
                and session.on_dtmf is not None
            ):
                session.on_dtmf(digit)
                counters["dtmf_rx_events"] += 1
            return None
        if not self.logged_first:
            _LOGGER.debug(
                "Browser phone RTP RX first packet call_id=%s from=%s:%s payload_type=%s expected=%s bytes=%d",
                session.call_id,
                addr[0],
                addr[1],
                packet.payload_type,
                session.recv_format.payload_type,
                len(data),
            )
            self.logged_first = True
        received_format = decoder.format_for(packet.payload_type)
        if received_format is None:
            counters["drop_payload_type"] += 1
            return None
        if session.local_audio_direction not in {"recvonly", "sendrecv"}:
            counters["drop_direction"] += 1
            return None
        try:
            frames = decoder.decode_rtp(packet,
                normalize_frames=decoder.requires_fixed_input(received_format))
        except rtp.RtpError as err:
            counters["drop_payload_size"] += 1
            _LOGGER.debug("Browser phone RTP RX oversized audio drop: %s", err)
            return None
        if not decoder.last_packet_accepted:
            return None
        self.source = (str(addr[0]), int(addr[1]))
        self.ssrc = decoder.source_ssrc
        self.received_format = received_format
        self.remote_host, self.remote_port = self.source
        remote_silence_resume = decoder.last_gap_ms > received_format.frame_ms * 2
        if not dtmf_send_lock.locked() and encoder.follow_received(received_format):
            _LOGGER.debug(
                "SIP audio TX follows negotiated RX codec call_id=%s tx=%s",
                session.call_id,
                encoder.fmt.wire_token(),
            )
        counters["rtp_rx"] += 1
        counters["rtp_rx_bytes"] += len(data)
        return frames, remote_silence_resume
