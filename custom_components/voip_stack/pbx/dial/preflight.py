# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Account preflight before a candidate acquires its endpoint claim."""

from __future__ import annotations

from ..account.phone_endpoint import PhoneEndpoint
from ..call.causes import TerminalReason
from ..plan.targets import phone_refusal
from .offers import DialDisposition


def endpoint_preflight_disposition(
    endpoint: PhoneEndpoint | None, *, call_id: str,
) -> DialDisposition | None:
    failure = phone_refusal(endpoint, call_id, availability_precedes_busy=True)
    if failure is None:
        return None
    if failure.cause is TerminalReason.DND:
        return DialDisposition.DND
    if failure.cause is TerminalReason.BUSY:
        return DialDisposition.BUSY
    return DialDisposition.UNAVAILABLE
