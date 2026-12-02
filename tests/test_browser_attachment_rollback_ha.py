"""A stale connection cannot replace the browser worker's next prepared slot."""

import pytest

from custom_components.voip_stack.media_connections import DirectBrowserConnection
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
    active, audio = state.audio, state.audio.audio_leg
    initial = active.prepared_attachment
    socket = audio.stream.rtp_socket
    lease = audio.stream.lease
    previous = DirectBrowserConnection(state.lab.hass, audio,
        session_call_id=state.call_id, endpoint_id=state.endpoint.endpoint_id,
        active_session=active)
    successor = DirectBrowserConnection(state.lab.hass, audio,
        session_call_id=state.call_id, endpoint_id=state.endpoint.endpoint_id,
        active_session=active)
    await verify_pcm_only(state)
    try:
        await previous.prepare()
        previous.commit()
        await successor.prepare()
        pending = active.prepared_attachment
        assert pending is not initial and pending is not previous._prepared_browser_attachment
        assert not pending.committed

        if containing_connection_restored:
            # Application connections restore the common MediaConnection before
            # restoring each component's browser binding.
            assert previous._connection.rollback()
        previous.rollback_activation()

        assert active.prepared_attachment is pending, "Old rollback replaced the successor's prepared slot"
        assert not pending.committed
        assert audio.attachment is initial.attachment
        assert audio.stream.rtp_socket is socket and audio.stream.lease is lease
        assert not audio.closed and not audio.stream.closed
        # Preparation and the installed WS binding have different owners.
        # Let the real worker run before either pending connection is cleaned
        # up: rollback must restore its current binding without replacing the
        # successor's prepared slot.
        await verify_pcm_only(state)
        assert active.prepared_attachment is pending
        assert not pending.committed
    finally:
        await successor.rollback()
        await previous.stop()
        active.prepared_attachment = initial
        active.activate_attachment()
    await verify_pcm_only(state)
