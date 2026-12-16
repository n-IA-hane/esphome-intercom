# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Transactional ownership boundary for final inbound SIP answers."""

from __future__ import annotations
from ...pbx.call.causes import TerminalReason
from ...pbx.call.answer import AnswerCommitResult, claim_runtime_answer


from collections.abc import Callable
import logging
from typing import TYPE_CHECKING, Protocol, TypeAlias

from ...pbx.call.session import AsyncCloser, CallToken, CleanupStage, CallSession, ManagedResource, SessionHandoff
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.phases import LegPhase
from ...pbx.call.observations import CallState
from ...core.task_cleanup import run_cleanup

if TYPE_CHECKING:
    from ...pbx.runtime.registry import CallRegistry
    from .sip_server_state import SipInvite


_LOGGER = logging.getLogger(__name__)

SendFinalResponse: TypeAlias = Callable[[int, str, str], bool]
ClaimAnswer: TypeAlias = Callable[[], bool]


class RuntimeFinalSender(Protocol):
    def __call__(self, call_id: str, status: int, reason: str, /, *,
                 answer_sdp: str, expected_generation: int,
                 media_contract: SipInvite | None = None) -> bool: ...


class _AnswerClaimRejected(Exception):
    """Abort state mutation before transferring resources or sending success."""


def bind_final_response(
    send: RuntimeFinalSender,
    token: CallToken,
    media_contract: SipInvite | None = None,
) -> SendFinalResponse:
    """Bind the common HA final-response adapter once."""

    return lambda status, reason, sdp: bool(
        send(
            token.call_id,
            status,
            reason,
            answer_sdp=sdp,
            expected_generation=token.generation,
            **({"media_contract": media_contract} if media_contract is not None else {}),
        )
    )


class AnswerTransaction:
    """Prepare media first, then atomically claim and answer one live call."""

    def __init__(
        self,
        session: CallSession,
        send_final_response: SendFinalResponse,
    ) -> None:
        self.session = session
        self.token: CallToken = session.token
        self._send_final_response = send_final_response
        self._prepared: list[ManagedResource] = []
        self._finished = False

    def add_resource[Value](
        self,
        name: str,
        value: Value,
        closer: AsyncCloser,
        *,
        stage: CleanupStage = CleanupStage.RESERVATION,
    ) -> Value:
        if self._finished:
            raise RuntimeError("answer transaction has already finished")
        if not str(name or "").strip():
            raise ValueError("resource name must not be empty")
        self._prepared.append(ManagedResource(str(name), value, closer, stage))
        return value

    async def rollback(self, reason: str) -> None:
        """Release every still-prepared resource in reverse ownership order."""

        if self._finished:
            return
        self._finished = True

        async def _rollback() -> None:
            for resource in reversed(self._prepared):
                try:
                    await resource.close(reason)
                except BaseException:
                    _LOGGER.debug(
                        "Inbound answer rollback failed resource=%s call_id=%s",
                        resource.name,
                        self.session.call_id,
                        exc_info=True,
                    )
            self._prepared.clear()

        await run_cleanup(_rollback, name=f"voip-answer-rollback-{self.session.call_id}")

    async def commit(
        self,
        answer_sdp: str,
        *,
        claim: ClaimAnswer,
        status: int = 200,
        reason: str = "OK",
        response_already_sent: bool = False,
    ) -> AnswerCommitResult:
        """Publish only the completed answer or its completed compensation."""
        with self.session.defer_state_notifications():
            return await self._commit(
                answer_sdp, claim=claim, status=status, reason=reason,
                response_already_sent=response_already_sent,
            )

    async def _commit(
        self,
        answer_sdp: str,
        *,
        claim: ClaimAnswer,
        status: int = 200,
        reason: str = "OK",
        response_already_sent: bool = False,
    ) -> AnswerCommitResult:
        """Claim without yielding, transfer resources, then send final response."""

        if self._finished:
            raise RuntimeError("answer transaction has already finished")
        if not self.session.owns(self.token):
            await self.rollback("stale_call")
            return AnswerCommitResult(False, False, "stale_call")

        prepared = tuple(self._prepared)
        prepared_names = [resource.name for resource in prepared]
        owned_names = {resource.name for resource in self.session.resources}
        if len(prepared_names) != len(set(prepared_names)) or any(
            name in owned_names for name in prepared_names
        ):
            await self.rollback("resource_conflict")
            return AnswerCommitResult(False, False, "resource_conflict")

        # No await is allowed between the generation check, authoritative
        # state claim, resource transfer, and final response.  This makes the
        # sequence atomic relative to asyncio termination callbacks.
        try:
            with SessionHandoff(self.session.state_runtime, self.session):
                claimed = (
                    claim()
                    if response_already_sent and self.session.answer_committed
                    else self.session.claim_answer(self.token, claim)
                )
                if not claimed or not self.session.owns(self.token):
                    raise _AnswerClaimRejected
        except _AnswerClaimRejected:
            await self.rollback("stale_call")
            return AnswerCommitResult(False, False, "stale_call")
        except Exception:
            _LOGGER.exception(
                "Inbound answer state claim failed call_id=%s",
                self.session.call_id,
            )
            await self.rollback("claim_failed")
            return AnswerCommitResult(False, False, "claim_failed")
        if not claimed or not self.session.owns(self.token):
            await self.rollback("stale_call")
            return AnswerCommitResult(False, False, "stale_call")

        self._prepared.clear()
        transferred: list[ManagedResource] = []
        try:
            for resource in prepared:
                self.session.add_resource(
                    resource.name,
                    resource.value,
                    resource.closer,
                    stage=resource.stage,
                )
                transferred.append(resource)
        except Exception:
            _LOGGER.exception(
                "Inbound answer resource transfer failed call_id=%s",
                self.session.call_id,
            )
            for resource in transferred:
                self.session.release_resource(resource.name, value=resource.value)
            self._prepared.extend(prepared)
            await self.rollback("resource_transfer_failed")
            await self.session.terminate(TerminationIntent(TerminalReason.TRANSFER_FAILED, detail='resource_transfer_failed'))
            return AnswerCommitResult(False, False, "resource_transfer_failed")
        self._finished = True
        if response_already_sent:
            return AnswerCommitResult(True, False)
        try:
            response_sent = bool(
                self._send_final_response(int(status), str(reason), str(answer_sdp))
            )
        except Exception:
            _LOGGER.exception(
                "Inbound final response failed call_id=%s",
                self.session.call_id,
            )
            response_sent = False
        if response_sent:
            return AnswerCommitResult(True, True)

        await self.session.terminate(TerminationIntent(TerminalReason.PROTOCOL_ERROR, detail='final_response_failed'))
        return AnswerCommitResult(False, False, "final_response_failed")


async def async_commit_answer(
    session: CallSession,
    answer_sdp: str,
    *,
    claim: ClaimAnswer,
    send_final_response: SendFinalResponse,
    response_already_sent: bool = False,
) -> AnswerCommitResult:
    """Commit one answer through the session generation owner."""

    transaction = AnswerTransaction(session, send_final_response)
    return await transaction.commit(
        answer_sdp, claim=claim, response_already_sent=response_already_sent
    )


def confirm_existing_caller_leg(runtime: CallRegistry, session: CallSession, wire_call_id: str) -> None:
    """Confirm only the existing source SIP leg inside the answer claim."""
    leg = session.legs.get(wire_call_id)
    if (leg is not None and leg.role == "caller" and leg.sip_call_id == wire_call_id
            and leg.endpoint_id == session.participants.source_endpoint_id
            and leg.phase in {LegPhase.NEW, LegPhase.INVITING, LegPhase.RINGING}):
        runtime.observe_leg(session.call_id, leg, role=leg.role,
            state=CallState.IN_CALL.value, generation=session.generation)


async def async_commit_runtime_answer(
    runtime: CallRegistry,
    call_id: str,
    answer_sdp: str,
    *,
    send_final_response: RuntimeFinalSender,
    owner: str,
    caller: str = "",
    callee: str = "",
    route_kind: str = "",
    endpoint_id: str = "",
    source_endpoint_id: str = "",
    dest_endpoint_id: str | None = None,
    media_client_id: str = "",
    response_already_sent: bool = False,
    media_contract: SipInvite | None = None,
) -> AnswerCommitResult:
    """Atomically publish and signal one ordinary runtime answer."""

    session = runtime.get_session(call_id)
    if session is None:
        return AnswerCommitResult(False, False, "stale_call")
    if media_contract is None:
        media_contract = runtime.artifact_for(call_id, "caller_invite")
    def claim() -> bool:
        if not claim_runtime_answer(runtime, session, owner=owner, caller=caller,
                callee=callee, route_kind=route_kind, endpoint_id=endpoint_id,
                source_endpoint_id=source_endpoint_id, dest_endpoint_id=dest_endpoint_id,
                media_client_id=media_client_id):
            return False
        confirm_existing_caller_leg(runtime, session, session.call_id)
        return True

    return await async_commit_answer(
        session,
        answer_sdp,
        claim=claim,
        send_final_response=bind_final_response(
            send_final_response,
            session.token,
            media_contract,
        ),
        response_already_sent=response_already_sent,
    )
