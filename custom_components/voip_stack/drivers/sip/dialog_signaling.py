# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Permanent SIP callbacks follow the strategy on the current audio attachment."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol

from ...core.media.update import MediaUpdateRefusal, MediaUpdateResult
from ...core.sip_dialog import AcceptedMediaSuperseded
from ...core.transactions import on_rollback
from ...pbx.bridge.media_leg import StaleMediaConnection
from ...pbx.call.session import SessionHandoff
from . import calls as sip_calls
from .media_update import outgoing_media_result

if TYPE_CHECKING:
    from .audio_media_leg import AudioMediaLeg
    from ...core.dtmf import RtpDtmfReport
    from .sip_client_types import PreparedDialogMediaUpdate, SipDialog
    from .sip_server_state import SipInvite


type PrepareOutgoing = Callable[
    [SipDialog, SipDialog, str], Awaitable[MediaUpdateResult[SipDialog]]
]


class PrepareIncoming(Protocol):
    async def __call__(
        self, local_ip: str, previous: SipInvite, candidate: SipInvite,
        method: str, /, *, validate_owner: Callable[[], None] | None = None,
    ) -> MediaUpdateResult[SipInvite]: ...


@dataclass(slots=True)
class MediaStrategy:
    prepare: PrepareOutgoing | None = None
    prepare_incoming: PrepareIncoming | None = None
    on_info_dtmf: Callable[[str, int], None] | None = None
    on_rtp_dtmf: Callable[[RtpDtmfReport], None] | None = None
    on_info_video: Callable[[], Awaitable[None] | None] | None = None
    on_identity: Callable[[str, str], None] | None = None
    publish_identity: Callable[[], None] | None = None
    on_accepted: Callable[[SipInvite | SipDialog], None] | None = None
    endpoint_id: str = ""
    kind: str = ""


class LegMediaSignaling:
    """One fixed UAC callback surface for the lifetime of a CallLeg."""

    def __init__(self, registry, client):
        self.registry, self.client = registry, client
        self.wire_id = client.dialog_ids.call_id
        self.leg = None
        self.initial = None
        self.identity_observer = getattr(client, "on_connected_identity", None)

    def current(self):
        from ...pbx.call.phases import LegPhase
        leg = sip_calls.client_leg_for(self.registry, self.client)
        session = (self.registry.get_session(self.registry.resolve_session_id(leg.leg_id))
                   if leg is not None else None)
        if (session is None or not session.live or leg is not self.leg or leg.dialog is not self.client
                or leg.signaling is not self or leg.closed
                or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or getattr(self.client, "_closing", False)):
            return None, None, None
        owner = leg.media or self.registry.get_leg_media(session.call_id, leg.leg_id)
        audio = owner.audio if owner is not None else None
        attachment = audio.attachment if audio is not None else None
        if attachment is not None and attachment.current:
            return session, attachment, attachment.signaling
        return session, None, None

    def can_relay_video_offer(self) -> bool:
        """Only a live SIP bridge can ask its other participant for a new stream."""
        _session, _attachment, strategy = self.current()
        return strategy is not None and strategy.kind == "bridge"

    async def local_offer_admission(self, _wire_id):
        from .sip_local_media import admit_local_offer
        session, _attachment, _strategy = self.current()
        if session is None:
            raise StaleMediaConnection("The SIP signaling leg has ended")
        return await admit_local_offer(session)

    async def __call__(
        self, previous: SipDialog, candidate: SipDialog, method: str,
    ) -> PreparedDialogMediaUpdate | None:
        session, attachment, strategy = self.current()
        if session is None or self.client.dialog is not previous:
            return None
        token, control = session.token, session.control

        def validate():
            if session.control is not control:
                raise StaleMediaConnection("The SIP media owner changed during preparation")
            current, active, selected = self.current()
            if (current is not session or not session.owns(token) or active is not attachment
                    or selected is not strategy
                    or self.client.dialog is not previous and self.client.dialog is not candidate):
                raise StaleMediaConnection("The SIP media strategy changed during preparation")

        if method == "LOCAL_OFFER":
            from .media_leg_updates import prepare_accepted_leg_update
            prepared = await prepare_accepted_leg_update(self.registry, session.call_id,
                previous, candidate, validate_owner=validate)
        elif strategy is not None and strategy.prepare is not None:
            prepared = await strategy.prepare(previous, candidate, method)
        else:
            return None
        if isinstance(prepared, MediaUpdateRefusal):
            return await outgoing_media_result(prepared)
        own_validate = prepared.validate

        def preflight():
            validate()
            if own_validate is not None:
                own_validate()

        required_commit = prepared.commit_accepted

        def commit_accepted(actual):
            if not session.owns(token) or session.control is not control:
                raise AcceptedMediaSuperseded("The accepted outgoing media owner changed")
            current, active, selected = self.current()
            if current is not session or active is not attachment or selected is not strategy:
                raise AcceptedMediaSuperseded("The accepted outgoing media attachment changed")
            with SessionHandoff(self.registry, session):
                required_commit(actual)
                if method == "LOCAL_OFFER" and strategy is not None and strategy.on_accepted is not None:
                    strategy.on_accepted(actual)

        original_commit = prepared.commit

        async def commit():
            preflight()
            await original_commit()

        return await outgoing_media_result(replace(prepared, commit=commit, validate=preflight,
            commit_accepted=commit_accepted))

    def info_dtmf(self, digit, duration_ms):
        _session, _attachment, strategy = self.current()
        if strategy is not None and strategy.on_info_dtmf is not None:
            return strategy.on_info_dtmf(digit, duration_ms)

    async def info_video(self):
        _session, _attachment, strategy = self.current()
        if strategy is not None and strategy.on_info_video is not None:
            import inspect
            result = strategy.on_info_video()
            return await result if inspect.isawaitable(result) else result

    def connected_identity(self, name, uri):
        session, _attachment, strategy = self.current()
        if session is None:
            return
        if self.identity_observer is not None:
            self.identity_observer(name, uri)
        if strategy is not None and strategy.on_identity is not None:
            strategy.on_identity(name, uri)


def ensure_leg_signaling(registry, client) -> LegMediaSignaling:
    """Install the permanent callback surface; later routes only create tokens."""
    from .audio_media_leg import AudioMediaLeg
    from ...core.transactions import preserve
    binding = getattr(client, "_media_signaling", None)
    if binding is None:
        binding = LegMediaSignaling(registry, client)
        client._media_signaling = binding
        client.on_media_update = binding
        client.on_info_dtmf = binding.info_dtmf
        client.on_info_video = binding.info_video
        client.on_connected_identity = binding.connected_identity
    elif binding.registry is not registry:
        raise RuntimeError("The SIP signaling owner belongs to another runtime")
    leg = sip_calls.client_leg_for(registry, client)
    if leg is not None:
        if leg.dialog is not client or leg.signaling is not None and leg.signaling is not binding:
            raise StaleMediaConnection("The SIP CallLeg changed its signaling owner")
        preserve(binding, "leg")
        preserve(leg, "signaling")
        binding.leg = leg
        leg.signaling = binding
        if leg.media is not None and isinstance(leg.media.audio, AudioMediaLeg):
            bind_audio_signaling(leg.media.audio, binding)
    return binding


def media_strategy_is_current(client, prepare):
    binding = getattr(client, "_media_signaling", None)
    if binding is None or client.on_media_update is not binding:
        return False
    _session, _attachment, strategy = binding.current()
    return strategy is not None and strategy.prepare is prepare


def publish_connection_identity(prepared):
    """Notify identity only after the complete connection became current."""
    from ...core.transactions import after_commit
    captured = tuple(prepared)

    def publish():
        seen = set()
        for item in captured:
            attachment = getattr(item, "attachment", None)
            strategy = getattr(attachment, "signaling", None)
            if (attachment is not None and attachment.current and strategy is not None
                    and strategy.publish_identity is not None and id(strategy) not in seen):
                seen.add(id(strategy))
                strategy.publish_identity()

    after_commit(publish)


def bind_audio_signaling(audio: AudioMediaLeg, binding: LegMediaSignaling) -> None:
    """Publish the exact SIP dispatcher on its actual audio backend."""
    previous = audio.signaling
    if previous is binding:
        return

    def restore() -> None:
        if audio.signaling is binding:
            audio.signaling = previous

    on_rollback(restore)
    audio.signaling = binding
