# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bind bridge offers, accepted media and connected identity to captured SIP dialog owners."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
import logging
from typing import Protocol, TYPE_CHECKING

from ...core import sdp, sip
from ...core.media.update import MediaUpdateRefusal, MediaUpdateResult
from . import calls as sip_calls
from .dialog_signaling import MediaStrategy, media_strategy_is_current

if TYPE_CHECKING:
    from ...pbx.runtime.registry import CallRegistry
    from .sip_client import SipCallClient
    from .sip_client_types import SipDialog
    from .sip_endpoint import SipEndpointManager


class PrepareBridgeOffer(Protocol):
    async def __call__(
        self, local_ip: str, previous: SipDialog, updated: SipDialog, method: str, /, *,
        validate_owner: Callable[[], bool], opposite_video_send_format: sdp.RtpVideoFormat | None,
        opposite_video_receive_format: sdp.RtpVideoFormat | None,
    ) -> MediaUpdateResult[SipDialog]: ...


_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class BridgeMediaUpdateBinder:
    """Bind outbound dialog re-offers to the current relay generation."""

    registry: CallRegistry
    prepare_offer: PrepareBridgeOffer
    listener: Callable[[], SipEndpointManager | None]

    def prepare_side(self, client, relay, *, source_call_id: str, side: str,
                     opposite_video_send_format=None, opposite_video_receive_format=None):
        """Use the common UAC/UAS bridge preparation for this exact leg."""
        if side not in {"left", "right"}:
            raise ValueError("invalid relay side")

        async def prepare(previous, updated, method):
            registry = self.registry
            session = registry.get_session(source_call_id)
            if session is None or not session.live or client.dialog is not previous:
                return MediaUpdateRefusal.STALE_ATTACHMENT
            token, control = session.token, session.control
            audio = getattr(relay, f"{side}_media")
            owner = registry.get_leg_media(source_call_id, previous.call_id)

            def validate_source():
                if session.control is not control:
                    raise RuntimeError("The source media owner changed during preparation")
                if (not session.owns(token) or registry.get_session(source_call_id) is not session
                        or registry.resource_for(source_call_id, "relay") is not relay
                        or registry.get_leg_media(source_call_id, previous.call_id) is not owner
                        or owner is None or owner.audio is not audio
                        or not media_strategy_is_current(client, prepare)
                        or client.dialog is not previous):
                    raise RuntimeError("The source media ownership changed")
                return True

            validate_source()
            local_ip = getattr(client, "local_ip", None) or audio.stream.local_address
            result = await self.prepare_offer(local_ip, previous, updated,
                method, validate_owner=validate_source,
                opposite_video_send_format=opposite_video_send_format,
                opposite_video_receive_format=opposite_video_receive_format)
            if isinstance(result, MediaUpdateRefusal):
                return result

            def commit_accepted(actual):
                from ...core.sip_dialog import AcceptedMediaSuperseded
                from ...pbx.call.session import SessionHandoff

                if (not session.owns(token) or session.control is not control
                        or not media_strategy_is_current(client, prepare)
                        or client.dialog is not actual
                        or registry.resource_for(source_call_id, "relay") is not relay):
                    raise AcceptedMediaSuperseded("The accepted bridge media owner changed")
                with SessionHandoff(registry, session):
                    result.commit_accepted(actual)

            return replace(result, commit_accepted=commit_accepted, video_port=result.contract.local_video_rtp_port)

        return MediaStrategy(prepare=prepare, kind="bridge")

    def _prepare_connected_identity(
        self, client, relay, *, source_call_id, source_client, media_callback,
    ) -> tuple[Callable[[str, str], None], Callable[[], None]]:
        """Relay accepted peer identity through the same call and dialog owners."""
        from .dialog_observations import connected_display_name, shown_connected_identity

        registry = self.registry
        session = registry.get_session(source_call_id)
        if session is None:
            raise RuntimeError("The prepared bridge has no live signaling owner")
        generation = session.generation
        destination_call_id = client.dialog_ids.call_id
        source_dialog = source_client.dialog if source_client is not None else None
        endpoint = self.listener() if source_client is None else None
        source_key = (endpoint.dialog_key(source_call_id)
                      if source_client is None and endpoint is not None else None)
        source_was_established = source_dialog is not None or source_key is not None
        pending: tuple[str, str] | None = None
        task: asyncio.Task | None = None
        initial_published = False

        def owned() -> bool:
            return (session.live and registry.is_generation_current(source_call_id, generation)
                    and registry.resource_for(source_call_id, "relay") is relay
                    and sip_calls.sip_client_for(registry, destination_call_id) is client
                    and client.dialog is not None
                    and media_strategy_is_current(client, media_callback))

        async def forward() -> None:
            nonlocal pending
            while pending is not None and owned():
                name, uri = pending
                pending = None
                try:
                    if source_client is not None and source_dialog is not None:
                        current = source_client.dialog
                        if current is None:
                            return
                        def source_current():
                            return (owned() and source_client.dialog is current
                                and sip_calls.sip_client_for(registry, current.call_id) is source_client
                                and registry.resolve_session_id(current.call_id) == session.call_id)
                        await source_client.async_update_connected_identity(
                            name, uri, expected_dialog=current, is_current=source_current,
                        )
                    elif source_key is not None and endpoint is not None:
                        await endpoint.async_update_connected_identity(
                            source_call_id, name, uri, expected_key=source_key, is_current=owned,
                        )
                except (ConnectionError, OSError, ValueError) as error:
                    _LOGGER.debug("SIP bridge connected identity update failed: %s", error)

        def update(connected_party: str, connected_uri: str) -> None:
            nonlocal pending, task, source_key
            if not owned():
                return
            try:
                uri = str(sip.parse_sip_uri(connected_uri))
            except (TypeError, ValueError, sip.SipError):
                return
            connected_party, uri, name = shown_connected_identity(
                sip_calls.client_leg_for(registry, client, call_id=session.call_id), client, connected_party, uri)
            session.update_metadata(connected_party=connected_party, connected_uri=uri,
                                    connected_endpoint_id=(session.participants.dest_endpoint_id
                                                           or session.participants.target_endpoint_id),
                                    connected_display_name=name)
            if source_client is None and source_key is None and endpoint is not None:
                source_key = endpoint.dialog_key(source_call_id)
            if source_dialog is None and source_key is None:
                return
            pending = name, uri
            if task is None or task.done():
                task = session.create_task(forward(), name=f"voip-bridge-identity-{destination_call_id}")

        async def notify_destination() -> None:
            # The destination may be an already answered consultation. Its
            # INVITE still named the operator before this connection commit.
            if not owned():
                return
            if source_client is not None and source_dialog is not None:
                def source_current():
                    return (owned() and source_client._dialog_is_current(source_dialog)
                            and sip_calls.sip_client_for(registry, source_dialog.call_id) is source_client
                            and registry.resolve_session_id(source_dialog.call_id) == session.call_id)
                if not source_current():
                    return
                uri = source_client.dialog.remote_uri
                name = connected_display_name(source_client) or sip.name_addr_identity(uri)
            elif source_key is not None and endpoint is not None:
                def source_current():
                    return owned() and endpoint.dialog_key(source_call_id) == source_key
                if not source_current():
                    return
                uri = endpoint.remote_uri_for_call(source_call_id)
                name = session.caller or sip.name_addr_identity(uri)
            else:
                return
            try:
                await client.async_update_connected_identity(name, uri,
                    expected_dialog=client.dialog, is_current=source_current)
            except (ConnectionError, OSError, ValueError) as error:
                _LOGGER.debug("SIP destination connected identity update failed: %s", error)

        def publish_initial() -> None:
            nonlocal initial_published
            if not initial_published and source_was_established and owned():
                initial_published = True
                uri = client.dialog.remote_uri
                update(connected_display_name(client) or sip.name_addr_identity(uri), uri)
                session.create_task(notify_destination(), name=f"voip-bridge-peer-identity-{destination_call_id}")

        return update, publish_initial

    def prepare_pair(
        self, client, relay, *, source_call_id: str,
        source_client: SipCallClient | None = None,
        source_video_send_format: sdp.RtpVideoFormat | None = None,
        source_video_receive_format: sdp.RtpVideoFormat | None = None,
    ) -> MediaStrategy:
        """Use the same leg preparation, adding connected identity policy."""
        strategy = self.prepare_side(client, relay, source_call_id=source_call_id,
            side="right", opposite_video_send_format=source_video_send_format,
            opposite_video_receive_format=source_video_receive_format)
        identity, publish = self._prepare_connected_identity(
            client, relay, source_call_id=source_call_id,
            source_client=source_client, media_callback=strategy.prepare)
        return replace(strategy, on_identity=identity, publish_identity=publish)
