# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose technical media backends for the PBX's common topology owner."""

from __future__ import annotations

from dataclasses import replace

from ...core.media.connection import ConnectionMediaPlan
from ...drivers.sip.dialog_observations import shown_connected_identity
from ...core.transactions import on_rollback, preserve
from ...pbx.call.session import MediaObservation, SessionHandoff
from ..media.media_connections import PreparedMediaConnection
from ...pbx.bridge.pcm_connection import PcmDuplexConnection
from ...drivers.sip.sip_port_connection import prepare_port_strategy


def _bind_port_signaling(driver, peer, connection, prepared, side, *, has_document_peer):
    from ..media.document_sip_video import DocumentSipVideoRelation

    def current_video():
        if not has_document_peer:
            return None
        relation = peer.media_source().media.get("native_video")
        if isinstance(relation, DocumentSipVideoRelation) and relation.current and relation.remote_leg is driver.leg:
            return relation
        return None

    def publish_identity(name, uri):
        session = driver.session
        if (not peer.current() or peer.session is not session
                or peer.endpoint_id not in session.endpoint_claims):
            return
        # Identity belongs to the exact accepted PCM token. An obsolete route
        # cannot update a new document or reclaim a released account claim.
        with driver.registry.state_operation():
            name, uri, display_name = shown_connected_identity(driver.leg, driver.client, name, uri)
            session.update_metadata(connected_party=name, connected_uri=uri,
                connected_endpoint_id=session.participants.dest_endpoint_id or session.participants.target_endpoint_id,
                connected_display_name=display_name)
            previous = peer.leg.media_observation
            preserve(peer.leg, "media_observation")
            peer.leg.media_observation = (replace(previous, method="UPDATE") if previous is not None
                else MediaObservation("UPDATE", None, "", 0))
            session.state_changed()

    prepare_port_strategy(driver, connection, prepared, side=side,
        current_video=current_video, publish_identity=publish_identity)


class PreparedPcmConnection:
    """Native PCM backend; no participant selection or call lifecycle policy."""

    def __init__(self, session, relay, source_answer=None, destination_answer=None, audio_resume=None):
        self.session, self.relay = session, relay
        self.connection = relay._connection
        self.source_answer = source_answer
        self.destination_answer = destination_answer
        self.audio_resume = audio_resume
        self.committed = False

    def validate(self):
        if self.committed:
            raise RuntimeError("The PCM backend has already committed")
        if self.source_answer is not None:
            self.source_answer.validate()
        if self.destination_answer is not None:
            self.destination_answer.validate()
        if self.audio_resume is not None:
            self.audio_resume.validate()
        self.relay.validate()

    def source_answer_sdp(self, local_ip):
        if self.source_answer is None:
            raise RuntimeError("This native PCM source has no SIP answer")
        return self.source_answer.answer_sdp(local_ip)

    def answer_sdp(self, local_ip):
        if self.destination_answer is None:
            raise RuntimeError("This native PCM destination has no SIP answer")
        return self.destination_answer.answer_sdp(local_ip)

    def rollback_activation(self):
        restored = self.relay.rollback_activation()
        if self.source_answer is not None:
            self.source_answer.rollback_activation()
        if self.destination_answer is not None:
            self.destination_answer.rollback_activation()
        return restored

    def commit(self, *, commit_owner=None, ownership_sessions=(), preserve_handoff=None):
        self.validate()
        with SessionHandoff(self.session.state_runtime, self.session, *ownership_sessions) as handoff:
            if preserve_handoff is not None:
                preserve_handoff(handoff)
            preserve(self, "committed")
            on_rollback(self.rollback_activation)
            self.connection.commit(flush=False)
            if self.audio_resume is not None:
                self.audio_resume.commit_contract()
                self.audio_resume.publish_source()
            self.relay.activate()
            if commit_owner is not None:
                commit_owner(self.relay)
            self.connection.flush()
            self.committed = True
        from ...drivers.sip.dialog_signaling import publish_connection_identity
        publish_connection_identity(self.relay.prepared_attachments)
        if self.audio_resume is not None:
            self.audio_resume.finalize()
        return self.relay

    async def rollback(self):
        if not self.committed:
            try:
                await self.relay.rollback()
            finally:
                if self.audio_resume is not None:
                    await self.audio_resume.rollback()
                if self.source_answer is not None:
                    await self.source_answer.rollback()
                if self.destination_answer is not None:
                    await self.destination_answer.rollback()


def compose_connections(hass, registry):
    from ..sip.in_dialog import call_digits
    from ..media.participation_video import prepare_optional_participation_video

    async def prepare(session, source_driver, destination_driver, source, destination, *, provisional=False):
        plan = ConnectionMediaPlan.capture(source.audio_leg, destination.audio_leg)

        async def packet_pair():
            return await PreparedMediaConnection.prepare(source, destination.invite,
                destination_leg_id=destination_driver.leg_id,
                destination_client=None if provisional else destination_driver.client,
                initial_dial_pair=(source.initial_offer
                    and destination_driver.leg.offer_peer_leg_id == source_driver.leg_id),
                provisional_destination=destination.invite if provisional else None)

        async def pcm(packet_side):
            relay = PcmDuplexConnection(session, source.audio_leg, destination.audio_leg,
                provisional=provisional, media_plan=plan)
            relay.bind_participants(source_driver, destination_driver)
            call_digits(hass).bind_bridge(relay, call_id=session.call_id,
                dest_call_id=destination_driver.leg.sip_call_id,
                source_leg_id=source_driver.leg.sip_call_id,
                caller=session.caller, callee=session.callee)
            answer = audio_resume = None
            try:
                if packet_side is not None:
                    from ..media.document_sip_video import PreparedInitialDocumentSipAnswer
                    driver, endpoint = packet_side.participant
                    _peer, opposite = packet_side.peer
                    answer = await PreparedInitialDocumentSipAnswer.prepare(endpoint, opposite, driver.advertise_address)
                    relay.video_attachment = answer.hold
                    if not provisional and packet_side.side == "left":
                        from ..media.connection_negotiation import prepare_retained_audio
                        audio_resume = await prepare_retained_audio(hass, endpoint)
                await relay.prepare(audio_update=audio_resume.audio_update if audio_resume is not None else None)
                if packet_side is not None:
                    driver, endpoint = packet_side.participant
                    peer_driver, _opposite = packet_side.peer
                    token = packet_side.select(*relay.prepared_attachments[:2])
                    if token.stream is not endpoint.audio_leg:
                        raise RuntimeError("The prepared PCM attachment belongs to another port")
                    _bind_port_signaling(driver, peer_driver, relay, token, packet_side.side,
                        has_document_peer=packet_side.has_document_peer)
                return PreparedPcmConnection(session, relay, audio_resume=audio_resume,
                    source_answer=answer if packet_side is not None and packet_side.side == "left" else None,
                    destination_answer=answer if packet_side is not None and packet_side.side == "right" else None)
            except BaseException:
                try:
                    await relay.rollback()
                finally:
                    if audio_resume is not None:
                        await audio_resume.rollback()
                    if answer is not None:
                        await answer.rollback()
                raise

        return await plan.prepare_audio((source_driver, source), (destination_driver, destination),
            packet_pair=packet_pair, pcm=pcm)

    registry.connection_factory = prepare
    registry.optional_connection_video = lambda *args: prepare_optional_participation_video(hass, *args)
