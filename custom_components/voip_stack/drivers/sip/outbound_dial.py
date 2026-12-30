# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One outgoing attempt owner, with observable progress and final result.

SipCallClient owns the wire transaction, including provisional SDP and CANCEL /
late-200 handling. This driver owns the application attempt and its deadline.
Consumers publish progress, select fallback and connect the answered media;
they never start another INVITE or final-response waiter.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import TYPE_CHECKING

from ...core.sip import sip_default_port
from ...core.sip_transaction import DEFAULT_SIP_INVITE_TIMEOUT
from ...core.task_runtime import create_deferred_task
from ...pbx.dial.dial_fork import DialDisposition, DialOutcome
from .outcomes import dial_outcome
from .sip_client_types import _is_invite_progress_response
from ...pbx.call.observations import CallState, terminal_observation

if TYPE_CHECKING:
    from ...core.sip import SipUri
    from .outbound_attempts import OutboundLeg
    from .sip_client import SipCallClient


_LOGGER = logging.getLogger(__name__)
_PROVISIONAL = frozenset({"ringing", "calling", "remote_ringing", "progress"})


def expired_invite(client: SipCallClient) -> DialOutcome:
    """Use the same transaction evidence at both the wire and fork deadlines."""
    # A 100 only acknowledges the next hop. The same 1xx indications that
    # open the normal answer wait qualify as progress on a shared deadline.
    status = getattr(client, "invite_progress_status", 0)
    if _is_invite_progress_response(status):
        return dial_outcome("no_answer")
    return dial_outcome("unavailable" if status else "transport_unreachable")


class OutboundDial:
    """The result of one started attempt, owned by its existing call/candidate.

    ``initial_result`` is available as soon as the peer gives progress. The
    owner can publish its browser descriptor or inbound 180/183 and attach its
    lifecycle task before awaiting ``wait``. The SIP transaction continues to
    process early media and final responses throughout that interval.

    Final response observation is single-shot, even with multiple waiters.
    Cancellation belongs to the whole attempt, not to an independent observer;
    the existing call/candidate owner still closes transport and media leases.
    No background task is created until that owner starts observing the final
    result, so a failed publication cannot leave an unattached watcher behind.
    """

    def __init__(self, client: SipCallClient, initial_result: str, *,
                 ringing_deadline: float | None = None,
                 on_state: Callable[[str], None] | None = None) -> None:
        self.client = client
        self.initial_result = ("calling" if initial_result == "progress"
                               else "ringing" if initial_result in _PROVISIONAL else initial_result)
        self._deadline = ringing_deadline
        self._on_state = on_state
        self._task: asyncio.Task[DialOutcome] | None = None
        # Capture final wire diagnostics now; a later dialog operation must
        # not change the cause belonging to this INVITE.
        self._initial_outcome = (None if initial_result in _PROVISIONAL
                                 else self._outcome(initial_result))

    def _outcome(self, result: str) -> DialOutcome:
        if result == "in_call" and self.client.dialog is None:
            return DialOutcome(DialDisposition.PROTOCOL_ERROR)
        if result == self.initial_result == "timeout":
            return expired_invite(self.client)
        return dial_outcome(result,
            sip_status=self.client.last_sip_status_code,
            response_reason=getattr(self.client, "last_sip_reason", ""))

    async def _finish(self) -> DialOutcome:
        outcome = self._initial_outcome
        if outcome is None:
            if self.client.dialog is not None:
                result = "in_call"
            else:
                try:
                    # The absolute budget starts at progress or INVITE send,
                    # never at a delayed browser READY / consumer attachment.
                    async with asyncio.timeout_at(self._deadline) as budget:
                        result = await self.client.wait_for_final()
                except TimeoutError:
                    # An accepted answer wins a deadline race. The wire owner
                    # cancels any still-pending INVITE and retires a late 200.
                    if self.client.dialog is not None:
                        result = "in_call"
                    else:
                        self.client.request_cancel()
                        result = "no_answer" if budget.expired() else "timeout"
                except Exception:
                    _LOGGER.exception("SIP outgoing attempt failed while awaiting its final response")
                    self.client.request_cancel()
                    result = "error"
            outcome = self._outcome(result)
        if self._on_state is not None:
            self._on_state(CallState.IN_CALL if outcome.answered else terminal_observation(outcome.terminal_reason))
        return outcome

    async def wait(self) -> DialOutcome:
        """Join the one final result; cancelling the owner cancels the attempt."""
        if self._task is None:
            self._task = create_deferred_task(self._finish(), name="voip-outbound-attempt")
        try:
            return await self._task
        except asyncio.CancelledError:
            # Also covers cancellation before _finish was first scheduled.
            self.client.request_cancel()
            raise


async def async_start_outbound_dial(
    *,
    client: SipCallClient,
    uri: SipUri,
    member: str,
    display_name: str | None = None,
    invite_timeout: float = DEFAULT_SIP_INVITE_TIMEOUT,
    ringing_timeout: float | None = None,
    deadline_from_invite: bool = False,
    answer_mode: str = "",
    audio_direction: str = "sendrecv",
    on_state: Callable[[str], None] | None = None,
    on_progress: Callable[[int], Awaitable[None]] | None = None,
) -> OutboundDial:
    """Start once, returning on first progress without blocking for the answer.

    None and explicit zero mean unlimited application ringing. A positive
    budget is resolved by the caller's policy; the driver adds no default.
    Provisional SDP stays with the client's existing media update callback.
    """
    alerted = False

    async def provisional(status: int) -> None:
        nonlocal alerted
        if status == 180:
            if not alerted and on_state is not None:
                on_state("remote_ringing")
            alerted = True
        elif on_progress is not None:
            await on_progress(status)

    try:
        if on_state is not None:
            on_state("calling")
        result = await client.invite(
            target=uri.user or member,
            target_display_name=member if display_name is None else display_name,
            remote_host=uri.host,
            remote_sip_port=sip_default_port(uri),
            request_uri=str(uri),
            timeout=invite_timeout,
            on_progress=provisional,
            **({"answer_mode": answer_mode, "audio_direction": audio_direction}
               if answer_mode or audio_direction != "sendrecv" else {}),
        )
        deadline = None
        if result in _PROVISIONAL and ringing_timeout is not None and ringing_timeout > 0:
            started = (client.invite_sent_at if deadline_from_invite
                       else asyncio.get_running_loop().time())
            deadline = started + ringing_timeout
        if result in {"ringing", "calling", "remote_ringing"} and not alerted and on_state is not None:
            on_state("remote_ringing")
        return OutboundDial(client, result, ringing_deadline=deadline, on_state=on_state)
    except BaseException:
        client.request_cancel()
        raise


async def async_dial_outbound_leg(
    attempt: OutboundLeg,
    *,
    display_name: str | None = None,
    invite_timeout: float = DEFAULT_SIP_INVITE_TIMEOUT,
    ringing_timeout: float | None = None,
    deadline_from_invite: bool = False,
    answer_mode: str = "",
    audio_direction: str = "sendrecv",
    on_state: Callable[[str], None] | None = None,
) -> DialOutcome:
    """Run the same attempt through its final result for a fork candidate."""
    progress = getattr(attempt, "offer_progress", None)
    attempt.dial_attempt = await async_start_outbound_dial(
        client=attempt.client, uri=attempt.uri, member=attempt.member,
        display_name=(attempt.target_display_name if display_name is None else display_name),
        invite_timeout=invite_timeout,
        ringing_timeout=ringing_timeout, deadline_from_invite=deadline_from_invite,
        answer_mode=answer_mode, audio_direction=audio_direction, on_state=on_state,
        on_progress=progress.indicate if progress is not None else None)
    result = await attempt.dial_attempt.wait()
    if progress is not None:
        # A losing branch's SIP cleanup can wait for the rest of the fork.
        # Its provisional audio must stop at this final response.
        progress.release_progress_input()
    return result
