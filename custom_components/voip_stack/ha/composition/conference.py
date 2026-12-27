# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""PCM conference rooms with independent call memberships."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

from homeassistant.core import HomeAssistant

from ...apps.conference import Conference, ConferenceMember
from ...apps.conference.room import ConferenceRoom as PcmConferenceRoom, ConferenceLeg, MixerAttachment, CONFERENCE_FORMAT
from ...core.audio_format import AudioFormat
from ...core.trace import call_progress
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from ...drivers.sip.audio_conference import ConferenceControl
from ..runtime.entry import (
    call_runtime_artifacts as call_registry, conference_component, integration_services, sip_endpoint_runtime,
)
from ..presentation.occurrence_events import fire_call_occurrence
from ...pbx.application import ApplicationCall
from ...pbx.bridge.media_leg import MediaConnection, PcmAudioPort
from ...pbx.call.causes import TerminalReason
from ...pbx.call.control import CallControl
from ...pbx.call.leg_driver import LegDriver
from ...pbx.call.session import CallSession, CleanupStage
from ...pbx.call.application_receipt import ApplicationCommitReceipt


if TYPE_CHECKING:
    from ...pbx.bridge.membership import MembershipChange


class ConferenceRoom(PcmConferenceRoom):
    """Bind the existing Call and PCM participant to HA events and the room directory."""

    def __init__(self, hass: HomeAssistant, *, name: str, local_ip: str) -> None:
        super().__init__(name=name)
        self.hass = hass
        self.local_ip = local_ip
        self._audio = ConferenceControl()

    def start_mixer(self) -> None:
        if self._audio.sync(self.legs):
            if self._task is not None:
                self._task.cancel()
                self._task = None
        elif self.legs and not self._closed:
            super().start_mixer()

    def _receive_pcm(self, leg, pcm):
        if not self._audio.input(leg, pcm):
            super()._receive_pcm(leg, pcm)

    def _clear_input(self, leg):
        super()._clear_input(leg)
        self._audio.reset(leg)

    async def _dispose_leg(self, leg, *, reason):
        if self._audio.process is not None:
            self.start_mixer()
        await super()._dispose_leg(leg, reason=reason)

    def prepare_member(self, leg: ConferenceLeg, on_pcm: Callable[[bytes, AudioFormat], None],
                       on_discontinuity: Callable[[], None]) -> tuple[MixerAttachment, MediaConnection]:
        session = leg.session
        if (call_registry(self.hass).get_session(session.call_id) is not session
                or not session.live or session.control is not leg.control):
            raise RuntimeError("The conference participant no longer owns its call")
        from ..media.media_signaling import prepare_application_strategy

        leg.conference = self._audio
        prepared = leg.media.prepare_application_consumer(leg,
            make_signaling=lambda: prepare_application_strategy(self.hass, session.call_id, leg.media),
            on_pcm=on_pcm, pcm_format=CONFERENCE_FORMAT, on_discontinuity=on_discontinuity)
        return prepared.attachment, MediaConnection(prepared)

    def retire_room(self) -> None:
        manager = conference_component(self.hass)
        if manager is not None:
            manager.retire_room(self)

    def _fire(self, event: str, call_id: str, *, generation: int | None = None, **extra: object) -> None:
        if event in {"conference_participant_joined", "conference_participant_left"}:
            session = call_registry(self.hass).get_session(call_id)
            reference = generation or (session.generation if session else 0)
            label = "Joined" if event == "conference_participant_joined" else "Left"
            call_progress(logging.getLogger(__name__), reference, '%s: %s | Conference "%s" | %s present',
                          label, extra.get("caller") or "Caller", self.name, extra.get("count", 0))
        fire_call_occurrence(self.hass, event, scope="conference", call_id=call_id,
            generation=generation, details={"room": self.name, **extra})


class ConferenceManager:
    def __init__(
        self,
        hass: HomeAssistant,
        *,
        local_ip: str,
    ) -> None:
        self.hass = hass
        self.local_ip = local_ip
        self.rooms: dict[str, ConferenceRoom] = {}
        self._close_task: asyncio.Task[None] | None = None
        self._closing = False
        self._closed = False

    async def join_participation(self, room_name, session, driver, *, caller="", role="manual",
                                on_commit=None, on_connected=None, membership_change=None):
        """Adopt one existing participant after its transport is ready.

        The caller supplies the same permanent driver for an inbound call or a
        successful Dial candidate. The room owns only a PCM mixer membership;
        it never creates a call, another offer, or a protocol response.
        """
        from ...pbx.call.application_receipt import ApplicationCommitReceipt
        from ...pbx.plan.plan import ApplicationResult

        name = str(room_name or "").strip()
        if not name or self._closing or self._closed:
            return ApplicationResult.refused(TerminalReason.UNAVAILABLE, "conference_closed")
        room = self.rooms.get(name)
        created_room = False
        if room is None or room._closed:
            if not Conference.can_create(role):
                return ApplicationResult.refused(TerminalReason.UNAVAILABLE, "conference_ended")
            room = ConferenceRoom(self.hass, name=name, local_ip=self.local_ip)
            self.rooms[name] = room
            created_room = True
        if (rejected := room.policy.admission(session.call_id)) is not None:
            return ApplicationResult.refused(*rejected)
        if driver.session is not session:
            raise ValueError("The conference driver belongs to another call")
        operation = session.executor.admit("conference_join", scope="application_start")
        application = member = None
        committed = False
        undo_adoption = None
        try:
            source = await driver.acquire_source()
            await driver.prepare_answer()
            operation.require_current()
            driver.require_current()
            if self.rooms.get(name) is not room or room._closed:
                return ApplicationResult.refused(TerminalReason.UNAVAILABLE, "conference_ended")
            if (rejected := room.policy.admission(session.call_id)) is not None:
                return ApplicationResult.refused(*rejected)
            application = ConferenceApplication(session, room, driver, source.audio_leg)
            was_empty = not room.legs

            def publish():
                nonlocal member, undo_adoption
                from ...core.transactions import on_rollback
                if membership_change is not None:
                    membership_change.publish(source.audio_leg)
                session.add_resource(application.resource_name, application, application.close,
                    stage=CleanupStage.MEDIA)
                session.control.bind_application(application)
                application.control = session.control
                member = ConferenceLeg(call_id=session.call_id,
                    caller=caller or session.caller,
                    role="owner" if was_empty else role, media=source.audio_leg,
                    control=session.control, endpoint_id=driver.endpoint_id)
                room._connect_member(member)
                application.commit_receipt = ApplicationCommitReceipt.capture(
                    session, application, media=source.audio_leg)
                member.call = ApplicationCall(application)
                if on_commit is not None:
                    undo_adoption = on_commit(application.commit_receipt)
                    if callable(undo_adoption):
                        on_rollback(undo_adoption)

            operation.commit(publish)
            committed = True
            room.start_mixer()

            policy = ConferenceMember(member.call, ConferenceMemberServices(application,
                on_connected, membership_change, caller or session.caller), was_empty)
            # The committed member owns signaling completion. Cancelling its
            # invitation waiter retires pending offers, not this membership.
            answer_task = session.create_task(policy.run(),
                name=f"conference-answer:{id(application):x}")
            await asyncio.shield(answer_task)
            return ApplicationResult.accepted(application)
        except BaseException:
            if not committed:
                if callable(undo_adoption):
                    undo_adoption()
                if member is not None:
                    if member.connection is not None:
                        member.connection.rollback()
                    if room.legs.get(session.call_id) is member:
                        room.legs.pop(session.call_id)
            raise
        finally:
            operation.finish()
            if not committed and created_room and not room.legs and self.rooms.get(name) is room:
                self.rooms.pop(name)
                room._closed = True


    def retire_room(self, room: ConferenceRoom) -> None:
        """Remove only the captured room, including during same-name replacement."""
        if self.rooms.get(room.name) is room:
            del self.rooms[room.name]

    async def leave_call(self, call_id: str, reason: TerminalReason = TerminalReason.REMOTE_HANGUP) -> bool:
        for room in tuple(self.rooms.values()):
            if await room.leave(call_id, reason=reason):
                if room.closed:
                    self.retire_room(room)
                return True
        return False


    async def close(self, reason: TerminalReason = TerminalReason.LOCAL_HANGUP) -> None:
        self._closing = True
        if self._close_task is None:
            self._close_task = create_deferred_task(
                self._close(reason=reason),
                name="voip-conference-manager-close",
            )
        cleanup = self._close_task
        await async_wait_for_cleanup(cleanup)

    async def _close(self, *, reason: TerminalReason) -> None:
        try:
            rooms = list(self.rooms.values())
            self.rooms.clear()
            if rooms:
                results = await asyncio.gather(*(room.close(reason=reason) for room in rooms),
                    return_exceptions=True)
                errors = [result for result in results if isinstance(result, BaseException)]
                if len(errors) == 1:
                    raise errors[0]
                if errors:
                    raise BaseExceptionGroup("Conference room retirement failed", errors)
        finally:
            self._closed = True

    def snapshot(self) -> dict[str, Any]:
        return {name: room.snapshot() for name, room in self.rooms.items()}


def conference_manager(
    hass: HomeAssistant,
    *,
    local_ip: str,
) -> ConferenceManager:
    manager = conference_component(hass)
    if not isinstance(manager, ConferenceManager) or manager.local_ip != local_ip:
        manager = ConferenceManager(
            hass,
            local_ip=local_ip,
        )
        pbx_runtime = sip_endpoint_runtime(hass)
        if pbx_runtime is None:
            raise RuntimeError("VoIP Stack SIP runtime is unavailable")
        integration_services(hass).adopt(
            "conference_manager",
            manager,
            closer=manager.close,
        )
    return manager


@dataclass(slots=True)
class ConferenceApplication:
    """One independent membership, attached to its existing call and leg."""

    session: CallSession
    room: ConferenceRoom
    driver: LegDriver
    media: PcmAudioPort
    control: CallControl | None = None
    commit_receipt: ApplicationCommitReceipt | None = None
    owner: str = "conference"
    answered: bool = False
    outgoing: bool = False
    playback: None = None

    @property
    def application_media(self) -> None:
        """The mixer owns this port; no application PCM producer is granted."""
        return None

    @property
    def resource_name(self):
        return f"conference_application:{self.session.call_id}"

    async def answer(self) -> None:
        receipt = self.commit_receipt
        if receipt is None:
            raise RuntimeError("The conference member has no committed attachment")
        receipt.require_current()
        await self.driver.answer(connected_party=self.room.name, route_kind="conference")
        receipt.require_current()
        self.answered = True
        self.driver.activate_membership()

    async def close(self, reason):
        cause = reason if isinstance(reason, TerminalReason) else TerminalReason.COMPLETED
        await self.room.leave(self.session.call_id, reason=cause, control=self.control)


class ConferenceMemberServices:
    __slots__ = ("__host", "__on_connected", "__membership", "__caller")

    def __init__(self, host: ConferenceApplication, on_connected: Callable[[ApplicationCommitReceipt], None] | None,
                 membership_change: MembershipChange | None, caller: str) -> None:
        self.__host, self.__on_connected = host, on_connected
        self.__membership, self.__caller = membership_change, caller

    async def connected(self) -> None:
        host = self.__host
        receipt = host.commit_receipt
        if receipt is None:
            raise RuntimeError("The conference member has no committed attachment")
        receipt.require_current()
        if self.__on_connected is not None:
            self.__on_connected(receipt)
        if self.__membership is not None:
            await self.__membership.retire(host.media, host.room.name)

    def started(self) -> None:
        host = self.__host
        host.room.started(host.session.call_id)

    def joined(self) -> None:
        host = self.__host
        host.room.joined(host.session.call_id, self.__caller)


async def enter_conference_application(hass, request, local_ip):
    """Translate the admitted plan input to the room's participant contract."""
    from ..runtime.participants import application_driver
    from ...pbx.plan.plan import ApplicationDisposition

    manager = conference_manager(hass, local_ip=local_ip)
    entry = request.decision.entry
    name = str(getattr(entry, "name", "") or getattr(entry, "id", "") or request.decision.target)
    driver = request.source_driver or application_driver(hass, request.session, request.source,
        local_source=request.participant,
        source_client=getattr(request.previous, "source_client", None))
    result = await manager.join_participation(name, request.session, driver,
        membership_change=request.membership_change)
    if result.disposition is ApplicationDisposition.ACCEPTED and request.previous is not None:
        await request.previous.retire_for_route()
    return result
