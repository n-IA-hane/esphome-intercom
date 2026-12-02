"""SIP signaling adapter shared by every complete outgoing dial attempt."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

from .core.sip import sip_default_port
from .dial_fork import DialDisposition, DialOutcome, dial_outcome
from .ringing_policy import wait_for_ringing_result

if TYPE_CHECKING:
    from .outbound_attempts import OutboundLeg


async def async_dial_outbound_leg(
    attempt: OutboundLeg,
    *,
    display_name: str | None = None,
    invite_timeout: float = 8.0,
    ringing_timeout: float | None = None,
    deadline_from_invite: bool = False,
    answer_mode: str = "",
    audio_direction: str = "sendrecv",
    on_state: Callable[[str], None] | None = None,
) -> DialOutcome:
    """Drive INVITE and final answer while the caller owns the candidate.

    Forks own arbitration, cancellation and close; SipCallClient owns protocol
    transactions. This adapter is the sole complete-attempt signaling loop.
    A finite ringing budget can start at the first response or the actual
    INVITE send (paging). None means unlimited, never a hidden default.
    """
    client, uri = attempt.client, attempt.uri
    if on_state is not None:
        on_state("calling")
    result = await client.invite(
        target=uri.user or attempt.member,
        target_display_name=attempt.member if display_name is None else display_name,
        remote_host=uri.host,
        remote_sip_port=sip_default_port(uri),
        request_uri=str(uri),
        timeout=invite_timeout,
        **({"answer_mode": answer_mode, "audio_direction": audio_direction}
           if answer_mode or audio_direction != "sendrecv" else {}),
    )
    if result in {"ringing", "calling", "remote_ringing"}:
        if on_state is not None:
            on_state("remote_ringing")
        remaining = ringing_timeout
        if deadline_from_invite and remaining is not None:
            remaining = max(0.0, client.invite_sent_at + remaining - asyncio.get_running_loop().time())
        result = await wait_for_ringing_result(client, remaining)
    if result == "in_call" and client.dialog is None:
        outcome = DialOutcome(DialDisposition.PROTOCOL_ERROR, 500, "protocol_error")
    else:
        outcome = dial_outcome(result, sip_status=client.last_sip_status_code,
                               response_reason=getattr(client, "last_sip_reason", ""))
    if on_state is not None:
        on_state(outcome.reason)
    return outcome
