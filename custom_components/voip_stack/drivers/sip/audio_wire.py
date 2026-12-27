# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Lossless descriptions for the private audio channel. No SDP is negotiated here."""

from dataclasses import asdict, replace

from ...core.audio_format import AudioFormat
from ...core.media.audio_contract import LocalAudioContract
from ...core.sdp_types import RtpDtmfDirection, RtpDtmfFormat, RtpPcmFormat


def pcm_fields(fmt):
    return fmt.sample_rate, fmt.pcm_format, fmt.channels, fmt.frame_ms


def pcm_format(fields):
    return AudioFormat(*fields)


def _events(fmt):
    return RtpDtmfFormat(fmt["payload_type"], fmt["sample_rate"], frozenset(fmt["events"])) if fmt else None


def _plain(values):
    return {key: sorted(value) if isinstance(value, frozenset) else value for key, value in values}


def describe(contract):
    # The worker needs only the already negotiated contract. In particular
    # never forward SIP bodies, identity headers or credentials to the child.
    return asdict(replace(contract, remote_sdp=""), dict_factory=_plain)


def contract_from(fields):
    desc = dict(fields)
    desc["dtmf_events"] = frozenset(desc["dtmf_events"])
    for direction in ("send", "recv"):
        key = direction + "_format"
        desc[key] = RtpPcmFormat(**desc[key])
        desc[key+"s"] = tuple(RtpPcmFormat(**v) for v in desc[key+"s"])
        key = direction + "_dtmf_formats"
        desc[key] = tuple(_events(v) for v in desc[key])
    if dtmf := desc.get("dtmf_direction"):
        desc["dtmf_direction"] = RtpDtmfDirection(
            _events(dtmf["send"]), _events(dtmf["recv"]),
            tuple(_events(v) for v in dtmf["send_formats"]),
            tuple(_events(v) for v in dtmf["recv_formats"]),
        )
    return LocalAudioContract(**desc)


_RELAY_FIELDS = (
    "forwarded", "dropped", "drop_connection_hold", "debug_capture_dropped_writes",
    "left_to_right_passthrough", "right_to_left_passthrough",
    "left_rx_packets", "right_rx_packets", "left_tx_packets", "right_tx_packets",
    "left_rx_bytes", "right_rx_bytes", "left_tx_bytes", "right_tx_bytes",
    "left_dtmf_tx_events", "right_dtmf_tx_events",
)


def relay_fields(route):
    """Project both directions together, including the actual admitted mappings."""
    fields = {name: getattr(route, name) for name in _RELAY_FIELDS}
    for direction in ("left_to_right", "right_to_left"):
        clock = getattr(route, direction + "_clock")
        fields[direction] = (asdict(clock.source_format) if clock.source_format else None,
                             clock.encoded_operation)
    return fields


def update_relay(owner, bridge):
    """Refresh diagnostics only. Timers, packetizers and RTP queues stay in the worker."""
    for name in _RELAY_FIELDS:
        setattr(owner, name, bridge[name])
    for direction in ("left_to_right", "right_to_left"):
        clock = getattr(owner, direction + "_clock")
        source, clock.encoded_operation = bridge[direction]
        clock.source_format = RtpPcmFormat(**source) if source else None
