# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate an admitted media revision or refusal at the two SIP signaling boundaries."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from ...core.media.update import MediaUpdateRefusal, MediaUpdateResult
from ...core.task_cleanup import run_cleanup
from .sip_client_types import PreparedDialogMediaUpdate, SipDialog, SipMediaUpdatePending
from .sip_server_state import SipInvite, SipInviteResult, answered_media_contract


async def _discard_failed_translation(
    rollback: Callable[[], Coroutine[Any, Any, None]], failure: BaseException,
) -> None:
    try:
        await run_cleanup(rollback, name="sip-media-description-discard")
    except BaseException as cleanup_failure:
        raise BaseExceptionGroup("Media description and rollback failed", [failure, cleanup_failure]) from None


async def incoming_media_result(
    result: MediaUpdateResult[SipInvite], *, obsolete: Callable[[], bool] | None = None,
) -> SipInviteResult:
    if isinstance(result, MediaUpdateRefusal):
        if result is MediaUpdateRefusal.UNKNOWN_PARTICIPATION:
            return SipInviteResult(481, "Call/Transaction Does Not Exist")
        if result is MediaUpdateRefusal.NEGOTIATION_PENDING:
            return SipInviteResult(491, "Request Pending")
        return SipInviteResult(488, "Not Acceptable Here")
    try:
        return SipInviteResult(
            200, "OK", answer_sdp=result.answer_description, media_contract=result.contract,
            commit=result.commit, rollback=result.rollback, validate=result.validate,
            finalize=result.finalize, on_committed=result.on_committed,
            commit_accepted=result.commit_accepted, answer_media_endpoints=result.endpoints,
            _is_obsolete=obsolete,
        )
    except BaseException as error:
        await _discard_failed_translation(result.rollback, error)
        raise


async def outgoing_media_result(
    result: MediaUpdateResult[SipDialog],
) -> PreparedDialogMediaUpdate | None:
    """Adapt the media owner's refusal or accepted revision to the UAC callback."""
    if result is MediaUpdateRefusal.NEGOTIATION_PENDING:
        raise SipMediaUpdatePending
    if isinstance(result, MediaUpdateRefusal):
        return None
    try:
        actual = answered_media_contract(result.contract, result.answer_description)
        return PreparedDialogMediaUpdate(
            commit=result.commit, rollback=result.rollback, validate=result.validate,
            finalize=result.finalize, on_committed=result.on_committed,
            commit_accepted=result.commit_accepted, answer_media_endpoints=result.endpoints,
            media_contract=actual, answer_video_format=result.video_format, answer_video_rtp_port=result.video_port,
        )
    except BaseException as error:
        await _discard_failed_translation(result.rollback, error)
        raise
