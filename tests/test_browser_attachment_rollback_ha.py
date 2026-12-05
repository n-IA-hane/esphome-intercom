"""A stale PCM connection cannot replace a document's permanent media owner."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import pytest

from custom_components.voip_stack.pbx.bridge.media_leg import StaleMediaConnection
from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call,
    lab as lab,
    custom_integrations as custom_integrations,
    verify_pcm_only,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("containing_connection_restored", [False, True])
async def test_old_browser_rollback_preserves_a_new_uncommitted_attachment(
    source_call, containing_connection_restored,
):
    state = source_call
    session = state.lab.calls.get_session(state.call_id)
    audio, document = state.source_leg.media.audio, state.audio.frame_audio
    initial = audio.attachment, document.attachment
    initial_connection = state.lab.calls.resource_for(state.call_id, "relay")
    document_lease = document.document
    document_owner = state.document.owner
    participant = find_document_participant(session, state.endpoint.endpoint_id)
    grant = session.controllers.document_grant_for(participant.leg_id)
    assert grant is not None
    socket = audio.stream.rtp_socket
    lease = audio.stream.lease
    previous = PcmDuplexConnection(session, audio, document)
    successor = PcmDuplexConnection(session, audio, document)
    await verify_pcm_only(state)
    try:
        await previous.prepare()
        previous.commit()
        await successor.prepare()
        pending = successor.prepared_attachments
        assert all(not candidate.committed for candidate in pending)
        assert all(candidate.previous is installed for candidate, installed in
            zip(pending, previous._connection.attachments, strict=True))

        if containing_connection_restored:
            # An outer publication may already have restored the common
            # consumers when the backend receives its rollback notification.
            assert previous._connection.rollback()
        previous.rollback_activation()

        assert successor.prepared_attachments is pending
        assert all(not candidate.committed for candidate in pending)
        assert (audio.attachment, document.attachment) == initial
        with pytest.raises(StaleMediaConnection):
            successor.validate()
        assert audio.stream.rtp_socket is socket and audio.stream.lease is lease
        assert not audio.closed and not audio.stream.closed
        assert document.document is document_lease and document_lease.current
        assert document_lease.owner is document_owner
        assert session.controllers.document_grant_for(participant.leg_id) is grant
        assert not state.document.worker.done() and initial_connection.connected
        # Let the real native worker and the restored connection clock run
        # while the uncommitted successor is still present.
        await verify_pcm_only(state)
        assert successor.prepared_attachments is pending
        assert all(not candidate.committed for candidate in pending)
    finally:
        await successor.rollback()
        await previous.stop()
    assert (audio.attachment, document.attachment) == initial
    assert document.document is document_lease and document_lease.current
    await verify_pcm_only(state)
