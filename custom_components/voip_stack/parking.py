"""Parking applications share the normal SIP, media and forwarding owners."""

import asyncio
from contextlib import aclosing
from dataclasses import dataclass, replace
import logging
from typing import ClassVar

from .session_cleanup import async_wait_for_cleanup
from .call_deadlines import CallDeadline
from .call_projection import publish_bridge_projection
from .endpoint_lifecycle import call_registry
from .endpoint_session import CleanupStage, SessionHandoff, TerminationIntent
from .local_application import LocalCallApplication, attach_local_application
from .media_connections import PreparedMediaConnection, publish_application_connection
from .parking_lot import ParkingError, ParkingLot
from .parking_config import DEFAULT_SLOTS, parking_settings, parse_parking_address
from .roster import RosterEntry
from .router import RouteAction, RouteDecision
from .runtime_data import require_runtime_data
from .sip_listener import SipInviteResult

_LOGGER = logging.getLogger(__name__)
PARKING_CHANGED = "voip_stack.parking_changed"


def parking_address(hass, target):
    return parse_parking_address(parking_settings(hass), target)


def _parking_contact(slot):
    return RosterEntry("park." + slot, name=f"Parking {slot}".strip())


def resolve_parking_route(hass, target):
    address = parking_address(hass, target)
    if address is None:
        return None
    mode, slot = address
    return RouteDecision(RouteAction.PARKING, target=str(target), source="builtin",
        entry=RosterEntry(str(target), name=_parking_contact(slot).display_name,
                          metadata={"parking_mode": mode, "parking_slot": slot}))


def get_parking_lot(hass):
    runtime = require_runtime_data(hass)
    owner = runtime.sip
    settings = parking_settings(hass)
    if owner is None or not owner.active or not settings.get("enabled"):
        raise ParkingError("Configure non-conflicting parking access and slot numbers in VoIP Stack settings")
    lot = owner.component("parking")
    if lot is None:
        def changed():
            hass.bus.async_fire(PARKING_CHANGED, {"occupied": sorted(lot.calls)})
        lot = ParkingLot(tuple(settings.get("slots") or DEFAULT_SLOTS), changed)
        owner.adopt_component("parking", lot, closer=lot.close)
    return lot



@dataclass(slots=True)
class ParkingCall(LocalCallApplication):
    owner: ClassVar[str] = "parking"
    lot: ParkingLot | None = None
    parked: object | None = None
    settings: dict | None = None
    music_task: asyncio.Task | None = None

    def cancel_deadline(self):
        if self.parked is not None:
            self.lot.release(self.parked)

    async def close(self, reason):
        self.cancel_deadline()
        await self.stop_music()

    async def stop_music(self):
        playing = self.music_task is not None and not self.music_task.done()
        if playing and self.music_task is not asyncio.current_task():
            self.music_task.cancel()
            await asyncio.gather(self.music_task, return_exceptions=True)
        if playing and self.media is not None:
            self.media.discard_output()

    async def _music(self):
        from .announcement_media import async_audio_stream

        try:
            while self.session.live and not self.media.closed.is_set():
                frames = False
                async with aclosing(async_audio_stream(self.hass, self.settings["hold_media"])) as chunks:
                    async def observed():
                        nonlocal frames
                        async for chunk in chunks:
                            frames = frames or bool(chunk)
                            yield chunk
                    await self.media.play_pcm_stream(observed())
                    await self.media.drain_output()
                if not frames:
                    raise ValueError("The hold recording contains no audio")
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.warning("Parking hold audio is unavailable; retaining the call in silence", exc_info=True)

    async def run(self):
        registry, token = call_registry(self.hass), self.session.token
        def current():
            return (self.session.owns(token) and self.session.owner == self.owner
                and registry.get_session(token.call_id, generation=token.generation) is self.session
                and registry.resource_for(token.call_id, "parking") is self)
        try:
            if not current():
                return
            await self.answer()
            if not current():
                return
            if self.settings.get("hold_media"):
                self.music_task = self.session.create_task(self._music(), name="parking-hold-audio")
            self.lot.arm_return(self.parked, float(self.settings["timeout"]), self._return)
            publish_bridge_projection(self.hass, self.session, event_type="parked", route_kind="parking",
                                      parking_slot=self.parked.slot)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not current():
                return
            _LOGGER.exception("Parking setup failed call_id=%s", self.session.call_id)
            registry.request_termination(token.call_id,
                TerminationIntent("parking_failed", response_status=503), generation=token.generation)

    async def resume(self):
        self.require_current()
        if self.media is None:
            await self.answer()
        if self.settings.get("hold_media") and (self.music_task is None or self.music_task.done()):
            self.music_task = self.session.create_task(self._music(), name="parking-hold-audio")

    async def _return(self, claim):
        registry = call_registry(self.hass)
        destination = self.parked.return_destination
        if not destination:
            await registry.terminate_call_wait(self.session.call_id, reason="parking_timeout")
            return
        target = require_runtime_data(self.hass).endpoints.get(destination)
        if target is not None:
            destination = target.username
        callback = registry.forward_call
        if callback is None:
            raise ParkingError("Call forwarding is unavailable")
        from .ringing_policy import resolve_ringing_timeout
        config = require_runtime_data(self.hass).transport_config
        timeout = resolve_ringing_timeout(config, account=target,
            override=self.settings.get("return_timeout"))
        await self.stop_music()
        forward = await callback(call_id=self.session.call_id, destination=destination,
            on_failure="terminate", ringing_timeout=timeout if timeout is not None else 0)
        if not self.session.live:
            return
        claim.commit()
        token = self.session.token
        def expired():
            # Keep the return watchdog for an orphaned handoff. The active
            # forward worker or phone policy owns no-answer/fallback, including
            # cancellation cleanup; this backstop must not race either owner.
            if (not self.session.owns(token) or not self.session.live
                    or (forward is not None and not forward.done())
                    or registry.task_for(token.call_id, "forward") not in {None, forward}
                    or registry.resource_for(token.call_id, "deadline:phone_policy") is not None
                    or registry.resource_for(token.call_id, "deadline:phone_policy_decision") is not None):
                return
            if target is not None and str(self.session.metadata.get("dest_endpoint_id") or "") != target.endpoint_id:
                return
            from .call_scope import has_ringing_destination
            if has_ringing_destination(self.session) or self.session.state in {"calling", "connecting"}:
                registry.request_termination(token.call_id, TerminationIntent("parking_return_timeout"),
                                             generation=token.generation)
        if timeout is not None:
            deadline = CallDeadline(registry, self.session, f"parking_return:{self.session.call_id}", expired)
            deadline.arm(self.hass.loop, timeout)


async def start_parking_application(hass, session, invite, local_ip, *, slot="", parker="", previous=None, media=None, source_client=None, local_source=None):
    lot = get_parking_lot(hass)
    settings = parking_settings(hass)
    parked = lot.reserve(session, slot=slot, parker=parker,
                         return_destination=str(settings.get("return_destination") or parker))
    registry = call_registry(hass)
    try:
        with SessionHandoff(registry, session):
            return _attach_parking_application(hass, session, invite, local_ip,
                lot=lot, parked=parked, settings=settings, previous=previous,
                media=media, source_client=source_client, local_source=local_source)
    except BaseException:
        lot.release(parked)
        raise


def _attach_parking_application(hass, session, invite, local_ip, *, lot, parked,
                                settings, previous=None, media=None,
                                source_client=None, local_source=None):
    """Publish parking policy inside the caller's synchronous owner transaction."""
    registry = call_registry(hass)
    # Publish the new owner after its contact and media bindings are installed.
    with registry.state_operation():
        current = registry.transition(session.call_id, owner="parking", route_kind="parking",
            state="in_call" if media is not None else session.state,
            expected_generation=session.generation, expected_owner=session.owner, expected_revision=session.revision)
        if current is None:
            lot.release(parked)
            raise ParkingError("The call changed before it could be parked")
        application = attach_local_application(ParkingCall, hass, session, invite,
            _parking_contact(parked.slot), local_ip,
            previous=previous, local_source=local_source, lot=lot, parked=parked, settings=settings,
            **({"source_client": source_client} if source_client is not None else {}))
        if media is not None:
            application.media, application.answered = media, True
            media.bind_application(application)
        if previous is not None:
            previous.cancel_deadline()
            registry.release_resource(session.call_id, f"{previous.owner}:{session.call_id}", value=previous)
        session.create_task(application.run(), name="parking-start")
        return application


async def park_local_browser_call(hass, session, endpoint_id, *, slot=""):
    """Move the remaining local phone into the shared application media path."""
    from .local_softphone_runtime import PendingLocalSource, local_softphone_bridge

    runtime = require_runtime_data(hass)
    registry = runtime.sip
    bridge = local_softphone_bridge(hass)
    snapshot = bridge.get_call(session.call_id) if bridge else None
    if snapshot is None or endpoint_id not in {snapshot.caller_endpoint_id, snapshot.callee_endpoint_id}:
        raise ParkingError("The selected phone does not own this local call")
    retained = snapshot.callee_endpoint_id if endpoint_id == snapshot.caller_endpoint_id else snapshot.caller_endpoint_id
    source = PendingLocalSource(hass, snapshot, "127.0.0.1", int(runtime.transport_config["sip_port"]),
        retained_endpoint_id=retained)
    lot = get_parking_lot(hass)
    settings = parking_settings(hass)
    from .media_connections import prepare_local_application
    prepared = application = parked = None
    try:
        async def complete(reason):
            registry.request_termination(session.call_id, TerminationIntent(reason), generation=session.generation)
        prepared = await prepare_local_application(source, complete)
        current = bridge.get_call(session.call_id)
        if current is None or not session.live or current != replace(
            snapshot, caller_media=current.caller_media, callee_media=current.callee_media
        ) or get_parking_lot(hass) is not lot:
            raise ParkingError("The local call changed before parking")
        settings = parking_settings(hass)
        def publish_policy(media):
            nonlocal application, parked
            parked = lot.reserve(session, slot=slot, parker=endpoint_id,
                return_destination=str(settings.get("return_destination") or endpoint_id))
            registry.own_resource(session.call_id, f"browser_source:{session.call_id}", source, None)
            publish_application_connection(hass, session, media)
            session.caller = source.invite.caller
            application = _attach_parking_application(hass, session, source.invite, "127.0.0.1",
                lot=lot, parked=parked, settings=settings, media=media, local_source=source)
        with SessionHandoff(registry, session) as handoff:
            handoff.preserve(source, "paused", "committed")
            prepared.commit(publish=publish_policy)
    except BaseException:
        if parked is not None:
            lot.release(parked)
        if prepared is not None:
            await prepared.rollback()
        raise
    source.connected(application.contact.display_name, "parking")
    return application


async def park_browser_sip_call(hass, call_id, endpoint_id, *, slot=""):
    """Retain a card's real SIP source through the common acquisition capability."""
    from .owned_sip_source import OwnedSipSource

    runtime = require_runtime_data(hass)
    registry = runtime.sip
    session = registry.get_session(registry.resolve_session_id(call_id))
    if (session is None or not session.live or session.state != "in_call"
            or endpoint_id not in session.endpoint_claims):
        raise ParkingError("Select an established call owned by this phone")
    try:
        source = OwnedSipSource.capture(hass, session, endpoint_id)
    except RuntimeError as error:
        raise ParkingError(str(error)) from error
    if source is None:
        raise ParkingError("The remote SIP dialog is no longer available")
    caller = session.caller
    peer = runtime.endpoints.get(source.peer_endpoint_id) if source.peer_endpoint_id else None
    if peer is not None:
        caller = peer.name
    local_ip = str(source.client.local_ip if source.client is not None else source.server.local_ip)
    lot = get_parking_lot(hass)
    settings = parking_settings(hass)
    parked = application = None
    try:
        async def complete(reason):
            registry.request_termination(session.call_id, TerminationIntent(reason), generation=session.generation)
        def publish_policy(media):
            nonlocal parked, application
            parked = lot.reserve(session, slot=slot, parker=endpoint_id,
                return_destination=str(settings.get("return_destination") or endpoint_id))
            session.update_metadata(source_endpoint_id=source.peer_endpoint_id, endpoint_id=source.peer_endpoint_id,
                dest_endpoint_id="", target_endpoint_id="", ring_endpoint_ids=(), media_client_id="")
            session.caller = caller
            publish_application_connection(hass, session, media)
            application = _attach_parking_application(hass, session, source.invite, local_ip,
                lot=lot, parked=parked, settings=settings, media=media, source_client=source.client)
        def withdraw_policy():
            if parked is not None:
                lot.release(parked)
        media = await source.adopt_application(complete,
            defer_release=True, publish=publish_policy, on_publish_failure=withdraw_policy)
        source.release_to_session(media, connected_party=application.contact.display_name)
        return application
    except BaseException:
        if parked is not None:
            lot.release(parked)
        if source.adopted:
            registry.request_termination(session.call_id, TerminationIntent("parking_failed"), generation=session.generation)
        raise


async def park_established_sip_call(hass, call_id, parker, *, slot="", referrer=None, refer_transaction=None):
    """Move the retained real SIP leg into parking without another INVITE."""
    import secrets
    from .bridge_manager import async_watch_owned_sip_dialog
    from .call_transfer import _inbound_server
    from .endpoint_session import SipTerminationDisposition
    from .media_connections import prepare_leg_application

    runtime = require_runtime_data(hass)
    registry = runtime.sip
    original = registry.get_session(registry.resolve_session_id(call_id))
    if original is None or not original.live or original.state != "in_call":
        raise ParkingError("Select an established call to park")
    destination_id = registry.bridge_link_for(original.call_id)
    destination_client = registry.sip_client_for(destination_id)
    destination_leg = (registry.client_leg_for(destination_client, call_id=original.call_id)
                       if destination_client is not None else None)
    if destination_leg is None:
        destination_leg = original.legs.get(destination_id)
    if destination_leg is None:
        raise ParkingError("The selected call has no receiving leg")
    from_callee = (destination_leg.dialog is referrer if referrer is not None else
                   call_id == destination_id or bool(parker and parker == original.metadata.get("dest_endpoint_id")))
    if not from_callee and referrer is None and parker != original.metadata.get("source_endpoint_id"):
        raise ParkingError("The selected phone does not own this call")
    relay = registry.resource_for(original.call_id, "relay")
    if relay is None:
        raise ParkingError("This call has no current connection to park")
    generation = original.generation
    legs = tuple((leg_id, leg, leg.dialog) for leg_id, leg in original.legs.items())
    retained_endpoint = str(original.metadata.get("source_endpoint_id" if from_callee else "dest_endpoint_id") or "")
    retained_leg = (next((leg for leg in original.legs.values() if leg.role == "caller" and leg.dialog is not None), None)
                    if from_callee else destination_leg)
    source_client = retained_leg.dialog if retained_leg is not None else None
    wire_id = source_client.dialog_ids.call_id if source_client is not None else original.call_id if from_callee else destination_id
    media_leg_id = retained_leg.leg_id if source_client is not None else wire_id
    server, _uri = _inbound_server(runtime, wire_id)
    native_invite = server.invite_for_call(wire_id) if server is not None else None
    local_source = registry.resource_for(original.call_id, "browser_source") if from_callee else None
    if source_client is None and native_invite is None and local_source is None:
        raise ParkingError("The retained caller dialog is no longer available")
    local_ip = str(local_source.invite.source_host if local_source is not None
                   else source_client.local_ip if source_client is not None else server.local_ip)
    goal_id = original.call_id if from_callee else f"ha-park-{secrets.token_hex(12)}" if source_client is not None else wire_id
    caller = original.caller if from_callee else original.callee
    lot = get_parking_lot(hass)
    settings = parking_settings(hass)
    goal = None
    parked = prepared = watcher = application = None
    ready = asyncio.Event()
    retired_name = f"retired_relay:{id(relay):x}"
    retiring_name = f"retired_parker:{destination_id}"

    def validate_source():
        if (not original.live or original.state != "in_call"
                or not registry.is_generation_current(original.call_id, generation)
                or registry.resource_for(original.call_id, "relay") is not relay
                or registry.bridge_link_for(original.call_id) != destination_id
                or any(original.legs.get(leg_id) is not leg or leg.dialog is not client
                       for leg_id, leg, client in legs)
                or get_parking_lot(hass) is not lot):
            raise ParkingError("The call changed before parking committed")

    def create_goal():
        nonlocal goal
        goal = original if from_callee else registry.upsert(goal_id, state="connecting", owner="router", caller=caller,
            source_endpoint_id=retained_endpoint, event_only=True,
            inbound_trunk_id=retained_leg.trunk_id if retained_leg is not None else "")
        return goal

    try:
        async def complete(reason):
            registry.request_termination(goal.call_id, TerminationIntent(reason), generation=goal.generation)
        prepared = await prepare_leg_application(hass, original, media_leg_id, complete,
            target_factory=create_goal, local_source=local_source, validate_source=validate_source)
        media = prepared.media
        source = media.invite
        validate_source()
        if not from_callee and source_client is not None:
            async def watch():
                await ready.wait()
                await async_watch_owned_sip_dialog(registry, goal.call_id, source_client, goal.generation)
            watcher = hass.async_create_task(watch())
        # The application and signaling membership publish in the same
        # synchronous cutover as the common engine's consumer tokens.
        def publish_policy(media):
            nonlocal application, parked
            # A visible slot can immediately be claimed by another phone.
            # Reserve it inside the same synchronous commit as its ready media.
            parked = lot.reserve(goal, slot=slot, parker=parker,
                return_destination=str(settings.get("return_destination") or parker))
            registry.remove_leg(original.call_id, destination_leg.leg_id)
            registry.forget_bridge_link(original.call_id)
            original.release_resource(f"relay:{original.call_id}", value=relay)
            goal.add_resource(retired_name, relay, lambda _reason: relay.stop(), stage=CleanupStage.MEDIA)
            publish_application_connection(hass, goal, media)
            goal.update_metadata(event_only=False,
                policy_endpoint_ids=tuple(sorted(set((*original.endpoint_claims,
                    *original.metadata.get("policy_endpoint_ids", ()))))),
                connected_party=_parking_contact(parked.slot).display_name)
            if not from_callee:
                if source_client is not None:
                    source_client.on_refer = None
                    goal.add_leg(destination_leg)
                    registry.leg_index[destination_leg.leg_id] = goal.call_id
                    registry.attach_sip_client(goal.call_id, destination_leg.leg_id, source_client,
                        role="caller", state="in_call", trunk_id=destination_leg.trunk_id)
                    registry.attach_client_watcher(wire_id, watcher)
                else:
                    registry.add_leg(goal.call_id, goal.call_id, role="caller", state="in_call",
                        endpoint_id=retained_endpoint)
                if retained_endpoint:
                    registry.transfer_endpoint_claim(original.call_id, goal.call_id, retained_endpoint)
                if not goal.claim_answer(goal.token, lambda: True):
                    raise ParkingError("The parking answer ownership changed")
            elif parker:
                registry.release_endpoint_claim(goal.call_id, parker)
            if from_callee:
                goal.add_resource(retiring_name, destination_leg, destination_leg.close, stage=CleanupStage.LEG)
            application = _attach_parking_application(hass, goal, source, local_ip,
                lot=lot, parked=parked, settings=settings, media=media,
                source_client=source_client, local_source=local_source)
        with SessionHandoff(registry, original, goal) as handoff:
            if source_client is not None:
                handoff.preserve(source_client, "on_refer")
            prepared.commit(publish=publish_policy)
    except BaseException:
        # A slot is a public claim point. Withdraw it synchronously with the
        # restored call before waiting for a candidate worker or watcher.
        if parked is not None:
            lot.release(parked)
        async def rollback():
            try:
                if watcher is not None:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
                if prepared is not None:
                    await prepared.rollback()
            finally:
                if goal is not None and goal is not original:
                    await registry.terminate_call_wait(goal.call_id, intent=TerminationIntent(
                        "parking_failed", sip_disposition=SipTerminationDisposition.NONE))
        await async_wait_for_cleanup(asyncio.create_task(rollback(), name="voip-parking-rollback"))
        raise
    old_watcher = registry.cancel_task(original.call_id,
        f"client_watcher:{destination_leg.sip_call_id or destination_leg.leg_id}")
    ready.set()
    async def finish():
        if from_callee:
            await destination_leg.close("parked")
            if goal.live:
                registry.release_resource(goal.call_id, retiring_name, value=destination_leg)
        else:
            await registry.terminate_call_wait(original.call_id, reason="forwarded")
    def after_refer(_task=None):
        if goal.live:
            goal.create_task(finish(), name=f"parking-retire-{destination_id}")
        elif not from_callee and original.live:
            registry.request_termination(original.call_id, TerminationIntent("forwarded"))
    transaction = refer_transaction or (getattr(referrer, "_incoming_refer_task", None) if referrer is not None else None)
    if transaction is not None and not transaction.done():
        transaction.add_done_callback(after_refer)
    else:
        after_refer()
    await relay.stop()
    if goal.live:
        registry.release_resource(goal.call_id, retired_name, value=relay)
    if old_watcher is not None:
        await asyncio.gather(old_watcher, return_exceptions=True)
    return application


async def route_parking_call(runtime, invite, decision, registry, source_endpoint):
    from .inbound_routing.local import _claim_source

    if decision.entry.metadata["parking_mode"] in {"directed_pickup", "pickup"}:
        preliminary = registry.get_session(invite.call_id)
        if preliminary is not None:
            from .endpoint_session import SessionPhase, SipTerminationDisposition, TerminationInitiator

            # A completed initial route window owns no dialog or media yet.
            # Retire only that exact generation before joining the retained call.
            if (preliminary.phase is not SessionPhase.CONNECTING
                    or preliminary.owner not in {"", "router"}
                    or preliminary.answer_committed or preliminary.endpoint_claims
                    or preliminary.legs or preliminary.resources
                    or any(not task.done() for task in preliminary.tasks)
                    or preliminary.artifacts.pending_route is not None
                    or preliminary.artifacts.pending_invite is not None
                    or ("initial", invite.call_id) not in preliminary.metadata.get("routing_decisions", {})):
                return SipInviteResult(486, "Busy Here")
            barrier = registry.request_termination(invite.call_id,
                TerminationIntent("forwarded", initiator=TerminationInitiator.ROUTING,
                    sip_disposition=SipTerminationDisposition.NONE), generation=preliminary.generation)
            if barrier is not None:
                await async_wait_for_cleanup(barrier)
            if registry.get_session(invite.call_id) is not None:
                return SipInviteResult(486, "Busy Here")
    if decision.entry.metadata["parking_mode"] == "directed_pickup":
        from .call_pickup import prepare_sip_pickup
        return await prepare_sip_pickup(runtime.hass, invite, decision.entry.metadata["parking_slot"], runtime.local_ip)
    if decision.entry.metadata["parking_mode"] == "pickup":
        return await prepare_parking_pickup(runtime.hass, invite, decision.entry.metadata["parking_slot"], runtime.local_ip)
    if busy := await _claim_source(hass=runtime.hass, registry=registry, invite=invite,
                                  source_endpoint=source_endpoint, state="ringing", route_kind="parking"):
        return busy
    session = registry.upsert(invite.call_id, state="ringing", owner="router",
                              caller=invite.caller, callee=decision.target, route_kind="parking")
    registry.set_pending_invite(invite.call_id, invite)
    try:
        await start_parking_application(runtime.hass, session, invite, runtime.local_ip,
                                       slot=decision.entry.metadata["parking_slot"])
    except ParkingError:
        registry.request_termination(session.call_id, TerminationIntent("parking_unavailable", response_status=486))
        return SipInviteResult(486, "Busy Here")
    return SipInviteResult(180, "Ringing", defer_final=True)


async def prepare_parking_pickup(hass, invite, slot, local_ip):
    from .endpoint_registry import EndpointBusyError
    from .runtime_data import sip_endpoint_manager

    caller = invite.identified_source_endpoint_id
    if not caller:
        return SipInviteResult(403, "Forbidden")
    lot = get_parking_lot(hass)
    try:
        claim = lot.claim(slot, invite.call_id)
    except ParkingError:
        return SipInviteResult(480, "Temporarily Unavailable")
    registry = call_registry(hass)
    session = claim.parked.session
    application = registry.resource_for(session.call_id, "parking")
    if (application is None or application.media is None or not application.answered
            or caller in session.endpoint_claims or registry.get_session(invite.call_id) is not None):
        reason = ("app_missing" if application is None else
                  "media_missing" if application.media is None else
                  "not_answered" if not application.answered else
                  "source_already_participant" if caller in session.endpoint_claims else
                  "incoming_session_exists")
        _LOGGER.debug(
            "Parking pickup rejected reason=%s caller=%s incoming_call_id=%s parked_call_id=%s slot=%s",
            reason, caller, invite.call_id, session.call_id, slot,
        )
        claim.rollback()
        return SipInviteResult(486, "Busy Here")
    prepared = None
    acquired = False
    committed = False
    attached = False
    prepared_name = f"parking_pickup:{invite.call_id}"
    async def rollback():
        if committed:
            return
        if prepared is not None:
            await prepared.rollback()
            registry.release_resource(session.call_id, prepared_name, value=prepared)
        if attached:
            registry.remove_leg(session.call_id, invite.call_id)
        if acquired:
            registry.release_endpoint_claim(session.call_id, caller)
        claim.rollback()
    try:
        registry.claim_endpoint(session.call_id, caller, role="source", adopt_transport=True)
        acquired = True
        prepared = await session.create_task(
            PreparedMediaConnection.prepare(application.media, invite), name="parking-pickup-media")
        session.add_resource(prepared_name, prepared, lambda _reason: prepared.rollback(), stage=CleanupStage.MEDIA)
        if not claim.current:
            raise ParkingError("The parked call ended")
        answer = prepared.answer_sdp(local_ip)
    except (ParkingError, EndpointBusyError, ValueError, RuntimeError, OSError):
        await rollback()
        return SipInviteResult(480, "Temporarily Unavailable")
    except BaseException:
        await rollback()
        raise

    async def commit():
        nonlocal committed, attached
        if not claim.current or registry.resource_for(session.call_id, "parking") is not application:
            raise ParkingError("Parking ownership changed before answer")
        prepared.validate()
        manager = sip_endpoint_manager(hass)
        old_media = application.media
        retired_name = f"retired_local_media:{id(old_media):x}"

        def publish_connection(relay):
            nonlocal attached
            registry.attach_inbound_dialog(session.call_id, invite.call_id, manager,
                endpoint_id=caller, expected_generation=session.generation)
            attached = True
            session.add_resource(retired_name, old_media, lambda _reason: old_media.stop(), stage=CleanupStage.MEDIA)
            registry.release_resource(session.call_id, f"relay:{session.call_id}", value=old_media)
            registry.attach_relay(session.call_id, relay)
            registry.take_media(session.call_id, provisional=True)
            registry.set_bridge_link(session.call_id, invite.call_id)
            session.update_metadata(dest_endpoint_id=caller, target_endpoint_id=caller, connected_party=invite.caller)
            if registry.transition(session.call_id, owner="bridge", state="in_call", callee=invite.caller,
                    route_kind="parking_pickup", expected_generation=session.generation) is None:
                raise ParkingError("The pickup policy owner changed before publication")
            claim.commit()

        with SessionHandoff(registry, session):
            _relay = prepared.commit(commit_owner=publish_connection)
        committed = True
        registry.release_resource(session.call_id, prepared_name, value=prepared)
        registry.release_resource(session.call_id, f"parking:{session.call_id}", value=application)
        publish_bridge_projection(hass, session, event_type="answered", route_kind="parking_pickup")
        await application.close("picked_up")
        application.media = None
        await old_media.stop()
        registry.release_resource(session.call_id, retired_name, value=old_media)
    return SipInviteResult(200, "OK", answer_sdp=answer, commit=commit, rollback=rollback, media_contract=invite)


async def pickup_phone_call(call, endpoint, slot):
    """Recover a slot through ordinary routing, answering browser legs locally."""
    from .browser_phone_runtime import _release_ha_softphone_claim
    from .forward_plan import await_forward_result
    from .phone_endpoint import ha_client_endpoint

    hass = call.hass
    if str(call.data.get("media_client_id") or "").strip():
        endpoint = ha_client_endpoint(endpoint)
        if endpoint is None:
            raise ParkingError("The selected account cannot receive this call in Home Assistant")
    registry = call_registry(hass)
    lot = get_parking_lot(hass)
    claim = lot.claim(slot, f"browser:{call.context.id}:{endpoint.endpoint_id}",
        browser_endpoint_id=endpoint.endpoint_id if endpoint.kind.is_softphone else "")
    session = claim.parked.session
    pickup_token = session.token
    application = registry.resource_for(session.call_id, "parking")
    if application is None or endpoint.endpoint_id in session.endpoint_claims:
        claim.rollback()
        raise ParkingError("This phone cannot pick up its own parked call")
    try:
        if registry.forward_call is None:
            raise ParkingError("Call forwarding is unavailable")
        resolved = {}
        if endpoint.kind.is_softphone:
            resolved["_resolved_decision"] = RouteDecision(RouteAction.ANSWER_HA,
                target=endpoint.username, entry=RosterEntry(endpoint.username,
                    metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id,
                        "accepted_browser_answer": {"action": "answer_ha",
                            "endpoint_id": endpoint.endpoint_id,
                            "media_client_id": str(call.data.get("media_client_id") or ""),
                            **{key: call.data[key] for key in ("send_video", "accept_video") if key in call.data}}}))
        task = await registry.forward_call(call_id=session.call_id, destination=endpoint.username,
            on_failure="resume", ringing_timeout=call.data.get("answer_timeout"), **resolved)
        outcome = None
        if task is not None:
            try:
                outcome = await await_forward_result(task)
            except BaseException:
                if not task.done():
                    task.cancel()
                await async_wait_for_cleanup(asyncio.gather(task, return_exceptions=True))
                raise
        if not endpoint.kind.is_softphone:
            if outcome is None or not outcome.committed_for(session):
                raise ParkingError("The selected phone did not answer the pickup")
            if claim.current:
                claim.commit()
            publish_bridge_projection(hass, session, event_type="picked_up", route_kind="parking_pickup")
            return session
        if outcome is not None and outcome.committed_for(session):
            if claim.current:
                claim.commit()
            publish_bridge_projection(hass, session, event_type="picked_up", route_kind="parking_pickup")
            return session
        raise ParkingError("The selected browser could not accept the parked call")
    except BaseException:
        try:
            # A failed handoff can leave an answered session in any route
            # state. The exact slot and retained media, not that transient
            # state, establish whether this attempt may restore parking.
            media = application.media
            if (claim.current and session.owns(pickup_token)
                    and registry.resource_for(session.call_id, "parking") is application
                    and media is not None and not media.closed.is_set()
                    and registry.resource_for(session.call_id, "relay") is media):
                _release_ha_softphone_claim(hass, session.call_id, destination=application.contact.display_name,
                                           endpoint_id=endpoint.endpoint_id)
                registry.transition(session.call_id, owner="parking", state="in_call", route_kind="parking",
                                    callee=application.contact.display_name, expected_generation=pickup_token.generation)
                session.update_metadata(endpoint_id=str(session.metadata.get("source_endpoint_id") or ""),
                                        dest_endpoint_id="", target_endpoint_id="", ring_endpoint_ids=())
                await application.resume()
        finally:
            # Keep other pickers and the return deadline out until restore
            # finishes; a caller that ended meanwhile is never resurrected.
            claim.rollback()
        raise


async def pickup_browser_call(call, endpoint, slot):
    return await pickup_phone_call(call, endpoint, slot)


async def async_park_call(call):
    """Park the selected phone's current call through its existing media owner."""
    from homeassistant.exceptions import ServiceValidationError
    runtime = require_runtime_data(call.hass)
    phone = await runtime.phones.resolve_source(call)
    endpoint = runtime.endpoints.get(phone.endpoint_id)
    identity = str(call.data.get("call_id") or (endpoint.active_call_id if endpoint else "") or "")
    session = runtime.sip.get_session(runtime.sip.resolve_session_id(identity))
    from .call_scope import call_belongs_to_endpoint
    if session is None or not call_belongs_to_endpoint(runtime.sip, identity, phone.endpoint_id):
        raise ServiceValidationError("The selected phone does not own this call")
    expected = call.data.get("expected_generation")
    if expected is not None and expected != session.generation:
        raise ServiceValidationError("The selected call generation is no longer current")
    slot = str(call.data.get("slot") or "")
    try:
        if session.owner == "local_bridge":
            application = await park_local_browser_call(call.hass, session, phone.endpoint_id, slot=slot)
        elif phone.kind.is_softphone:
            application = await park_browser_sip_call(call.hass, session.call_id, phone.endpoint_id, slot=slot)
        else:
            application = await park_established_sip_call(call.hass, session.call_id, phone.endpoint_id, slot=slot)
    except (ValueError, RuntimeError) as err:
        raise ServiceValidationError(str(err)) from err
    return {"call_id": application.session.call_id, "slot": application.parked.slot,
            "generation": application.session.generation}
