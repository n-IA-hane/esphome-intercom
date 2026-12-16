# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Move a document driver's descriptors with its core-owned participation.

The core selects and moves the leg, claims and controller grant. This adapter
only moves that leg's existing document resources. Old WebSocket owners are
retired after successful publication; captured callbacks cannot revoke a new
owner which has already attached to the target call.
"""

from __future__ import annotations

from .frame_ports import document_audio_port, document_video_port


from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .web_participation_driver import WebLegDriver
    from ...pbx.call.session import CallSession

from .browser_media_descriptor import browser_media_descriptor, browser_media_owner_key
from ...core.transactions import preserve


@dataclass(frozen=True, slots=True)
class DocumentCallHandoff:
    """Public call correlation bound to the exact migrated document grant."""

    previous_call_id: str
    target_token: object
    grant: object

    def current_for(self, session):
        leg = self.grant.leg
        return (session is not None and session.owns(self.target_token)
            and session.legs.get(leg.leg_id) is leg
            and leg.endpoint_id in session.endpoint_claims
            and session.controllers.document_grant_for(leg.leg_id) is self.grant
            and leg.media_client_id == self.grant.document_id
            and session.media_owner_for(leg.endpoint_id) == self.grant.document_id)


class PreparedDocumentReparent:
    def __init__(self, driver: WebLegDriver, target_session: CallSession) -> None:
        driver.require_current()
        self.driver, self.source_session, self.target_session = driver, driver.session, target_session
        self.registry, self.leg = driver.registry, driver.leg
        self.source = driver.document_source()
        self.source_token, self.target_token = driver.session.token, target_session.token
        self.descriptor = browser_media_descriptor(self.registry, driver.session.call_id,
            driver.endpoint_id, document_id=driver.leg.media_client_id)
        if self.descriptor is None:
            raise RuntimeError("The document participation lost its descriptor")
        self.grant = driver.session.controllers.document_grant_for(driver.leg.leg_id)
        self.playback = self.descriptor.get("browser_playback")
        self.source_id, self.target_id = driver.session.call_id, target_session.call_id
        self.port = document_audio_port(driver.leg)
        self.video_port = document_video_port(driver.leg)
        self.media_owner = driver.leg.media
        self.resources = tuple(resource for resource in driver.session.resources
            if resource.value is self.descriptor or resource.value is self.playback
            or resource.value is self.source)
        self.media = driver.services
        self.owner_key = browser_media_owner_key(self.registry, self.source_id,
            driver.endpoint_id, driver.leg.media_client_id)
        self.owners = tuple((channel, self.media.owners_for(channel).get(self.owner_key))
            for channel in ("audio", "video"))
        self.leases = tuple((port, getattr(port, "document", None))
            for port in (self.port, self.video_port) if port is not None)
        self.published = self.retired = False
        self.validate()

    def validate(self):
        if (self.published or self.retired or self.source_id == self.target_id
                or not self.source_session.owns(self.source_token)
                or not self.target_session.owns(self.target_token)
                or self.registry.get_session(self.source_id) is not self.source_session
                or self.registry.get_session(self.target_id) is not self.target_session
                or self.source_session.legs.get(self.leg.leg_id) is not self.leg
                or self.driver.session is not self.source_session
                or document_audio_port(self.leg) is not self.port
                or self.leg.media is not self.media_owner
                or self.source_session.controllers.document_grant_for(self.leg.leg_id) is not self.grant
                or browser_media_descriptor(self.registry, self.source_id, self.leg.endpoint_id,
                    document_id=self.leg.media_client_id) is not self.descriptor):
            raise RuntimeError("The document participation changed before reparenting")
        for resource in self.resources:
            if resource not in self.source_session.resources:
                raise RuntimeError("The document's captured resource changed")
            target_name = self._target_name(resource.name)
            existing = next((item for item in self.target_session.resources if item.name == target_name), None)
            if (existing is not None and existing.value is not resource.value
                    and not target_name.startswith(("browser_source:", "softphone_media:"))):
                raise RuntimeError("The target already owns another document descriptor")

    def _target_name(self, name):
        suffix = ":" + self.source_id
        if not name.endswith(suffix):
            raise RuntimeError("The document resource has no call identity suffix")
        return name[:-len(suffix)] + ":" + self.target_id

    def preserve(self, handoff):
        handoff.preserve(self, "published", "retired")
        handoff.preserve(self.source, "session", "token", "session_call_id", "call", "invite")
        handoff.preserve(self.driver, "session")

    def publish(self):
        target = self.target_session
        grant = target.controllers.document_grant_for(self.leg.leg_id)
        if (self.published or self.retired or not target.owns(self.target_token)
                or target.legs.get(self.leg.leg_id) is not self.leg
                or document_audio_port(self.leg) is not self.port or self.leg.media is not self.media_owner
                or grant is None or grant.leg is not self.leg
                or grant.document_id != self.grant.document_id or grant.user_id != self.grant.user_id
                or self.leg.endpoint_id not in target.endpoint_claims
                or target.media_owner_for(self.leg.endpoint_id) != self.leg.media_client_id):
            raise RuntimeError("The core has not moved this exact authorized participation")
        preserve(self, "published")
        for resource in self.resources:
            if resource not in self.source_session.resources:
                raise RuntimeError("The document resource was replaced during reparenting")
            target_name = self._target_name(resource.name)
            self.registry.release_resource(self.source_id, resource.name, value=resource.value)
            existing = next((item for item in target.resources if item.name == target_name), None)
            if existing is None:
                if not self.registry.own_resource(self.target_id, target_name, resource.value,
                        resource.closer, stage=resource.stage, generation=target.generation):
                    raise RuntimeError("The target could not adopt its document resource")
            elif existing.value is not resource.value and not target_name.startswith(("browser_source:", "softphone_media:")):
                raise RuntimeError("Another document replaced the reparenting destination")
        if self.driver.session is not target:
            self.driver.reparent(target)
        self.source.validate()
        name = f"document_handoff:{self.leg.endpoint_id}:{self.target_id}"
        previous = self.registry.resource_for(self.target_id,
            f"document_handoff:{self.leg.endpoint_id}")
        if previous is not None:
            self.registry.release_resource(self.target_id, name, value=previous)
        target.add_resource(name, DocumentCallHandoff(self.source_id, self.target_token, grant), None)
        self.published = True

    async def retire(self):
        if self.retired or not self.published:
            return
        self.retired = True
        for channel, owner in self.owners:
            if (owner is not None and self.media.owners_for(channel).get(self.owner_key) is owner
                    and owner.client_id == self.leg.media_client_id):
                owner.revoke()
        for port, lease in self.leases:
            if lease is not None and getattr(port, "document", None) is lease:
                lease.release()
