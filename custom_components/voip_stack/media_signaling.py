"""Permanent SIP leg dispatch, with route strategy owned by its media token.

SIP callbacks are installed once. A PBX connection publishes its prepared
strategy by publishing the same AudioAttachment that consumes its packets.
Restoring an attachment therefore restores signaling and events as well.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from .media_leg import StaleMediaConnection


@dataclass(slots=True)
class MediaStrategy:
    prepare: object = None
    prepare_incoming: object = None
    on_info_dtmf: object = None
    on_rtp_dtmf: object = None
    on_info_video: object = None
    on_identity: object = None
    publish_identity: object = None
    on_accepted: object = None
    endpoint_id: str = ""
    kind: str = ""


def incoming_media_strategy(kind, *, endpoint_id="", on_accepted=None):
    """The listener is fixed; this token selects its current connected policy."""
    from .media_renegotiation import _prepare_route_media_update
    return MediaStrategy(prepare_incoming=_prepare_route_media_update,
        on_accepted=on_accepted, endpoint_id=endpoint_id, kind=kind)


async def prepare_incoming_media_update(hass, local_ip, previous, candidate, method):
    """Dispatch a UAS offer through the exact current consumer token."""
    from .runtime_data import require_runtime_data
    from .sip_listener import SipInviteResult
    from .media_renegotiation import _prepare_route_media_update

    registry = require_runtime_data(hass).sip
    session = registry.get_session(registry.resolve_session_id(candidate.call_id))
    owner = registry.get_leg_media(session.call_id, candidate.call_id) if session is not None else None
    attachment = owner.audio.attachment if owner is not None and owner.audio is not None else None
    if attachment is None:
        # A preanswered leg has no consumer yet. Its own core boundary validates
        # the pending source descriptor and disallows an intervening route.
        return await _prepare_route_media_update(hass, local_ip, previous, candidate, method)
    strategy = attachment.signaling
    if strategy is None or not attachment.current:
        return SipInviteResult(488, "Not Acceptable Here")
    token, control = session.token, session.control

    def validate():
        if session.control is not control:
            raise StaleMediaConnection("The incoming SIP media owner changed during preparation")
        if (registry.get_session(token.call_id, generation=token.generation) is not session
                or not session.live or not session.owns(token)
                or registry.get_leg_media(session.call_id, candidate.call_id) is not owner
                or not attachment.current or attachment.signaling is not strategy):
            raise StaleMediaConnection("The incoming SIP media strategy changed during preparation")

    if method == "LOCAL_OFFER":
        from .media_leg_updates import prepare_accepted_leg_update
        prepared = await prepare_accepted_leg_update(hass, session.call_id, previous, candidate,
            validate_owner=validate)
        result = SipInviteResult(200, "OK", media_contract=candidate,
            commit=prepared.commit, rollback=prepared.rollback,
            validate=prepared.validate, on_committed=prepared.on_committed)
    elif strategy.prepare_incoming is not None:
        result = await strategy.prepare_incoming(hass, local_ip, previous, candidate, method,
            validate_owner=validate)
    else:
        return SipInviteResult(488, "Not Acceptable Here")
    if not 200 <= result.status < 300:
        return result
    old_validate, notification = result.validate, result.on_committed

    def preflight():
        validate()
        if old_validate is not None:
            old_validate()

    def published(actual):
        if (not session.owns(token) or session.control is not control
                or not attachment.current or attachment.signaling is not strategy):
            return
        if notification is not None:
            notification(actual)
        if method == "LOCAL_OFFER" and strategy.on_accepted is not None and attachment.current:
            strategy.on_accepted(actual)

    original_commit = result.commit

    async def commit():
        preflight()
        if original_commit is not None:
            await original_commit()

    return replace(result, commit=commit, validate=preflight, on_committed=published)


class LegMediaSignaling:
    """One fixed UAC callback surface for the lifetime of a CallLeg."""

    def __init__(self, hass, registry, client):
        self.hass, self.registry, self.client = hass, registry, client
        self.wire_id = client.dialog_ids.call_id
        self.leg = None
        self.initial = None
        self.identity_observer = getattr(client, "on_connected_identity", None)

    def current(self):
        from .endpoint_session import LegPhase
        leg = self.registry.client_leg_for(self.client)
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
        return session, None, self.initial if audio is None or audio._initial_receive else None

    async def local_offer_admission(self, _wire_id):
        from .sip_local_media import admit_local_offer
        session, _attachment, _strategy = self.current()
        if session is None:
            raise StaleMediaConnection("The SIP signaling leg has ended")
        return await admit_local_offer(self.hass, session.call_id)

    async def __call__(self, previous, candidate, method):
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
            prepared = await prepare_accepted_leg_update(self.hass, session.call_id,
                previous, candidate, validate_owner=validate)
        elif strategy is not None and strategy.prepare is not None:
            prepared = await strategy.prepare(previous, candidate, method)
        else:
            return None
        if prepared is None:
            return None
        own_validate = getattr(prepared, "validate", None)

        def preflight():
            validate()
            if own_validate is not None:
                own_validate()

        notification = getattr(prepared, "on_committed", None)

        def published(actual):
            if not session.owns(token) or session.control is not control:
                return
            if notification is not None:
                notification(actual)
            if method == "LOCAL_OFFER" and strategy is not None and strategy.on_accepted is not None:
                current, active, selected = self.current()
                if current is session and active is attachment and selected is strategy:
                    strategy.on_accepted(actual)

        original_commit = prepared.commit

        async def commit():
            preflight()
            await original_commit()

        return replace(prepared, commit=commit, validate=preflight, on_committed=published)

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


def ensure_leg_signaling(hass, client):
    """Install the permanent callback surface; later routes only create tokens."""
    from .runtime_data import require_runtime_data
    registry = require_runtime_data(hass).sip
    binding = getattr(client, "_media_signaling", None)
    if binding is None:
        binding = LegMediaSignaling(hass, registry, client)
        client._media_signaling = binding
        client.on_media_update = binding
        client.on_info_dtmf = binding.info_dtmf
        client.on_info_video = binding.info_video
        client.on_connected_identity = binding.connected_identity
    elif binding.registry is not registry:
        raise RuntimeError("The SIP signaling owner belongs to another runtime")
    leg = registry.client_leg_for(client)
    if leg is not None:
        if leg.dialog is not client or leg.signaling is not None and leg.signaling is not binding:
            raise StaleMediaConnection("The SIP CallLeg changed its signaling owner")
        binding.leg = leg
        leg.signaling = binding
        if leg.media is not None and leg.media.audio is not None:
            leg.media.audio.signaling = binding
    return binding


def media_strategy_is_current(client, prepare):
    binding = getattr(client, "_media_signaling", None)
    if binding is None or client.on_media_update is not binding:
        return False
    _session, _attachment, strategy = binding.current()
    return strategy is not None and strategy.prepare is prepare


def set_initial_strategy(hass, client, strategy):
    """Describe an endpoint before its first PCM consumer is attached."""
    binding = ensure_leg_signaling(hass, client)
    binding.initial = strategy
    return strategy


def prepare_audio_strategy(hass, client, prepared, strategy):
    """The prepared token is the only mutable publication target."""
    ensure_leg_signaling(hass, client)
    if prepared.committed:
        raise StaleMediaConnection("A live media strategy cannot be replaced outside its token")
    prepared.attachment.signaling = strategy
    return strategy


def publish_connection_identity(prepared):
    """Notify identity only after the complete connection became current."""
    seen = set()
    for item in prepared:
        attachment = getattr(item, "attachment", None)
        strategy = getattr(attachment, "signaling", None)
        if (attachment is not None and attachment.current and strategy is not None
                and strategy.publish_identity is not None and id(strategy) not in seen):
            seen.add(id(strategy))
            strategy.publish_identity()


def audio_leg_binding(hass, call_id, audio):
    from .runtime_data import require_runtime_data
    registry = require_runtime_data(hass).sip
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is None or not session.live:
        raise StaleMediaConnection("The prepared connection has no live call")
    if audio.signaling is not None:
        return audio.signaling
    for leg in session.legs.values():
        if leg.media is not None and leg.media.audio is audio and hasattr(leg.dialog, "dialog_ids"):
            return ensure_leg_signaling(hass, leg.dialog)
    return None


def _direct_info_event(hass, binding):
    def received(digit, _duration_ms):
        from .dtmf_events import publish_dtmf_event
        session, _attachment, _strategy = binding.current()
        if session is not None:
            publish_dtmf_event(hass, call_id=session.call_id, dest_call_id="",
                caller=session.caller, callee=session.callee,
                side="left" if binding.leg.role == "caller" else "right",
                digit=digit, transport="sip_info")
    return received


def initial_browser_signaling(hass, client, endpoint_id, device_id):
    """Set endpoint intent before its initial INVITE, without a route callback."""
    from .browser_dialog_updates import browser_media_strategy
    binding = ensure_leg_signaling(hass, client)
    strategy = browser_media_strategy(hass, client, endpoint_id, device_id)
    strategy.on_info_dtmf = _direct_info_event(hass, binding)
    strategy.on_accepted = lambda accepted: publish_browser_accepted(hass, binding,
        endpoint_id, device_id, accepted)
    binding.initial = strategy
    return binding


def publish_browser_accepted(hass, binding, endpoint_id, device_id, accepted):
    from .browser_media_descriptor import browser_media_descriptor
    from .local_call_media import ApplicationCallSource
    from .media_session_updates import commit_audio_session_update
    from .runtime_data import require_runtime_data

    session, _attachment, _strategy = binding.current()
    if session is None:
        return
    descriptor = browser_media_descriptor(binding.registry, session.call_id, endpoint_id)
    if isinstance(descriptor, dict) and isinstance(descriptor.get("invite"), ApplicationCallSource):
        previous = descriptor["invite"]
        descriptor["invite"] = ApplicationCallSource.from_peer_dialog(accepted,
            call_id=session.call_id, caller=session.caller, target=session.callee, allow_video=True,
            trunk_id=str(session.metadata.get("inbound_trunk_id") or ""),
            max_forwards=previous.max_forwards, outbound_trunk_id=previous.outbound_trunk_id)
        descriptor["video_direction"] = accepted.local_video_direction
    runtime = require_runtime_data(hass)
    active = runtime.media.sessions_for("audio").get((session.call_id, endpoint_id))
    if active is not None and active.audio_leg.signaling is binding:
        commit_audio_session_update(active, accepted,
            dtmf_payload_type=accepted.dtmf_payload_type, dtmf_events=accepted.dtmf_events)
    # The accepted contract and the currently owned descriptor form one
    # observable revision even when the call remains answered throughout.
    session.state_changed()


def prepare_browser_audio_strategy(hass, call_id, endpoint_id, prepared):
    """Prepare browser signaling for this exact target leg and PCM token."""
    from .browser_dialog_updates import browser_media_strategy
    from .browser_media_descriptor import browser_media_descriptor
    from .runtime_data import require_runtime_data
    binding = audio_leg_binding(hass, call_id, prepared.leg)
    if binding is None:
        prepared.attachment.signaling = incoming_media_strategy("browser", endpoint_id=endpoint_id)
        return
    registry = binding.registry
    session = registry.get_session(registry.resolve_session_id(call_id))
    descriptor = browser_media_descriptor(registry, call_id, endpoint_id)
    gateway = descriptor.get("gateway_video") if isinstance(descriptor, dict) else None
    endpoint = require_runtime_data(hass).endpoints.get(endpoint_id)
    device_id = str(getattr(endpoint, "device_id", "") or session.metadata.get("source_device_id") or "")
    if gateway is not None and gateway.source_client is binding.client:
        strategy = gateway.media_strategy()
    else:
        strategy = browser_media_strategy(hass, binding.client, endpoint_id,
            device_id, source_call_id=call_id)
        strategy.on_accepted = lambda accepted: publish_browser_accepted(hass, binding,
            endpoint_id, device_id, accepted)
    strategy.on_info_dtmf = _direct_info_event(hass, binding)
    prepared.attachment.signaling = strategy


def prepare_application_strategy(hass, call_id, media, *, client=None):
    """One application contract strategy for PCM apps and conference members."""
    from .runtime_data import require_runtime_data
    from .media_leg_updates import prepare_application_leg_update
    from .local_call_media import ApplicationCallSource, LocalCallMedia

    registry = require_runtime_data(hass).sip
    audio = media.audio_leg if isinstance(media, LocalCallMedia) else media
    binding = ensure_leg_signaling(hass, client) if client is not None else audio_leg_binding(hass, call_id, audio)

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
        from .dtmf_events import publish_dtmf_event
        publish_dtmf_event(hass, call_id=session.call_id, dest_call_id="",
            caller=session.caller, callee=session.callee,
            side="left" if leg.role == "caller" else "right",
            digit=report.digit, transport="rtp_event")
    def project(accepted):
        if not isinstance(media, LocalCallMedia):
            return
        session = (binding.current()[0] if binding is not None else
            registry.get_session(registry.resolve_session_id(call_id)))
        if session is None:
            return
        old = media.invite
        source = (ApplicationCallSource.from_peer_dialog(accepted, call_id=session.call_id,
            caller=session.caller, target=session.callee, allow_video=True,
            trunk_id=str(session.metadata.get("inbound_trunk_id") or ""),
            max_forwards=old.max_forwards, outbound_trunk_id=old.outbound_trunk_id)
            if binding is not None else accepted)
        media.update_source(source)
        owner = registry.get_leg_media(session.call_id, media.owner_leg_id)
        stream = owner.video if owner is not None else None
        consumer = stream.attachment.owner if stream is not None and stream.attachment is not None else None
        from .video_media_leg import VideoHoldConnection
        media.video_hold = consumer if isinstance(consumer, VideoHoldConnection) else None
        for resource in session.resources:
            if getattr(resource.value, "media", None) is media:
                resource.value.invite = source
        if registry.artifact_for(session.call_id, "pending_invite") is not None:
            registry.set_pending_invite(session.call_id, source)

    if binding is None:
        return replace(incoming_media_strategy("application", on_accepted=project),
            on_rtp_dtmf=rtp_event)

    async def prepare(previous, candidate, method):
        session, attachment, strategy = binding.current()
        if session is None or not media_strategy_is_current(binding.client, prepare):
            return None

        def validate():
            current, active, selected = binding.current()
            if current is not session or active is not attachment or selected is not strategy:
                raise StaleMediaConnection("The application signaling connection changed")

        result = await prepare_application_leg_update(hass, session.call_id, previous, candidate,
            validate_owner=validate)
        notification = result.on_committed

        def published(accepted):
            if notification is not None:
                notification(accepted)
            project(accepted)
        return replace(result, on_committed=published)

    def info(digit, duration_ms):
        if isinstance(media, LocalCallMedia):
            if media.on_dtmf is not None:
                media.on_dtmf("left", digit, "sip_info")
        else:
            _direct_info_event(hass, binding)(digit, duration_ms)
    return MediaStrategy(prepare=prepare, on_info_dtmf=info, on_rtp_dtmf=rtp_event,
        on_accepted=project, kind="application")


def prepare_bridge_audio_strategies(hass, call_id, relay, source_leg_id, destination_leg_id):
    """Prepare both endpoint strategies on the same tokens as the RTP route."""
    from .bridge_media_updates import BridgeMediaUpdateBinder
    from .dtmf_events import attach_dtmf_event_bridge
    from .runtime_data import require_runtime_data
    registry = require_runtime_data(hass).sip
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is None or not session.live:
        raise StaleMediaConnection("The prepared bridge has no live call")
    source_binding, target_binding = relay.left_media.signaling, relay.right_media.signaling
    source_client = (source_binding.client if source_binding is not None else
        registry.sip_client_for(source_leg_id))
    destination_client = (target_binding.client if target_binding is not None else
        registry.sip_client_for(destination_leg_id))
    events = attach_dtmf_event_bridge(hass, relay, call_id=call_id,
        dest_call_id=destination_leg_id, caller=session.caller, callee=session.callee,
        client=destination_client, source_client=source_client, source_leg_id=source_leg_id)
    builder = BridgeMediaUpdateBinder(hass)
    for side, client, prepared in zip(("left", "right"),
            (source_client, destination_client), relay.prepared_attachments, strict=True):
        if client is None:
            strategy = incoming_media_strategy("bridge")
        else:
            ensure_leg_signaling(hass, client)
            strategy = (builder.prepare_pair(client, relay, source_call_id=call_id,
                source_client=source_client) if side == "right" else
                builder.prepare_side(client, relay, source_call_id=call_id, side=side))
        strategy.on_info_dtmf, strategy.on_info_video = events[side]
        prepared.attachment.signaling = strategy
