"""Admit SDES for the selected TLS trunk and bind keys to its media sections."""

from __future__ import annotations

import ssl
from asyncio import StreamWriter
from enum import StrEnum

from ...core.media.srtp import SrtpUnavailable, SrtpWire
from .srtp_sdp import PreparedSdes, RemoteSdesOffer, SdesError, SdesNegotiator, SdesOffer


class TrunkMediaSecurity(StrEnum):
    RTP = "rtp"
    SDES_REQUIRED = "sdes_required"


def validated_media_security(value: str, transport: str) -> TrunkMediaSecurity:
    mode = TrunkMediaSecurity(value)
    if mode is TrunkMediaSecurity.SDES_REQUIRED and transport.upper() != "TLS":
        raise SdesError("SRTP key exchange requires a TLS trunk")
    return mode


def verified_tls_stream(writer: StreamWriter | None) -> bool:
    if writer is None or writer.is_closing():
        return False
    tls = writer.get_extra_info("ssl_object")
    return bool(tls is not None and tls.context.verify_mode == ssl.CERT_REQUIRED
                and tls.context.check_hostname and tls.getpeercert(binary_form=True))


def admit_trunk_srtp(mode: str, *, signaling_transport: str, tls_verified: bool) -> SdesNegotiator | None:
    if validated_media_security(mode, signaling_transport) is TrunkMediaSecurity.RTP:
        return None
    if not tls_verified:
        raise SdesError("SRTP key exchange requires an authenticated TLS connection")
    try:
        import pylibsrtp  # noqa: F401
    except (ImportError, OSError):
        raise SrtpUnavailable("The SRTP media backend is unavailable") from None
    return SdesNegotiator()


def wire_for_media(
    owner: SdesNegotiator | None, description: SdesOffer | RemoteSdesOffer | PreparedSdes | None, kind: str,
) -> SrtpWire | None:
    if owner is None:
        return None
    if description is None:
        raise SdesError("The secure media leg has no key exchange")
    active = [section.index for section in description.media if section.kind == kind and section.port]
    if not active:
        return None
    if len(active) != 1:
        raise SdesError("The secure media leg has ambiguous media sections")
    return owner.wire_for(active[0])
