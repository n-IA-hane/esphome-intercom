# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bind document media to the active HA entry, its accounts and media settings."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from ..configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from ...drivers.ws.browser_application_source import BrowserApplicationSource
from ...drivers.ws.frame_ports import document_audio_port
from ...drivers.ws.participants import find_document_participant
from ...drivers.ws.web_participation_driver import WebLegDriver
from ...pbx.call.session import SessionHandoff

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from ...pbx.bridge.application_connection import PreparedApplicationConnection
    from .local_call_media import LocalCallMedia
    from ...drivers.ws.document_connections import DocumentAdmission, PreparedDocumentEndpoint
    from ...drivers.ws.dial import FrameReceiver
    from ...pbx.call.route_selection import DestinationSelection
    from ...pbx.call.session import CallSession
    from ...pbx.call.termination import TerminationIntent
    from ...pbx.account.phone_endpoint import PhoneEndpoint
    from ..runtime.entry import VoipStackRuntime
    from ...drivers.ws.runtime import MediaWebSocketOwner


def prepare_document_endpoint(
    hass: HomeAssistant, session: CallSession, endpoint_id: str, media_client_id: str, *,
    selection: DestinationSelection | None = None, admission: DocumentAdmission | None = None,
    state: str = "connecting", send_video: bool = False, accept_video: bool = False,
    receiver: FrameReceiver | None = None,
) -> PreparedDocumentEndpoint:
    from ...drivers.ws.document_connections import prepare_document_endpoint as prepare_endpoint
    from ..runtime.entry import require_runtime_data

    runtime = require_runtime_data(hass)
    receive_allowed, send_allowed = HADocumentServices(hass, runtime).video_permissions(endpoint_id)
    return prepare_endpoint(runtime.sip, runtime.browser_documents,
        lambda captured: require_runtime_data(hass).browser_documents.is_current(captured),
        session, endpoint_id, media_client_id, selection=selection, admission=admission, state=state, receiver=receiver,
        send_camera=bool(send_video and send_allowed), receive_video=bool(accept_video and receive_allowed))


class HADocumentServices:
    def __init__(self, hass: HomeAssistant, runtime: VoipStackRuntime) -> None:
        self.hass = hass
        self.runtime = runtime

    def endpoint(self, endpoint_id: str) -> PhoneEndpoint | None:
        return self.runtime.endpoints.get(endpoint_id)

    def owners_for(self, channel: str) -> dict[str, MediaWebSocketOwner]:
        return self.runtime.media.owners_for(channel)

    def video_permissions(self, endpoint_id: str) -> tuple[bool, bool]:
        endpoint = self.endpoint(endpoint_id)
        config = self.runtime.transport_config
        enabled = bool(endpoint and endpoint.supports("video") and config.get(CONF_SIP_VIDEO))
        return enabled, enabled and bool(config.get(CONF_VIDEO_CAMERA_SEND))

    async def prepare_application(
        self, source: BrowserApplicationSource, on_complete: Callable[[TerminationIntent], Awaitable[None]],
        *, caller: str | None,
    ) -> PreparedApplicationConnection[LocalCallMedia]:
        from .media_connections import prepare_application_media

        return await prepare_application_media(
            self.hass, source, on_complete, validate_source=source.validate, caller=caller,
        )


def create_browser_application_source(
    hass: HomeAssistant, session: CallSession, endpoint: PhoneEndpoint, media_client_id: str, *,
    send_video: bool = False, accept_video: bool = False, peer_key: str = "",
) -> BrowserApplicationSource:
    """Stage or reuse the exact document and adopt its permanent frame port."""

    registry = session.state_runtime
    leg = find_document_participant(session, endpoint.endpoint_id)
    if leg is not None and document_audio_port(leg) is not None:
        if leg.media_client_id != media_client_id:
            raise RuntimeError("The browser participation belongs to another document")
        if not isinstance(leg.driver, WebLegDriver):
            raise RuntimeError("The document participation has no composed permanent driver")
        return leg.driver.document_source()

    with SessionHandoff(registry, session):
        prepared = prepare_document_endpoint(
            hass, session, endpoint.endpoint_id, media_client_id,
            send_video=send_video, accept_video=accept_video,
        )
        driver = prepared.leg.driver
        if not isinstance(driver, WebLegDriver):
            raise RuntimeError("The document participation has no composed permanent driver")
        source = BrowserApplicationSource(driver, prepared.descriptor, endpoint, peer_key=peer_key)
        prepared.adopt()
        driver.publish_route_source()
        if registry.resource_for(session.call_id, "softphone_media") is None:
            registry.attach_media(session.call_id, source.media)
        session.state_changed()
        return source
