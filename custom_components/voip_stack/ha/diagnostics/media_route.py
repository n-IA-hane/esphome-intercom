# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Observe committed media processing only for the current Call and relay."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from ...pbx.call.phases import SessionPhase
from ...pbx.call.session import CleanupStage
from ..runtime.entry import runtime_data


def bind_media_route_diagnostics(hass, registry, session) -> None:
    """Keep the existing projection attached to its current relay owner."""
    from ...drivers.sip.sip_rtp_bridge import SipRtpRelay

    token = session.token

    def bind(resource):
        relay = resource.value
        if not resource.name.startswith("relay:") or not isinstance(relay, SipRtpRelay):
            return
        relay.bind_video_processing_observer()
        name = f"media_route_projection:{id(resource):x}"
        if any(item.name == name for item in session.resources):
            return

        def current():
            return (not relay._stop_requested and session.owns(token) and session.phase is SessionPhase.ESTABLISHED
                    and registry.get_session(token.call_id, generation=token.generation) is session
                    and any(item is resource and item.value is relay for item in session.resources))

        def changed(route):
            if relay.on_media_route_changed is not changed or not current():
                return
            publish_media_route(hass, session.call_id, route)

        def processing_changed():
            if relay.on_media_processing_changed is not processing_changed or not current():
                return
            from .pbx_media_diagnostics import publish_media_processing

            data = runtime_data(hass)
            if data is not None:
                publish_media_processing(hass, data, session)
            session.state_changed()

        def close(_reason):
            if relay.on_media_route_changed is changed:
                relay.on_media_route_changed = None
            if relay.on_media_processing_changed is processing_changed:
                relay.on_media_processing_changed = None

        session.add_resource(name, changed, close, stage=CleanupStage.OBSERVER)
        relay.on_media_route_changed = changed
        relay.on_media_processing_changed = processing_changed

    for resource in tuple(session.resources):
        bind(resource)


def publish_media_route(hass: HomeAssistant, call_id: str, route: str) -> None:
    """Keep the committed bridge decision in PBX diagnostics only."""
    if route not in {"direct", "ha_transcoding"}:
        raise ValueError("invalid committed media route")
    data = runtime_data(hass)
    if data is None or data.sip is None:
        return
    session = data.sip.get_session(call_id)
    if session is None or not session.live or session.phase is not SessionPhase.ESTABLISHED:
        return
    bind_media_route_diagnostics(hass, data.sip, session)
    # Local media endpoints such as Assist share relay lifecycle ownership,
    # but do not expose a relay's media-route decision.
    if any(
        resource.name.startswith("relay:")
        and getattr(resource.value, "media_route", None) == "ha_transcoding"
        for resource in session.resources
    ):
        route = "ha_transcoding"
    session.update_metadata(committed_media_route=route)
    from .pbx_media_diagnostics import publish_media_processing

    publish_media_processing(hass, data, session)
