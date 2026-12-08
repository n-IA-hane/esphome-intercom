"""Read exact document grants and permanent peers in native video tests."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
from custom_components.voip_stack.ha.web import audio_ws_view, video_ws_view


def document_participant(state):
    session = state.lab.calls.get_session(state.call_id)
    assert session is not None and session.live
    participant = session.legs[state.audio.participant_id]
    assert participant.media_client_id == state.audio.document_id
    assert document_audio_port(participant) is state.audio.frame_audio
    return participant


def document_media(state):
    participant = document_participant(state)
    descriptor = browser_media_descriptor(state.lab.calls, state.call_id,
        participant.endpoint_id, document_id=participant.media_client_id)
    assert descriptor is not None
    assert descriptor['frame_audio'] is document_audio_port(participant)
    return descriptor


def native_relation(state):
    relation = document_media(state)['native_video']
    assert relation.current
    assert relation.document_leg is document_participant(state)
    assert relation.remote_owner is state.source_leg.media
    return relation


def current_audio(state):
    participant = document_participant(state)
    audio = audio_ws_view._active_softphone_media_session(state.lab.hass,
        participant.endpoint_id, document_id=participant.media_client_id,
        call_id=state.call_id)
    assert audio is not None
    assert audio.frame_audio is state.audio.frame_audio
    assert audio.participant_id == participant.leg_id
    return audio


def current_video(state):
    participant = document_participant(state)
    return video_ws_view._active_video_session(state.lab.hass,
        participant.endpoint_id, document_id=participant.media_client_id,
        call_id=state.call_id)


def replace_document_media(state, previous, successor):
    """Publish a competing descriptor under the exact existing document key."""
    from custom_components.voip_stack.pbx.call.session import SessionHandoff
    session = state.lab.calls.get_session(state.call_id)
    name = f"softphone_media_endpoint:{previous['endpoint_id']}:{state.call_id}"
    with SessionHandoff(state.lab.calls, session):
        assert state.lab.calls.release_resource(state.call_id, name, value=previous)
        state.lab.calls.own_resource(state.call_id, name, successor, None,
            generation=session.generation)


async def originate_document(state, endpoint, document_id, *, send_video, receive_video):
    """Admit a fresh call through HA and the real document READY boundary."""
    import asyncio
    from .test_retained_browser_video_handoff_ha import attach_recipient_audio
    from .test_owned_video_hold_sequence_ha import wait_until
    from custom_components.voip_stack.pbx.bridge.participation import select_participant
    previous_id = state.call_id
    command = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "call", {
        "device_id": endpoint.device_id, "destination": "bedroom0",
        "media_client_id": document_id, "send_video": send_video,
        "receive_video": receive_video}, blocking=True, context=state.context))
    state.tasks.append(command)
    await wait_until(lambda: (current := state.lab.runtime.endpoints.get(endpoint.endpoint_id))
        and current.active_call_id and current.active_call_id != previous_id)
    state.call_id = state.lab.runtime.endpoints.require(endpoint.endpoint_id).active_call_id
    state.audio, state.boundary = await attach_recipient_audio(state, endpoint,
        client_id=document_id, command=command)
    await command
    await wait_until(lambda: (call := state.lab.calls.get_session(state.call_id)) is not None
        and call.state == "in_call")
    session = state.lab.calls.get_session(state.call_id)
    participant = find_document_participant(session, endpoint.endpoint_id)
    retained = select_participant(session, peer_of=participant.leg_id)
    state.source_leg, state.driver = retained, retained.driver
    state.client = retained.driver.client
    state.source = await retained.driver.acquire_source()
    return state.client
