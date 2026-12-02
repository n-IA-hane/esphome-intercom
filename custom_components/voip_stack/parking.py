"""Parking applications share the normal SIP, media and forwarding owners."""
from .call_activity import CallActivityKind
from .fsm import TerminalReason


import asyncio
from contextlib import aclosing
from dataclasses import dataclass
import logging
from typing import ClassVar

from .session_cleanup import async_wait_for_cleanup
from .call_deadlines import CallDeadline
from .endpoint_lifecycle import call_registry
from .endpoint_session import SessionHandoff, TerminationIntent
from .local_application import LocalCallApplication, attach_local_application
from .parking_lot import ParkingError, ParkingLot
from .parking_config import DEFAULT_SLOTS, parking_settings, parse_parking_address
from .roster import RosterEntry
from .router import RouteAction, RouteDecision
from .routing_selection import DestinationSelection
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
    pickup_selection: DestinationSelection | None = None

    async def before_route(self):
        await self.stop_music()

    def authorizes_browser_answer(self, session, endpoint_id):
        claim = self.parked.claim
        return claim is not None and claim.authorizes_browser_answer(session, endpoint_id)

    async def retire_for_route(self, *, pending_browser=False):
        claim = self.parked.claim
        if pending_browser and claim is not None and claim.current:
            return
        await super().retire_for_route(pending_browser=pending_browser)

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
            return (self.session.owns(token) and self.session.control.application is self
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
            self.session.record_activity(CallActivityKind.PARKED, slot=self.parked.slot)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not current():
                return
            _LOGGER.exception("Parking setup failed call_id=%s", self.session.call_id)
            registry.request_termination(token.call_id,
                TerminationIntent(TerminalReason.ROUTE_FAILED, response_status=503, detail='parking_failed'), generation=token.generation)

    async def resume(self):
        self.require_current()
        if self.media is None:
            await self.answer()
        if self.settings.get("hold_media") and (self.music_task is None or self.music_task.done()):
            self.music_task = self.session.create_task(self._music(), name="parking-hold-audio")

    async def restore_failed_pickup(self, claim, picker, control):
        """Restore only this reservation's retained media after failed routing."""
        from .participant_control import release_browser_participant
        registry, session, media = call_registry(self.hass), self.session, self.media
        if (not claim.current or not session.live
                or registry.get_session(session.call_id, generation=session.generation) is not session
                or session.control is not control or control.application is not self
                or registry.resource_for(session.call_id, "parking") is not self
                or media is None or media.closed.is_set()
                or registry.resource_for(session.call_id, "relay") is not media):
            return
        # The common route rollback must already have restored this authority.
        # Retaining its slot/media does not authorize an old pickup to reinstall
        # it over a successor that took control while routing was awaited.
        with registry.state_operation():
            release_browser_participant(self.hass, session, cause=TerminalReason.CANCELLED,
                destination=self.contact.display_name, endpoint_id=picker)
            registry.transition(session.call_id, state="in_call", route_kind="parking",
                callee=self.contact.display_name, expected_generation=session.generation,
                expected_control=control)
            session.update_metadata(endpoint_id=str(session.metadata.get("source_endpoint_id") or ""),
                dest_endpoint_id="", target_endpoint_id="", ring_endpoint_ids=())
        await self.resume()

    async def _return(self, claim):
        registry = call_registry(self.hass)
        destination = self.parked.return_destination
        if not destination:
            await registry.terminate_call_wait(self.session.call_id, reason=TerminalReason.TIMEOUT, detail='parking_timeout')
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
                registry.request_termination(token.call_id, TerminationIntent(TerminalReason.TIMEOUT, detail='parking_return_timeout'),
                                             generation=token.generation)
        if timeout is not None:
            deadline = CallDeadline(registry, self.session, f"parking_return:{self.session.call_id}", expired)
            deadline.arm(self.hass.loop, timeout)


async def start_parking_application(hass, session, invite, local_ip, *, slot="", parker="", previous=None, media=None, source_client=None, local_source=None, selection=None):
    lot = get_parking_lot(hass)
    settings = parking_settings(hass)
    parked = lot.reserve(session, slot=slot, parker=parker,
                         return_destination=str(settings.get("return_destination") or parker))
    registry = call_registry(hass)
    try:
        with SessionHandoff(registry, session):
            return _attach_parking_application(hass, session, invite, local_ip,
                lot=lot, parked=parked, settings=settings, previous=previous,
                media=media, source_client=source_client, local_source=local_source, selection=selection)
    except BaseException:
        lot.release(parked)
        raise


def _attach_parking_application(hass, session, invite, local_ip, *, lot, parked,
                                settings, previous=None, media=None,
                                source_client=None, local_source=None, binding=None, selection=None):
    """Publish parking policy inside the caller's synchronous owner transaction."""
    registry = call_registry(hass)
    # Publish the new owner after its contact and media bindings are installed.
    with registry.state_operation():
        current = registry.transition(session.call_id, owner="parking", route_kind="parking",
            state="in_call" if media is not None or binding is not None else session.state,
            expected_generation=session.generation, expected_control=session.control, expected_revision=session.revision)
        if current is None:
            lot.release(parked)
            raise ParkingError("The call changed before it could be parked")
        if binding is not None:
            application = binding.attach(ParkingCall, _parking_contact(parked.slot),
                previous=previous, lot=lot, parked=parked, settings=settings, pickup_selection=selection)
        else:
            application = attach_local_application(ParkingCall, hass, session, invite,
                _parking_contact(parked.slot), local_ip,
                previous=previous, local_source=local_source, lot=lot, parked=parked, settings=settings,
                pickup_selection=selection,
                **({"source_client": source_client} if source_client is not None else {}))
            if media is not None:
                application.media, application.answered = media, True
                media.bind_application(application)
        if previous is not None:
            previous.cancel_deadline()
            registry.release_resource(session.call_id, f"{previous.owner}:{session.call_id}", value=previous)
        session.create_task(application.run(), name="parking-start")
        return application


async def park_call(hass, call_id, parker, *, slot="", referrer=None, refer_transaction=None):
    """Move one retained participant into a slot through the current control."""
    registry = call_registry(hass)
    from .participant_control import ParticipantUnavailable
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is None or not session.live or session.state != "in_call":
        raise ParkingError("Select an established conversation to park")
    control = session.control
    lot, settings = get_parking_lot(hass), parking_settings(hass)
    prepared = parked = None
    try:
        async def complete(intent: TerminationIntent):
            registry.request_termination(session.call_id, intent,
                generation=session.generation)
        prepared = await control.prepare_application_handoff(hass, parker, complete,
            wire_id=call_id, referrer=referrer, transaction=refer_transaction)
        if get_parking_lot(hass) is not lot:
            raise ParkingError("The parking configuration changed before commit")
        # Preparation can yield while the configured policy changes. Commit
        # the policy accepted now, including an explicit unlimited timeout.
        settings = parking_settings(hass)

        def install(binding):
            nonlocal parked
            operator = prepared.operator_endpoint_id
            parked = lot.reserve(session, slot=slot, parker=operator,
                return_destination=str(settings.get("return_destination") or operator))
            return _attach_parking_application(hass, session, None, "",
                lot=lot, parked=parked, settings=settings, binding=binding,
                selection=prepared.departing_selection)

        application = prepared.commit(install)
        await prepared.finish(application.contact.display_name)
        return application
    except BaseException as error:
        if prepared is not None and prepared.committed:
            # Retirement may outlive pickup/forward in the same generation.
            # Neither its reservation nor its call belongs to this operation
            # after another control has adopted them.
            with registry.state_operation():
                if prepared.owns_committed_application():
                    if parked is not None:
                        lot.release(parked)
                    registry.request_termination(session.call_id,
                        TerminationIntent(TerminalReason.ROUTE_FAILED, detail='parking_failed'),
                        generation=session.generation)
        else:
            if parked is not None:
                lot.release(parked)
            if prepared is not None:
                await prepared.rollback()
        if isinstance(error, ParticipantUnavailable):
            raise ParkingError(str(error)) from error
        raise


async def route_parking_call(runtime, invite, decision, registry, source_endpoint):
    from .inbound_routing.local import _claim_source

    if decision.entry.metadata["parking_mode"] in {"directed_pickup", "pickup"}:
        preliminary = registry.get_session(invite.call_id)
        if preliminary is not None:
            from .endpoint_session import SessionPhase, SipTerminationDisposition, TerminationInitiator

            # A completed initial route window owns no dialog or media yet.
            # Retire only that exact generation before joining the retained call.
            if (preliminary.phase is not SessionPhase.CONNECTING
                    or preliminary.control.application is not None
                    or preliminary.answer_committed or preliminary.endpoint_claims
                    or preliminary.legs or preliminary.resources
                    or any(not task.done() for task in preliminary.tasks)
                    or preliminary.artifacts.pending_route is not None
                    or preliminary.artifacts.pending_invite is not None
                    or ("initial", invite.call_id) not in preliminary.artifacts.routing_decisions):
                return SipInviteResult(486, "Busy Here")
            barrier = registry.request_termination(invite.call_id,
                TerminationIntent(TerminalReason.FORWARDED, initiator=TerminationInitiator.ROUTING,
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
                                       slot=decision.entry.metadata["parking_slot"], selection=decision.selection)
    except ParkingError:
        registry.request_termination(session.call_id, TerminationIntent(TerminalReason.UNAVAILABLE, response_status=486, detail='parking_unavailable'))
        return SipInviteResult(486, "Busy Here")
    return SipInviteResult(180, "Ringing", defer_final=True)


async def prepare_parking_pickup(hass, invite, slot, local_ip):
    """Reserve a slot and submit its retained call to the common pickup."""
    if not invite.identified_source_endpoint_id:
        return SipInviteResult(403, "Forbidden")
    try:
        claim = get_parking_lot(hass).claim(slot, invite.call_id)
    except ParkingError:
        return SipInviteResult(480, "Temporarily Unavailable")
    try:
        return await claim.parked.session.control.prepare_incoming_pickup(hass, invite,
            local_ip, reservation=claim, route_kind="parking_pickup")
    except BaseException:
        claim.rollback()
        raise


async def pickup_phone_call(call, endpoint, slot):
    """Translate a slot reservation into the common receiving-phone pickup."""
    from .pickup_destination import pickup_destination
    from .call_pickup import run_pickup
    from homeassistant.exceptions import ServiceValidationError

    destination = pickup_destination(call, endpoint)
    claim = destination.claim_parking(get_parking_lot(call.hass), slot)
    session, control = claim.parked.session, claim.parked.session.control
    application = control.application
    try:
        if application is None or getattr(application, "parked", None) is not claim.parked:
            raise ParkingError("The parking application changed before pickup")
        try:
            return await run_pickup(call, destination, session,
                reservation=claim)
        except BaseException:
            await application.restore_failed_pickup(claim, destination.endpoint.endpoint_id, control)
            raise
    except ServiceValidationError as error:
        raise ParkingError(str(error)) from error
    finally:
        # The slot remains reserved until retained media and control are back.
        claim.rollback()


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
        application = await park_call(call.hass, session.call_id, phone.endpoint_id, slot=slot)
    except (ValueError, RuntimeError) as err:
        raise ServiceValidationError(str(err)) from err
    return {"call_id": application.session.call_id, "slot": application.parked.slot,
            "generation": application.session.generation}
