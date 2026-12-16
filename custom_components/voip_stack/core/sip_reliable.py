# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""RFC 3262 response sequencing shared by both original SIP dialog roles."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping

from . import sip


@dataclass(frozen=True, slots=True)
class ReliableProvisional:
    remote_tag: str
    invite_cseq: sip.SipCSeq
    rseq: int

    @property
    def key(self) -> tuple[str, int]:
        return self.remote_tag, self.invite_cseq.number

    @property
    def rack(self) -> str:
        return f"{self.rseq} {self.invite_cseq.number} {self.invite_cseq.method}"


def requires_prack(response: sip.SipMessage) -> bool:
    return (101 <= int(response.status_code or 0) < 200
            and "100rel" in sip.option_tags(response, "Require"))


def next_reliable_provisional(
    response: sip.SipMessage, acknowledged: Mapping[tuple[str, int], int],
) -> ReliableProvisional | None:
    """Return one new in-order response; ignore repeats and sequence gaps.

    The adapter records ``acknowledged[item.key] = item.rseq`` only after the
    owned PRACK transaction succeeds. Parsing and sequence admission are common;
    transports and media preparation remain with their existing owners.
    """
    if not requires_prack(response):
        return None
    try:
        rseq = int(response.header("RSeq"))
        invite_cseq = sip.parse_cseq(response.header("CSeq"))
        remote_tag = sip.extract_tag(response.header("To"))
    except (TypeError, ValueError) as error:
        raise sip.SipError("Invalid reliable provisional response") from error
    if not 1 <= rseq <= 0xFFFFFFFF or not remote_tag or invite_cseq.method != "INVITE":
        raise sip.SipError("Invalid reliable provisional response")
    item = ReliableProvisional(remote_tag, invite_cseq, rseq)
    previous = acknowledged.get(item.key)
    if previous is not None and rseq != previous + 1:
        return None
    return item
