"""Authorized RFC 3891 replacement of a session-owned inbound bridge leg."""

import asyncio
from dataclasses import dataclass, replace

from .core.sip_transfer import SipReplaces
from .endpoint_session import (
    CallLeg, CleanupStage, EndpointCallSession, LegKind, LegPhase,
    TerminationIntent,
)
from .sip_listener import SipInviteResult
from .session_cleanup import async_wait_for_cleanup


class ReplacementRejected(Exception):
    def __init__(self, status: int):
        self.status = status


@dataclass(slots=True)
class ReplacementGrant:
    """One REFER authorizes its opposite phone for the matching consultation."""

    original: EndpointCallSession
    consultation: EndpointCallSession
    endpoint_id: str
    replaces: SipReplaces
    pending_call_id: str = ""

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


class ReplacementParticipants:
    """Prepare membership in the original call without publishing a new call.

    The unindexed incoming leg belongs to C1 for resource cleanup, but its
    pending CANCEL is still an independent server transaction. Only the atomic
    cutover makes that wire ID a member which can terminate C1.
    """

    def __init__(self, hass, runtime, invite, grant, destination_leg):
        from .sip_leg_control import prepare_leg_retirement

        self.hass, self.runtime, self.calls = hass, runtime, runtime.sip
        self.invite, self.grant = invite, grant
        self.goal, self.old = grant.original, grant.consultation
        self.token, self.old_token = self.goal.token, self.old.token
        self.destination_leg = destination_leg
        self.destination_id = destination_leg.leg_id
        self.target = str(self.old.metadata.get("dest_endpoint_id")
                          or destination_leg.endpoint_id or "")
        self.retirements = tuple(prepare_leg_retirement(hass, self.goal, leg)
            for leg in self.goal.legs.values() if leg is not destination_leg
            and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED})
        if not self.retirements:
            raise RuntimeError("The replaced call has no source participant")
        # Both obsolete C1 dialogs, and C2's source, must outlive the original
        # referrer's final NOTIFY. Their permanent CallLegs own the later drain.
        transaction = next((item.control.transaction for item in self.retirements
            if item.control.transaction is not None and not item.control.transaction.done()), None)
        for item in self.retirements:
            item.control.transaction = transaction
        self.connections = tuple((session, relay)
            for session in dict.fromkeys((self.goal, self.old))
            if (relay := self.calls.resource_for(session.call_id, "relay")) is not None)
        self.source = CallLeg(invite.call_id, LegKind.SIP,
            endpoint_id=grant.endpoint_id, sip_call_id=invite.call_id,
            phase=LegPhase.NEW, role="replacement", state="connecting",
            trunk_id=str(getattr(invite, "trunk_id", "") or ""))
        self.committed = False

    def stage(self):
        self.goal.add_leg(self.source)
        self.grant.pending_call_id = self.invite.call_id

    def _retired_connection_name(self, session):
        return f"retired_relay:{session.call_id}:{self.invite.call_id}"

    def validate(self):
        goal, old, calls = self.goal, self.old, self.calls
        if (self.committed or not goal.owns(self.token) or not old.owns(self.old_token)
                or calls.get_session(goal.call_id) is not goal or calls.get_session(old.call_id) is not old
                or goal.absorbed_into_call_id or old.absorbed_into_call_id
                or not self.grant.current() or self.grant.pending_call_id != self.invite.call_id
                or goal.legs.get(self.source.leg_id) is not self.source
                or old.legs.get(self.destination_id) is not self.destination_leg
                or self.destination_leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or (self.destination_leg.kind is LegKind.BROWSER
                    and old.browser_participant(self.target) is not self.destination_leg)):
            raise RuntimeError("replacement dialog ownership changed")
        for item in self.retirements:
            item.validate()
        for session, relay in self.connections:
            if calls.resource_for(session.call_id, "relay") is not relay:
                raise RuntimeError("replacement media ownership changed")
        if self.target and (self.target not in old.endpoint_claims
                or self.runtime.endpoints.require(self.target).active_call_id != old.call_id):
            raise RuntimeError("replacement destination claim changed")

    def preserve_handoff(self, handoff):
        for item in self.retirements:
            item.preserve_handoff(handoff)

    def commit(self):
        """Publish inside SessionHandoff after the common media validation."""
        self.validate()
        calls, goal, old = self.calls, self.goal, self.old
        goal.inherit_routing(goal, old)
        for item in self.retirements:
            item.commit()
        if old is not goal:
            if calls.remove_leg(old.call_id, self.destination_id) is not self.destination_leg:
                raise RuntimeError("replacement destination ownership changed")
            goal.add_leg(self.destination_leg)
            calls.leg_index[self.destination_id] = goal.call_id
            if self.target:
                calls.transfer_endpoint_claim(old.call_id, goal.call_id, self.target)
        for endpoint_id in tuple(goal.endpoint_claims):
            if endpoint_id not in {self.grant.endpoint_id, self.target}:
                calls.release_endpoint_claim(goal.call_id, endpoint_id)
        calls.claim_endpoint(goal.call_id, self.grant.endpoint_id, role="source")
        for session, relay in self.connections:
            session.release_resource(f"relay:{session.call_id}", value=relay)
            goal.add_resource(self._retired_connection_name(session), relay,
                lambda _reason, value=relay: value.stop(), stage=CleanupStage.MEDIA)
            calls.forget_bridge_link(session.call_id)

        async def close_incoming(_reason):
            from .sip_runtime import sip_servers
            for server in sip_servers(self.hass):
                if await server.async_send_bye(self.invite.call_id):
                    return

        calls.observe_leg(goal.call_id, self.source.leg_id, role="caller", state="in_call",
            endpoint_id=self.grant.endpoint_id, sip_call_id=self.invite.call_id,
            closer=close_incoming, generation=goal.generation)
        calls.leg_index[self.source.leg_id] = goal.call_id
        goal.artifacts.caller_invite = self.invite
        goal.caller, goal.callee = self.invite.caller, old.callee
        goal.update_metadata(source_endpoint_id=self.grant.endpoint_id,
            dest_endpoint_id=self.target, target_endpoint_id=self.target,
            connected_party=old.callee, outbound_trunk_id=old.metadata.get("outbound_trunk_id", ""))
        if old is not goal:
            goal.absorb_consultation(old)

    async def rollback(self):
        if self.committed:
            return
        self.grant.pending_call_id = ""
        self.grant.release()
        if self.goal.legs.get(self.source.leg_id) is self.source:
            self.calls.remove_leg(self.goal.call_id, self.source.leg_id)
        await self.source.close("replacement_failed")

    async def retire_connections(self):
        for session, relay in self.connections:
            await relay.stop()
            if self.goal.live:
                self.goal.release_resource(self._retired_connection_name(session), value=relay)

    def retire_signaling(self):
        self.committed = True
        self.grant.release()

        async def retire_consultation():
            if self.old is not self.goal:
                barrier = self.calls.request_termination(self.old.call_id, TerminationIntent("forwarded"),
                    generation=self.old.generation)
                if barrier is not None:
                    await async_wait_for_cleanup(barrier)

        for index, item in enumerate(self.retirements):
            item.after_refer(retire_consultation if index == 0 else None)


def replacement_invite(runtime, replaces):
    from .call_transfer import _inbound_server

    server, _uri = _inbound_server(runtime, replaces.call_id)
    lookup = getattr(server, "invite_for_replaces", None)
    return lookup(replaces) if callable(lookup) else None


def prepare_replacement_grant(runtime, call_id, target, source_client):
    if target.replaces is None or replacement_invite(runtime, target.replaces) is None:
        return None
    calls = runtime.sip
    original = calls.get_session(calls.resolve_session_id(call_id))
    consultation = calls.get_session(calls.resolve_session_id(target.replaces.call_id))
    if (original is None or consultation is None or not original.live or not consultation.live
            or target.replaces.call_id in consultation.retired_signaling_ids):
        raise ReplacementRejected(481)
    if target.replaces.early_only:
        raise ReplacementRejected(486)
    source_leg = calls.client_leg_for(source_client, call_id=original.call_id) if source_client is not None else None
    from_callee = (source_client is not None and (
        source_client.dialog_ids.call_id == original.metadata.get("bridge_dest_call_id")
        or (source_leg is not None and source_leg.dialog is source_client and source_leg.role == "ha_softphone")))
    sender_key, receiver_key = (
        ("dest_endpoint_id", "source_endpoint_id") if from_callee
        else ("source_endpoint_id", "dest_endpoint_id")
    )
    sender = original.metadata.get(sender_key)
    if from_callee and not sender:
        sender = original.metadata.get("target_endpoint_id")
    receiver = original.metadata.get(receiver_key)
    if not sender or sender != consultation.metadata.get("source_endpoint_id"):
        raise ReplacementRejected(403)
    if calls.resource_for(consultation.call_id, "replacement_grant") is not None:
        raise ReplacementRejected(491)
    grant = ReplacementGrant(original, consultation, str(receiver or ""), target.replaces)
    grant.attach()
    return grant


async def prepare_replacement(hass, invite, local_ip):
    from .runtime_data import require_runtime_data
    from .call_transfer import _inbound_server

    runtime = require_runtime_data(hass)
    client = runtime.sip.sip_client_for(invite.replaces.call_id)
    # RFC 3891 permits replacing an early dialog without the optional flag.
    if invite.replaces.early_only or (client is not None and client.dialog is None):
        return await _prepare_early_pickup(hass, runtime, invite, local_ip)
    server, _uri = _inbound_server(runtime, invite.replaces.call_id)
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
        result = await _prepare_replacement_locked(hass, invite, local_ip, previous)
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


async def _prepare_early_pickup(hass, runtime, invite, local_ip):
    """Match RFC 3891 tags in HA's dialog orientation before directed pickup."""
    from .call_pickup import prepare_sip_pickup

    if not invite.identified_source_endpoint_id:
        return SipInviteResult(403, "Forbidden")
    replaces = invite.replaces
    calls = runtime.sip
    session = calls.get_session(calls.resolve_session_id(replaces.call_id))
    client = calls.sip_client_for(replaces.call_id)
    if session is None:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    if client is None:
        if replacement_invite(runtime, replaces) is not None:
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
    target, leg_id = leg.endpoint_id, leg.leg_id
    if (session.owner == "ha_softphone" and session.route_kind == "direct"
            and not session.metadata.get("bridge_dest_call_id")
            and replaces.call_id == session.call_id):
        # A direct browser call owns one SIP leg and a separate callee claim.
        target = str(session.metadata.get("dest_endpoint_id") or session.metadata.get("target_endpoint_id") or "")
        if (not target or target == session.metadata.get("source_endpoint_id")
                or target not in session.endpoint_claims):
            return SipInviteResult(481, "Call/Transaction Does Not Exist")
        leg_id = leg.leg_id if leg.endpoint_id == target else ""
    if not target:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    return await prepare_sip_pickup(hass, invite, target, local_ip,
                                  call_id=session.call_id, generation=session.generation, leg_id=leg_id)


async def _prepare_replacement_locked(hass, invite, local_ip, previous):
    from .runtime_data import require_runtime_data
    from .media_connections import prepare_incoming_connection
    from .bridge_manager import async_watch_sip_bridge_destination
    from .softphone_termination import async_terminate_sip_bridge_session
    from .call_projection import publish_bridge_projection, publish_media_route
    from .endpoint_registry import EndpointBusyError

    runtime = require_runtime_data(hass)
    calls = runtime.sip
    if invite.replaces.early_only:
        return SipInviteResult(486, "Busy Here")
    if calls.resolve_session_id(invite.call_id) != invite.call_id or calls.get_session(invite.call_id) is not None:
        return SipInviteResult(482, "Loop Detected")
    old = calls.get_session(calls.resolve_session_id(previous.call_id))
    if old is None or not old.live or previous.call_id in old.retired_signaling_ids:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    grant = calls.resource_for(old.call_id, "replacement_grant") if old is not None else None
    if (grant is None and old is not None and old.live and invite.identified_source_endpoint_id
            and invite.identified_source_endpoint_id == old.metadata.get("source_endpoint_id")):
        # RFC 3891 also authorizes a new dialog from the same identified user.
        grant = ReplacementGrant(old, old, invite.identified_source_endpoint_id, invite.replaces)
        grant.attach()
    if (not isinstance(grant, ReplacementGrant) or not grant.original.live
            or not old.live or grant.replaces != invite.replaces
            or not grant.endpoint_id
            or grant.endpoint_id != invite.identified_source_endpoint_id):
        return SipInviteResult(403, "Forbidden")
    _source, destination_id = calls.bridge_for(old.call_id)
    client = calls.sip_client_for(destination_id)
    relay = calls.resource_for(old.call_id, "relay")
    if client is None:
        from .browser_replacement import prepare_browser_replacement
        browser = await prepare_browser_replacement(hass, runtime, invite, local_ip, old, grant)
        if browser is not None:
            return browser
    if client is None or client.dialog is None or relay is None:
        grant.release()
        return SipInviteResult(488, "Not Acceptable Here")
    if grant.pending_call_id:
        return SipInviteResult(491, "Request Pending")
    try:
        ready = await client.async_wait_for_media_idle()
    except BaseException:
        grant.release()
        raise
    if (not old.live or not grant.original.live or not grant.current()
            or calls.sip_client_for(destination_id) is not client
            or calls.resource_for(old.call_id, "relay") is not relay):
        grant.release()
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    if not ready:
        grant.release()
        return SipInviteResult(491, "Request Pending")
    destination_leg = old.legs.get(destination_id)
    if destination_leg is None:
        grant.release()
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    destination_key = (client.dialog_ids.call_id, client.dialog_ids.local_tag, client.dialog_ids.remote_tag)
    destination_watcher = calls.task_for(old.call_id, f"client_watcher:{destination_id}")
    try:
        participants = ReplacementParticipants(hass, runtime, invite, grant, destination_leg)
    except BaseException:
        grant.release()
        raise
    goal = participants.goal
    prepared = None
    committed = False
    rollback_task = None

    async def cleanup():
        try:
            if prepared is not None:
                await prepared.rollback()
        finally:
            await participants.rollback()

    async def rollback():
        nonlocal rollback_task
        if committed:
            return
        if rollback_task is None:
            rollback_task = asyncio.create_task(cleanup(), name=f"voip-replacement-rollback-{invite.call_id}")
        await async_wait_for_cleanup(rollback_task)

    try:
        participants.stage()
        participants.validate()
        prepared = await prepare_incoming_connection(hass, goal, invite,
            destination_session=old, destination_leg_id=destination_id,
            source_leg_id=participants.source.leg_id)
    except EndpointBusyError:
        await rollback()
        return SipInviteResult(486, "Busy Here")
    except ValueError:
        await rollback()
        return SipInviteResult(488, "Not Acceptable Here")
    except BaseException:
        await rollback()
        raise

    def validate():
        participants.validate()
        if (rollback_task is not None
                or calls.sip_client_for(destination_id) is not client
                or (client.dialog_ids.call_id, client.dialog_ids.local_tag, client.dialog_ids.remote_tag) != destination_key
                or calls.resource_for(old.call_id, "relay") is not relay):
            raise RuntimeError("replacement dialog ownership changed")

    async def commit():
        nonlocal committed
        validate()
        prepared.validate()
        ready = asyncio.Event()

        async def watch():
            await ready.wait()
            await async_watch_sip_bridge_destination(
                hass, client=client, source_call_id=goal.call_id,
                terminate_sip_bridge=async_terminate_sip_bridge_session,
            )

        watcher = asyncio.create_task(watch(), name=f"voip-bridge-destination-{destination_id}")
        def publish_connection(connection):
            validate()
            participants.commit()
            if old is goal and destination_watcher is not None:
                old.release_task(destination_watcher)
            client.on_refer = None
            calls.register_bridge(
                source_call_id=goal.call_id, dest_call_id=destination_id,
                client=client, lifecycle_task=watcher, state="in_call",
                caller=goal.caller, callee=old.callee, route_kind=old.route_kind,
                source_leg_id=participants.source.leg_id,
                expected_generation=goal.generation,
            )
            calls.attach_relay(goal.call_id, connection)
            publish_media_route(hass, goal.call_id, connection.media_route)
        try:
            def preserve(handoff):
                handoff.preserve(client, "on_refer")
                participants.preserve_handoff(handoff)
            prepared.commit(commit_owner=publish_connection,
                ownership_sessions=(old,), preserve_handoff=preserve)
        except BaseException:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            raise
        retired = (calls.cancel_task(old.call_id, f"client_watcher:{destination_id}")
                   if old is not goal else destination_watcher)
        if retired is not None and not retired.done():
            retired.cancel()
        committed = True
        participants.retire_signaling()
        ready.set()
        await async_wait_for_cleanup(asyncio.create_task(participants.retire_connections(),
            name="voip-replacement-retire-connection"))
        finalize = getattr(prepared, "finalize", None)
        if finalize is not None:
            await async_wait_for_cleanup(asyncio.create_task(finalize(), name="voip-replacement-finalize"))
        publish_bridge_projection(hass, goal, direction="incoming", event_type="transferred", last_sip_event="REPLACES")
        if retired is not None:
            await asyncio.gather(retired, return_exceptions=True)

    return SipInviteResult(200, "OK", answer_sdp=prepared.source_answer_sdp(local_ip), commit=commit, rollback=rollback,
                           validate=lambda: (validate(), prepared.validate()),
                           media_contract=invite)
