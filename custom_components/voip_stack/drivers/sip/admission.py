# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate PBX admission and pending work into initial SIP responses."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from ...pbx.call.causes import TerminalReason
from ...pbx.plan.plan import ApplicationDisposition, ApplicationResult, RINGING_APPLICATIONS, RouteLaunch
from ...pbx.plan.routing import RouteAction, RouteDecision, RouteReason
from ...pbx.call.route_selection import RouteChoice
from ...pbx.plan.targets import TargetRefusal, phone_refusal, route_rejection_cause
from ...pbx.dial.pickup_admission import PickupError, PickupRefusal
from .sip_server_state import SipInvite, SipInviteResult


if TYPE_CHECKING:
    from ...pbx.account.phone_endpoint import PhoneEndpoint
    from ...pbx.bridge.pickup_connection import PreparedIncomingPickup


_ADMISSION_RESPONSE = {
    TerminalReason.FORBIDDEN: (403, "Forbidden"),
    TerminalReason.NOT_FOUND: (404, "Not Found"),
    TerminalReason.AMBIGUOUS_DESTINATION: (485, "Ambiguous"),
    TerminalReason.BUSY: (486, "Busy Here"),
    TerminalReason.DND: (486, "Busy Here"),
    TerminalReason.CANCELLED: (487, "Request Terminated"),
    TerminalReason.DECLINED: (603, "Decline"),
    TerminalReason.MEDIA_INCOMPATIBLE: (488, "Not Acceptable Here"),
    TerminalReason.INVALID_INPUT: (400, "Bad Request"),
    TerminalReason.PROTOCOL_ERROR: (500, "Server Internal Error"),
    TerminalReason.APPLICATION_FAILED: (503, "Service Unavailable"),
}


def refuse_invite(cause: TerminalReason, *, detail: str = "") -> SipInviteResult:
    status, reason = _ADMISSION_RESPONSE.get(cause, (480, "Temporarily Unavailable"))
    return SipInviteResult(status, reason, decline_reason=detail)


def pending_invite(*, ringing: bool, defer_final: bool = True) -> SipInviteResult:
    if ringing:
        return SipInviteResult(180, "Ringing", defer_final=defer_final)
    return SipInviteResult(100, "Trying", defer_final=defer_final)


def application_sip_result(result: ApplicationResult | RouteLaunch) -> SipInviteResult:
    if isinstance(result, RouteLaunch):
        return pending_invite(ringing=False)
    if result.disposition is not ApplicationDisposition.REFUSED:
        # Do not synthesize a ringing phone while a local service prepares
        # its answer. The listener already owns the pending 100 Trying.
        return pending_invite(ringing=result.application is not None
                              and result.application.owner in RINGING_APPLICATIONS)
    detail = result.detail or result.cause.value
    if result.cause is TerminalReason.AMBIGUOUS_DESTINATION:
        # Application admission reports a locally unavailable destination.
        # The Plan's ambiguous-address response applies to initial routing.
        return SipInviteResult(480, "Temporarily Unavailable", decline_reason=detail)
    return refuse_invite(result.cause, detail=detail)


def target_failure_response(failure: TargetRefusal) -> SipInviteResult:
    return refuse_invite(failure.cause, detail=failure.detail or failure.cause.value)


def phone_refusal_response(endpoint: PhoneEndpoint | None, call_id: str) -> SipInviteResult | None:
    failure = phone_refusal(endpoint, call_id)
    return target_failure_response(failure) if failure is not None else None


def route_refusal_response(decision: RouteDecision) -> SipInviteResult | None:
    if decision.action is not RouteAction.REJECT:
        return None
    cause = route_rejection_cause(decision)
    if decision.reason is RouteReason.TRUNK_UNAVAILABLE:
        return SipInviteResult(503, "Service Unavailable", decline_reason=decision.reason.value)
    return refuse_invite(cause, detail=decision.reason.value)

def pickup_rejection(error: Exception) -> SipInviteResult:
    if isinstance(error, PickupError) and error.refusal is PickupRefusal.BUSY:
        return refuse_invite(TerminalReason.BUSY)
    if isinstance(error, OSError):
        return SipInviteResult(503, "Temporarily Unavailable")
    return refuse_invite(TerminalReason.UNAVAILABLE)


def accepted_pickup(
    invite: SipInvite, answer: str, prepared: PreparedIncomingPickup, *,
    commit: Callable[[], Awaitable[None]], validate: Callable[[], None],
    connected_name: str, connected_user: str,
) -> SipInviteResult:
    """Bind the negotiated response to the exact staged pickup."""
    return SipInviteResult(
        200, "OK", answer_sdp=answer, media_contract=invite, commit=commit,
        rollback=prepared.rollback, finalize=prepared.finalize, validate=validate,
        connected_identity_name=connected_name, connected_identity_user=connected_user,
    )


def delayed_offer_accepted(invite: SipInvite) -> SipInviteResult:
    return SipInviteResult(200, "OK", media_contract=invite)


def ambiguous_trunk_source() -> SipInviteResult:
    return SipInviteResult(403, "Ambiguous trunk source")


def automation_rejection(*, route: RouteChoice) -> SipInviteResult | None:
    """Preserve explicitly configured status and phrase for a terminal override."""
    causes = {
        "busy": TerminalReason.BUSY,
        "cancel": TerminalReason.CANCELLED,
        "decline": TerminalReason.DECLINED,
    }
    cause = causes.get(route.action)
    if cause is None:
        return None
    status, reason = _ADMISSION_RESPONSE[cause]
    detail = cause.value
    if cause is TerminalReason.DECLINED and route.decline_reason:
        detail = route.decline_reason
    return SipInviteResult(route.status or status, route.reason or reason, decline_reason=detail)
