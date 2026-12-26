# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Conference invitation policy over the common account Dial.

One configured member contributes one independent room membership. Its live
SIP Contacts and HA documents compete for that membership with first valid
acceptance. All configured members may be accepted; stopping the inviter's
remaining offers does not withdraw memberships already committed to the room.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ..directory.directory_runtime import roster_from_peers
from ...pbx.plan.dial_plan import RingPolicy
from ...apps.conference.room import MAX_CONFERENCE_LEGS
from .conference import conference_manager
from ...core.sip import make_call_id
from ...pbx.dial.dial_fork import DialCandidate, DialDisposition, DialForkController, DialOutcome
from ..configuration.duration_policy import resolve_service_timeout
from ..runtime.entry import call_runtime_artifacts as call_registry
from ...pbx.call.termination import TerminationIntent, TerminationInitiator
from ...pbx.call.causes import TerminalReason
from .routing.participant_dial import ParticipantDialRuntime, dial_participation
from ...pbx.plan.pbx_routing import caller_matches_group_member, unique_group_members
from ..runtime.entry import endpoint_directory


@dataclass(slots=True)
class ConferenceRingRuntime:
    hass: object
    config: dict[str, Any]
    local_ip: str
    browser_legs_for_member: Callable
    prepare_outbound_leg: Callable
    logical_endpoint_for_member: Callable | None = None


async def ring_configured_conference_members(runtime, entry, *, owner_call_id, build_peer_snapshot):
    """Offer the configured room members after the originating participant commits."""
    from ..directory.entries import registered_roster_entries
    from ..runtime.local_identity import home_phone_name

    peers = await build_peer_snapshot(runtime.hass)
    entries = roster_from_peers(runtime.hass, peers, registered_roster_entries(runtime.hass))
    owner = call_registry(runtime.hass).get_session(owner_call_id)
    await async_ring_conference_members(
        runtime, room_name=entry.display_name, caller=owner.caller if owner is not None else home_phone_name(runtime.hass),
        source_host=runtime.local_ip, entry=entry, peers=peers, roster_entries=entries, owner_call_id=owner_call_id,
    )


async def async_ring_conference_members(runtime, *, room_name, caller, source_host,
                                        entry, peers, roster_entries, owner_call_id):
    manager = conference_manager(runtime.hass, local_ip=runtime.local_ip)
    registry, endpoints = call_registry(runtime.hass), endpoint_directory(runtime.hass)
    owner = registry.get_session(registry.resolve_session_id(owner_call_id))
    room = manager.rooms.get(str(room_name or "").strip())
    if (owner is None or not owner.live or room is None or room._closed
            or owner.call_id not in room.legs):
        return
    owner_membership = room.legs[owner.call_id]
    source_endpoint_id = owner.participants.source_endpoint_id or owner.participants.endpoint_id
    available = max(0, MAX_CONFERENCE_LEGS - len(room.legs))
    timeout = resolve_service_timeout(runtime.hass, "conference_sip_ringing_timeout")
    step_timeout = resolve_service_timeout(runtime.hass, "contact_step_timeout")
    ring_policy = RingPolicy(step_timeout=step_timeout,
        overall_timeout=float("inf") if timeout == 0 else timeout)
    logical = runtime.logical_endpoint_for_member or (
        lambda member, _peers, _entries: endpoints.resolve(member))
    composition = ParticipantDialRuntime(runtime.hass, runtime.local_ip, runtime.config,
        runtime.browser_legs_for_member, runtime.prepare_outbound_leg, logical)
    invitation = owner.executor.admit("conference-invites", scope="conference-ring", replace=True)
    records, candidates, seen = [], [], set()

    def source_current():
        return (invitation.current and manager.rooms.get(room.name) is room
            and not room._closed and room.legs.get(owner.call_id) is owner_membership)

    try:
        for member in unique_group_members(entry.group.ring_members if entry.group is not None else ()):
            if caller_matches_group_member(caller, source_host, member, peers,
                    source_endpoint_id=source_endpoint_id):
                continue
            endpoint = logical(member, peers, roster_entries)
            identity = endpoint.endpoint_id if endpoint is not None else member
            if identity in seen or identity == source_endpoint_id:
                continue
            if len(records) >= available:
                break
            seen.add(identity)
            child = registry.upsert(make_call_id("conference"), state="ringing", owner="router",
                caller=room_name, callee=member, route_kind="conference", conference_room=room_name,
                endpoint_id=endpoint.endpoint_id if endpoint is not None else "",
                dest_endpoint_id=endpoint.endpoint_id if endpoint is not None else "",
                source_call_id=owner.call_id, application_ringing_owned=True)
            child.inherit_routing(owner)
            record = {"session": child, "control": child.control, "receipt": None}
            records.append(record)

            async def accept(driver, publish, connected, record=record):
                if not source_current():
                    from ...pbx.plan.plan import ApplicationResult
                    return ApplicationResult.refused(TerminalReason.CANCELLED)
                def committed(receipt):
                    from ...core.transactions import on_rollback
                    undo_participant = publish(receipt)
                    record["receipt"] = receipt

                    def undo():
                        if record["receipt"] is receipt:
                            record["receipt"] = None
                            if undo_participant is not None:
                                undo_participant()

                    on_rollback(undo)
                    return undo
                return await manager.join_participation(room.name, record["session"], driver,
                    caller=record["session"].callee, role="auto_invited", on_commit=committed,
                    on_connected=connected)

            async def dial(record=record, member=member, accept=accept):
                if not source_current():
                    return DialOutcome(DialDisposition.CANCELLED)
                result = await dial_participation(composition, record["session"], member,
                    peers, roster_entries, caller=room_name, ring_policy=ring_policy, accept=accept)
                return result.outcome

            async def close(_mode=None, record=record):
                session = record["session"]
                if (record["receipt"] is None and registry.get_session(session.call_id) is session
                        and session.live and session.control is record["control"]):
                    await registry.terminate_call_wait(session.call_id,
                        intent=TerminationIntent(TerminalReason.CANCELLED,
                            initiator=TerminationInitiator.ROUTING), generation=session.generation)

            record["close"] = close
            candidates.append(DialCandidate(child.call_id, dial, close, endpoint_id=identity,
                transferred=lambda record=record: record["receipt"] is not None))

        def accepted(candidate, _outcome):
            record = next(item for item in records if item["session"].call_id == candidate.candidate_id)
            receipt = record["receipt"]
            return receipt is not None and receipt.current

        await DialForkController(owner, candidates,
            overall_timeout=ring_policy.overall_timeout).run_all(accepted,
                independent_memberships=True)
    finally:
        invitation.finish()
        for record in records:
            await record["close"]()
