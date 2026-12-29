# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Timing metadata for the Baseline stream produced by the local encoder."""

from __future__ import annotations

from functools import lru_cache


def _timing_offset(bits: str) -> int | None:
    """Locate num_units_in_tick in a progressive Baseline SPS (H.264 7.3.2.1, E.1)."""
    pos = 32  # NAL header, profile, constraints and level

    def ue() -> int:
        nonlocal pos
        start = bits.index("1", pos)
        pos = start + 1 + start - pos
        return int(bits[start:pos], 2) - 1

    def flag() -> bool:
        nonlocal pos
        pos += 1
        return bits[pos - 1] == "1"

    ue()  # seq_parameter_set_id
    ue()  # log2_max_frame_num_minus4
    order = ue()
    if order == 0:
        ue()
    elif order != 2:
        return None
    ue()  # max_num_ref_frames
    pos += 1
    ue()  # width
    ue()  # height
    if not flag():  # frame_mbs_only_flag
        return None
    pos += 1
    if flag():  # frame cropping
        for _ in range(4):
            ue()
    if not flag():  # vui_parameters_present_flag
        return None
    if flag():  # aspect ratio and optional extended SAR
        pos += 40 if bits[pos:pos + 8] == "11111111" else 8
    if flag():  # overscan
        pos += 1
    if flag():  # video signal and optional colour description
        pos += 4
        if flag():
            pos += 24
    if flag():  # chroma locations
        ue()
        ue()
    if not flag() or pos + 64 >= len(bits):  # timing_info_present_flag
        return None
    return pos


@lru_cache(maxsize=32)
def _encoder_sps(nal: bytes) -> bytes:
    """Use an equivalent clock ratio without changing picture rate or colour.

    Some RTP decoders remove two bytes from a run of zeros in
    the VUI clock. Scale both 32-bit fields together, preserving their ratio.
    Only the local encoder's integer clock needs this representation.
    """
    if nal[1:2] != b"\x42" or b"\x00\x00\x03\x00" not in nal:
        return nal
    rbsp = nal.replace(b"\x00\x00\x03", b"\x00\x00")
    bits = "".join(f"{byte:08b}" for byte in rbsp)
    try:
        pos = _timing_offset(bits)
    except (ValueError, IndexError):
        return nal
    if pos is None or int(bits[pos:pos + 32], 2) != 1:
        return nal
    scale = int(bits[pos + 32:pos + 64], 2) * 1000
    if not 0 < scale < 1 << 32:
        return nal
    bits = bits[:pos] + f"{1000:032b}{scale:032b}" + bits[pos + 64:]
    escaped = bytearray()
    for byte in int(bits, 2).to_bytes(len(rbsp), "big"):
        if byte <= 3 and escaped.endswith(b"\x00\x00"):
            escaped.append(3)
        escaped.append(byte)
    return bytes(escaped) if len(escaped) <= len(nal) else nal


def encoder_h264_payload(payload: bytes) -> bytes:
    """x264 emits the SPS alone or first in an RFC 6184 STAP-A packet."""
    if not payload:
        return payload
    kind = payload[0] & 31
    if kind == 7 and len(payload) <= 128:
        return _encoder_sps(payload)
    if kind == 24 and len(payload) >= 4 and payload[3] & 31 == 7:
        size = int.from_bytes(payload[1:3], "big")
        if 0 < size <= min(128, len(payload) - 3):
            sps = payload[3:3 + size]
            updated = _encoder_sps(sps)
            if updated != sps:
                return payload[:1] + len(updated).to_bytes(2, "big") + updated + payload[3 + size:]
    return payload
