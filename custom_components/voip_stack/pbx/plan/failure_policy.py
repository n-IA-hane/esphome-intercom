# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Select an account fallback from the accepted result of a dial attempt."""

from __future__ import annotations

from ..call.causes import TerminalReason
from ..account.phone_policy import PhoneDestination
from .ringing_policy import AccountRingingPolicy


def phone_failure_for_cause(endpoint: AccountRingingPolicy | None, cause: TerminalReason) -> PhoneDestination | None:
    """Keep no-answer, busy and unreachable policies distinct from media errors.

    The driver translates its protocol result into a canonical cause before
    entering this policy. Diagnostic text and transport status never select a
    destination here.
    """
    if not isinstance(cause, TerminalReason):
        raise TypeError("phone fallback requires a canonical terminal cause")
    if endpoint is None:
        return None
    if cause in {TerminalReason.NO_ANSWER, TerminalReason.TIMEOUT}:
        return endpoint.policy.no_answer
    if cause in {TerminalReason.BUSY, TerminalReason.DND}:
        return endpoint.policy.busy
    if cause in {TerminalReason.UNAVAILABLE, TerminalReason.TRANSPORT_UNREACHABLE}:
        return endpoint.policy.unavailable
    return None
