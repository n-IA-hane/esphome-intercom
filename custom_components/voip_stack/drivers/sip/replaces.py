# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""RFC 3891 dialog matching and authorization at the SIP boundary.

The pending incoming transaction stages one permanent leg. Both incoming
Replaces and direct attended transfer use the same PBX membership exchange.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from ...core.sip_transfer import SipReplaces
from ...core.task_cleanup import async_wait_for_cleanup
from ...pbx.call.session import CallLeg, CallSession
from ...pbx.call.observations import CallState
from ...pbx.call.phases import LegKind, LegPhase
from ...pbx.bridge.participation import select_participant
from ...pbx.transfer import PreparedTransferConnection
from ...pbx.call.participation import stage_participation, discard_staged_participation
from .sip_listener import SipInvite, SipInviteResult
from . import calls as sip_calls


class ReplacementRejected(Exception):
    def __init__(self, status: int):
        self.status = status


class EarlyPickup(Protocol):
    """A matched early dialog submitted to the composed pickup ingress."""

    async def __call__(
        self, invite: SipInvite, target: str, *, call_id: str,
        generation: int, leg_id: str,
    ) -> SipInviteResult:
        """Apply the admitted intent after the driver validates RFC 3891 tags."""
        ...


@dataclass(slots=True)
class ReplacementGrant:
    """One REFER authorizes its opposite phone for the matching consultation."""

    original: CallSession
    consultation: CallSession
    endpoint_id: str
    replaces: SipReplaces
    pending_call_id: str = ""
    referring_driver: object = None

    @property
    def resource_name(self):
        return f"replacement_grant:{self.consultation.call_id}"

    def current(self):
        return any(item.name == self.resource_name and item.value is self
                   for item in self.consultation.resources)

    def release(self):
        if self.consultation.live:
            self.consultation.release_resource(self.resource_name, value=self)

    def attach(self):
        async def discard(_reason):
            pass
        self.consultation.add_resource(self.resource_name, self, discard)


def matching_invite(registry, servers, replaces):
    from .sip_leg_control import resolve_inbound_dialog

    server, _wire_id, _uri = resolve_inbound_dialog(registry, servers, replaces.call_id)
    lookup = getattr(server, "invite_for_replaces", None)
    return lookup(replaces) if callable(lookup) else None


def prepare_replacement_grant(calls, servers, call_id, target, source_client):
    """Authorize exact opposite and consultation participants for one REFER."""
    if target.replaces is None or matching_invite(calls, servers, target.replaces) is None:
        return None
    original = calls.control_session(call_id)
    consultation = calls.control_session(target.replaces.call_id)
    if original is None or consultation is None or not original.live or not consultation.live:
        raise ReplacementRejected(481)
    if not original.routing_permissions.permits_replacement(consultation.routing_permissions):
        raise ReplacementRejected(403)
    if target.replaces.early_only:
        raise ReplacementRejected(486)
    from .transfer import referring_participant
    try:
        operator = referring_participant(calls, original, call_id, source_client)
        retained = select_participant(original, peer_of=operator.leg_id)
        replaced = select_participant(consultation, leg_id=target.replaces.call_id)
    except RuntimeError as error:
        raise ReplacementRejected(481) from error
    if not operator.endpoint_id or operator.endpoint_id != replaced.endpoint_id:
        raise ReplacementRejected(403)
    if calls.resource_for(consultation.call_id, "replacement_grant") is not None:
        raise ReplacementRejected(491)
    grant = ReplacementGrant(original, consultation, retained.endpoint_id, target.replaces,
        referring_driver=operator.driver)
    grant.attach()
    return grant


async def prepare_replacement(
    registry, servers, invite, local_ip, *, pickup: EarlyPickup,
    has_document_source: Callable[[CallSession, str], bool],
):
    from .sip_leg_control import resolve_inbound_dialog

    client = sip_calls.sip_client_for(registry, invite.replaces.call_id)
    # RFC 3891 permits replacing an early dialog without the optional flag.
    if invite.replaces.early_only or (client is not None and client.dialog is None):
        return await _prepare_early_pickup(registry, servers, invite, pickup, has_document_source)
    server, _wire_id, _uri = resolve_inbound_dialog(registry, servers, invite.replaces.call_id)
    if server is None:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    try:
        acquired = await server.acquire_replacement_dialog(invite.replaces)
    except TimeoutError:
        return SipInviteResult(491, "Request Pending")
    if acquired is None:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    previous, release = acquired
    try:
        result = await _prepare_replacement_locked(registry, invite, local_ip, previous)
    except BaseException:
        release()
        raise
    if not 200 <= result.status < 300:
        release()
        return result

    async def commit():
        try:
            if result.commit is not None:
                await result.commit()
        finally:
            release()

    async def rollback():
        try:
            if result.rollback is not None:
                await result.rollback()
        finally:
            release()

    return replace(result, commit=commit, rollback=rollback)


def _early_pickup_identity(session, leg, has_document_source: Callable[[CallSession, str], bool]):
    """Translate the matched early SIP dialog into its offered account."""
    session.control.require_current()
    caller_id = str(session.participants.source_endpoint_id or "")
    if (has_document_source(session, caller_id) and leg.dialog is not None
            and not session.relations.bridge_dest_call_id
            and (leg.sip_call_id or leg.leg_id) == session.call_id):
        target = str(session.participants.dest_endpoint_id or session.participants.target_endpoint_id or "")
        if not target or target == caller_id or target not in session.endpoint_claims:
            return "", ""
        return target, leg.leg_id if leg.endpoint_id == target else ""
    return leg.endpoint_id, leg.leg_id


async def _prepare_early_pickup(
    calls, servers, invite, pickup: EarlyPickup, has_document_source: Callable[[CallSession, str], bool],
):
    """Match RFC 3891 tags in HA's dialog orientation before directed pickup."""
    if not invite.identified_source_endpoint_id:
        return SipInviteResult(403, "Forbidden")
    replaces = invite.replaces
    session = calls.get_session(calls.resolve_session_id(replaces.call_id))
    client = sip_calls.sip_client_for(calls, replaces.call_id)
    if session is None:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    if client is None:
        if matching_invite(calls, servers, replaces) is not None:
            return SipInviteResult(486, "Busy Here")
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    if client.dialog is not None:
        matched = (replaces.to_tag == client.dialog_ids.local_tag and replaces.from_tag == client.dialog_ids.remote_tag)
        return SipInviteResult(486, "Busy Here") if matched else SipInviteResult(481, "Call/Transaction Does Not Exist")
    if (replaces.to_tag != client.dialog_ids.local_tag or replaces.from_tag not in client.early_dialogs):
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    leg = session.legs.get(replaces.call_id)
    if leg is None:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    target, leg_id = _early_pickup_identity(session, leg, has_document_source)
    if not target:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    return await pickup(invite, target, call_id=session.call_id,
                        generation=session.generation, leg_id=leg_id)


async def _prepare_replacement_locked(calls, invite, local_ip, previous):

    if invite.replaces.early_only:
        return SipInviteResult(486, "Busy Here")
    if calls.resolve_session_id(invite.call_id) != invite.call_id or calls.get_session(invite.call_id) is not None:
        return SipInviteResult(482, "Loop Detected")
    old = calls.control_session(previous.call_id)
    if old is None or not old.live or previous.call_id in old.retired_signaling_ids:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    try:
        replaced = select_participant(old, leg_id=previous.call_id)
        destination = select_participant(old, peer_of=replaced.leg_id)
    except RuntimeError:
        return SipInviteResult(488, "Not Acceptable Here")
    grant = calls.resource_for(old.call_id, "replacement_grant")
    if (grant is None and invite.identified_source_endpoint_id
            and invite.identified_source_endpoint_id == replaced.endpoint_id):
        grant = ReplacementGrant(old, old, invite.identified_source_endpoint_id, invite.replaces)
        grant.attach()
    if (not isinstance(grant, ReplacementGrant) or not grant.original.live
            or grant.replaces != invite.replaces or not grant.endpoint_id
            or grant.endpoint_id != invite.identified_source_endpoint_id):
        return SipInviteResult(403, "Forbidden")
    if grant.pending_call_id:
        return SipInviteResult(491, "Request Pending")
    goal = grant.original
    leg = CallLeg(invite.call_id, LegKind.SIP, endpoint_id=grant.endpoint_id,
        sip_call_id=invite.call_id, role="replacement", phase=LegPhase.NEW,
        _observation=CallState.CONNECTING, trunk_id=invite.trunk_id)
    connection = None
    staged = False
    rollback_task = None

    def authorize():
        if (not grant.current() or grant.pending_call_id != invite.call_id
                or not goal.live or not old.live
                or calls.get_session(goal.call_id) is not goal
                or calls.get_session(old.call_id) is not old):
            raise RuntimeError("The admitted replacement changed before commit")
        return True

    async def discard():
        try:
            if connection is not None:
                await connection.rollback()
        finally:
            if grant.pending_call_id == invite.call_id:
                grant.pending_call_id = ""
                grant.release()
            if staged:
                await discard_staged_participation(goal, leg)

    async def rollback():
        nonlocal rollback_task
        if connection is not None and connection.prepared is not None and connection.prepared.committed:
            return
        if rollback_task is None:
            rollback_task = goal.create_cleanup_task(discard(), name=f"replacement-rollback:{invite.call_id}")
        await async_wait_for_cleanup(rollback_task)

    try:
        # Admission owns the grant even when constructing the permanent leg
        # fails. Rollback must release this attempt before another REFER retries.
        grant.pending_call_id = invite.call_id
        transaction = None
        if grant.referring_driver is not None:
            grant.referring_driver.require_current()
            if grant.referring_driver.session is not goal:
                raise RuntimeError("The referring participation changed ownership")
            transaction = grant.referring_driver.signaling_control().transaction
        driver = stage_participation(goal, leg)
        staged = True
        driver.bind_incoming_contract(invite)
        connection = PreparedTransferConnection(goal, driver,
            destination.driver, transaction=transaction,
            authorize=authorize, caller=invite.caller)
        await connection.prepare()
        answer = driver.source_answer_sdp(connection.prepared.backend, local_ip=local_ip)
    except ValueError:
        await rollback()
        return SipInviteResult(488, "Not Acceptable Here")
    except BaseException:
        await rollback()
        raise

    def validate():
        if rollback_task is not None:
            raise RuntimeError("The pending replacement was withdrawn")
        authorize()
        connection.validate()

    async def commit():
        # The SIP endpoint has sent this transaction's 200 and activated its
        # exact dialog before invoking commit. The driver records the observed
        # answer; it must not send a second response using the retained Call ID.
        validate()
        driver.bind_incoming_contract(replace(invite, initial_response_sent=True))
        connection.commit()
        calls.observe_leg(goal.call_id, leg, role="caller",
            state=CallState.IN_CALL, endpoint_id=leg.endpoint_id, generation=goal.generation)
        grant.release()
        await connection.complete()

    return SipInviteResult(200, "OK", answer_sdp=answer,
        commit=commit, rollback=rollback, validate=validate, media_contract=invite)
