# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Common answer publication for one exact Call generation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .causes import TerminalReason
from .observations import CallState

if TYPE_CHECKING:
    from .registry import CallRegistryOperations
    from .session import CallSession


@dataclass(frozen=True, slots=True)
class AnswerCommitResult:
    """Whether the Call owner committed and its driver sent an acceptance."""

    committed: bool
    response_sent: bool
    reason: str = ""

    @property
    def terminal_reason(self) -> TerminalReason:
        return (TerminalReason.TRANSFER_FAILED if self.reason == "resource_transfer_failed"
            else TerminalReason.PROTOCOL_ERROR)


def claim_runtime_answer(
    runtime: CallRegistryOperations,
    session: CallSession,
    *,
    owner: str,
    caller: str = "",
    callee: str = "",
    route_kind: str = "",
    endpoint_id: str = "",
    source_endpoint_id: str = "",
    dest_endpoint_id: str | None = None,
    media_client_id: str = "",
) -> bool:
    """Publish common facts without marking a sibling or interpreting a dialog.

    An omitted destination preserves the winning participant. An explicit
    empty destination clears that role. Each driver confirms only its source.
    """
    claimed = runtime.transition(session.call_id, state=CallState.IN_CALL,
        owner=owner, caller=caller, callee=callee, route_kind=route_kind,
        expected_generation=session.generation, endpoint_id=endpoint_id,
        source_endpoint_id=source_endpoint_id, dest_endpoint_id=dest_endpoint_id,
        media_client_id=media_client_id)
    return claimed is session
