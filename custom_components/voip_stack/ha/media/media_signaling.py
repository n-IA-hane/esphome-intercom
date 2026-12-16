# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Permanent SIP leg dispatch, with route strategy owned by its media token.

SIP callbacks are installed once. A PBX connection publishes its prepared
strategy by publishing the same AudioAttachment that consumes its packets.
Restoring an attachment therefore restores signaling and events as well.
"""

from __future__ import annotations

from dataclasses import replace
from functools import partial

from ...core.media.update import MediaUpdateRefusal
from ...drivers.sip import calls as sip_calls
from ...drivers.sip.dialog_signaling import MediaStrategy, ensure_leg_signaling, media_strategy_is_current
from ...pbx.bridge.media_leg import StaleMediaConnection
from ...pbx.call.session import SessionHandoff


def incoming_media_strategy(hass, kind, *, endpoint_id="", on_accepted=None):
    """The listener is fixed; this token selects its current connected policy."""
    from .media_renegotiation import _prepare_route_media_update
    return MediaStrategy(prepare_incoming=partial(_prepare_route_media_update, hass),
        on_accepted=on_accepted, endpoint_id=endpoint_id, kind=kind)


def audio_leg_binding(hass, call_id, audio):
    from ..runtime.entry import require_runtime_data
    registry = require_runtime_data(hass).sip
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is None or not session.live:
        raise StaleMediaConnection("The prepared connection has no live call")
    if audio.signaling is not None:
        return audio.signaling
    for leg in session.legs.values():
        if leg.media is not None and leg.media.audio is audio and hasattr(leg.dialog, "dialog_ids"):
            return ensure_leg_signaling(registry, leg.dialog)
    return None


def _direct_info_event(hass, binding):
    def received(digit, _duration_ms):
        from ..sip.in_dialog import call_digits
        session, _attachment, _strategy = binding.current()
        if session is not None:
            call_digits(hass).receive(call_id=session.call_id, dest_call_id="",
                caller=session.caller, callee=session.callee,
                side="left" if binding.leg.role == "caller" else "right",
                digit=digit, transport="sip_info")
    return received


def prepare_application_strategy(hass, call_id, audio, *, application=None, client=None):
    """One application contract strategy for PCM apps and conference members."""
    from ..runtime.entry import require_runtime_data
    from ...drivers.sip.media_leg_updates import prepare_application_leg_update
    from ...drivers.sip.application_source import application_source_from_dialog

    registry = require_runtime_data(hass).sip
    binding = ensure_leg_signaling(registry, client) if client is not None else audio_leg_binding(hass, call_id, audio)

    def rtp_event(report):
        if not report.first:
            return
        session = registry.get_session(registry.resolve_session_id(call_id))
        if session is None or not session.live:
            return
        leg = next((leg for leg in session.legs.values()
            if leg.media is not None and leg.media.audio is audio), None)
        if leg is None:
            return
        from ..sip.in_dialog import call_digits
        call_digits(hass).receive(call_id=session.call_id, dest_call_id="",
            caller=session.caller, callee=session.callee,
            side="left" if leg.role == "caller" else "right",
            digit=report.digit, transport="rtp_event")
    def project(accepted):
        if application is None:
            return
        session = (binding.current()[0] if binding is not None else
            registry.get_session(registry.resolve_session_id(call_id)))
        if session is None:
            return
        # A local application may retain only PCM facts. The bound SIP leg
        # owns the hop budget and the call policy owns the outgoing line.
        source = (application_source_from_dialog(accepted, call_id=session.call_id,
            caller=session.caller, target=session.callee, allow_video=True,
            trunk_id=str(session.routing_origin.inbound_trunk_id or ""),
            max_forwards=binding.client.max_forwards, outbound_trunk_id=session.policy.outbound_trunk_id)
            if binding is not None else accepted)
        application.update_source(source)
        owner = registry.get_leg_media(session.call_id, application.owner_leg_id)
        stream = owner.video if owner is not None else None
        consumer = stream.attachment.owner if stream is not None and stream.attachment is not None else None
        from ...drivers.sip.video_media_leg import VideoHoldConnection
        application.video_hold = consumer if isinstance(consumer, VideoHoldConnection) else None
        for resource in session.resources:
            if getattr(resource.value, "media", None) is application:
                resource.value.invite = source
        if registry.artifact_for(session.call_id, "pending_invite") is not None:
            registry.set_pending_invite(session.call_id, source)

    if binding is None:
        return replace(incoming_media_strategy(hass, "application", on_accepted=project),
            on_rtp_dtmf=rtp_event)

    async def prepare(previous, candidate, method):
        session, attachment, strategy = binding.current()
        if session is None or not media_strategy_is_current(binding.client, prepare):
            return MediaUpdateRefusal.MISSING_ATTACHMENT

        def validate():
            current, active, selected = binding.current()
            if current is not session or active is not attachment or selected is not strategy:
                raise StaleMediaConnection("The application signaling connection changed")

        result = await prepare_application_leg_update(registry, session.call_id, previous, candidate,
            validate_owner=validate)
        def commit_accepted(accepted):
            validate()
            with SessionHandoff(registry, session):
                result.commit_accepted(accepted)
                project(accepted)

        return replace(result, commit_accepted=commit_accepted)

    def info(digit, duration_ms):
        if application is not None:
            if application.on_dtmf is not None:
                application.on_dtmf("left", digit, "sip_info")
        else:
            _direct_info_event(hass, binding)(digit, duration_ms)
    return MediaStrategy(prepare=prepare, on_info_dtmf=info, on_rtp_dtmf=rtp_event,
        on_accepted=project, kind="application")


def prepare_bridge_audio_strategies(hass, call_id, relay, source_leg_id, destination_leg_id):
    """Prepare both endpoint strategies on the same tokens as the RTP route."""
    from .bridge_media_updates import bridge_media_binder
    from ..sip.in_dialog import call_digits
    from ..runtime.entry import require_runtime_data
    registry = require_runtime_data(hass).sip
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is None or not session.live:
        raise StaleMediaConnection("The prepared bridge has no live call")
    source_binding, target_binding = relay.left_media.signaling, relay.right_media.signaling
    source_client = (source_binding.client if source_binding is not None else
        sip_calls.sip_client_for(registry, source_leg_id))
    destination_client = (target_binding.client if target_binding is not None else
        sip_calls.sip_client_for(registry, destination_leg_id))
    events = call_digits(hass).bind_bridge(relay, call_id=call_id,
        dest_call_id=destination_leg_id, caller=session.caller, callee=session.callee,
        client=destination_client, source_client=source_client, source_leg_id=source_leg_id)
    builder = bridge_media_binder(hass)
    for side, client, prepared in zip(("left", "right"),
            (source_client, destination_client), relay.prepared_attachments, strict=True):
        if client is None:
            strategy = incoming_media_strategy(hass, "bridge")
        else:
            ensure_leg_signaling(registry, client)
            strategy = (builder.prepare_pair(client, relay, source_call_id=call_id,
                source_client=source_client) if side == "right" else
                builder.prepare_side(client, relay, source_call_id=call_id, side=side))
        on_info_dtmf, on_info_video = events[side]
        prepared.attachment.signaling = replace(strategy, on_info_dtmf=on_info_dtmf, on_info_video=on_info_video)
