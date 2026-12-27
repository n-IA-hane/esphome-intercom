# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Optional recording owned by the existing call, independent of call audio."""

import asyncio

from homeassistant.exceptions import ServiceValidationError

from ...pbx.bridge.recording import recording_connection
from ...apps.recording import CallRecording
from ...core.task_cleanup import run_cleanup
from ...drivers.sip.audio_recording import observe_recording
from ...pbx.call.observations import CallState
from ...pbx.call.call_scope import call_belongs_to_endpoint
from ..configuration.duration_policy import resolve_service_timeout
from ...pbx.call.session import CleanupStage
from ..media.mailbox import get_archive, message_audio_reference
from ..runtime.entry import require_runtime_data


def _publish_recording_state(hass, session):
    from ...pbx.call.call_scope import call_endpoint_ids
    from ..presentation.browser_phone_runtime import _publish_account_state
    runtime = require_runtime_data(hass)
    for identity in call_endpoint_ids(runtime.sip, session.call_id):
        endpoint = runtime.endpoints.get(identity)
        if endpoint is not None and endpoint.supports_ha_client:
            _publish_account_state(hass, endpoint_id=identity)


def _recording_finished(hass, session, recording: CallRecording) -> None:
    registry = require_runtime_data(hass).sip
    if registry is not None and session.live:
        registry.release_resource(session.call_id, f"recording:{session.call_id}",
            value=recording, generation=session.generation)
    _publish_recording_state(hass, session)
    event = {"call_id": session.call_id, "recording_id": recording.writer.identity,
        "device_id": recording.endpoint.device_id, "endpoint_id": recording.endpoint.endpoint_id,
        "caller": session.caller, "callee": session.callee,
        "status": recording.result["status"] if recording.result is not None else "failed" if recording.error else "empty",
        "error": recording.error}
    if recording.result is not None:
        try:
            event.update(message_audio_reference(hass, recording.archive, recording.result))
        except ServiceValidationError:
            pass
    if require_runtime_data(hass).endpoints.get(recording.endpoint.endpoint_id) is not None:
        hass.bus.async_fire("voip_stack.recording_finished", event)


async def _selected_call(call):
    runtime = require_runtime_data(call.hass)
    phone = await runtime.phones.resolve_source(call)
    endpoint = runtime.endpoints.get(phone.endpoint_id)
    identity = str(call.data.get("call_id") or (endpoint.active_call_id if endpoint else "") or "")
    registry = runtime.sip
    session = registry.get_session(registry.resolve_session_id(identity)) if registry else None
    if session is None or not session.live or not call_belongs_to_endpoint(registry, identity, phone.endpoint_id):
        raise ServiceValidationError("The selected phone does not own this call")
    expected = call.data.get("expected_generation")
    if expected is not None and expected != session.generation:
        raise ServiceValidationError("The selected call generation is no longer current")
    return runtime, session, endpoint


async def async_start_recording(call):
    runtime, session, endpoint = await _selected_call(call)
    lock = runtime.sip.resource_for(session.call_id, "recording_lock")
    if lock is None:
        lock = asyncio.Lock()
        runtime.sip.own_resource(session.call_id, f"recording_lock:{session.call_id}", lock, None,
            generation=session.generation)
    async with lock:
        if not runtime.sip.is_generation_current(session.call_id, session.generation):
            raise ServiceValidationError("The selected call has ended")
        return await _start_recording(call, runtime, session, endpoint)


async def _start_recording(call, runtime, session, endpoint):
    maximum = resolve_service_timeout(call.hass, "recording_timeout", call.data.get("max_seconds"))
    control = session.control
    try:
        connection = recording_connection(session)
    except RuntimeError as error:
        raise ServiceValidationError(str(error)) from error
    if runtime.sip.resource_for(session.call_id, "recording") is not None:
        raise ServiceValidationError("This call is already being recorded")
    archive = await get_archive(call.hass)
    writer = await archive.begin(endpoint.endpoint_id, kind="recording", caller=session.caller)
    recording = CallRecording(endpoint, archive, writer, maximum or None,
        lambda completed: _recording_finished(call.hass, session, completed))

    def validate():
        if (not runtime.sip.is_generation_current(session.call_id, session.generation)
                or session.state != CallState.IN_CALL or session.control is not control
                or runtime.sip.resource_for(session.call_id, "relay") is not connection
                or runtime.endpoints.get(endpoint.endpoint_id) is None
                or not call_belongs_to_endpoint(runtime.sip, session.call_id, endpoint.endpoint_id)):
            raise ServiceValidationError("The call changed while recording was being prepared")

    try:
        validate()
        recording.detach = await observe_recording(connection, recording.capture, recording.end, recording.max_seconds)
        validate()
        runtime.sip.own_resource(session.call_id, f"recording:{session.call_id}", recording, recording.close,
            stage=CleanupStage.MEDIA, generation=session.generation)
        recording.start()
        _publish_recording_state(call.hass, session)
    except BaseException:
        if recording.task is not None:
            await recording.close()
        else:
            async def discard():
                await recording.detach_capture()
                if session.live:
                    runtime.sip.release_resource(session.call_id, f"recording:{session.call_id}",
                        value=recording, generation=session.generation)
                await writer.finish()
            await run_cleanup(discard, name="voip-recording-discard")
        raise
    return {"call_id": session.call_id, "recording_id": writer.identity, "generation": session.generation}


async def async_stop_recording(call):
    runtime, session, endpoint = await _selected_call(call)
    recording = runtime.sip.resource_for(session.call_id, "recording")
    if recording is None:
        return {"call_id": session.call_id, "status": "not_recording"}
    if recording.endpoint.endpoint_id != endpoint.endpoint_id:
        raise ServiceValidationError("This phone has no active recording for the selected call")
    await recording.close()
    if recording.error:
        raise ServiceValidationError("Recording stopped: " + recording.error)
    result = {"call_id": session.call_id, "recording_id": recording.writer.identity,
        "status": "complete" if recording.result else "empty"}
    if recording.result:
        result.update(message_audio_reference(call.hass, recording.archive, recording.result))
    return result


async def _selected_recording(call):
    from .mailbox_commands import selected_mailbox
    from ...core.media_archive import ArchiveError
    endpoint = await selected_mailbox(call, call.data["device_id"])
    archive = await get_archive(call.hass)
    try:
        message = archive.message(call.data["recording_id"], endpoint.endpoint_id)
    except ArchiveError as err:
        raise ServiceValidationError(str(err)) from err
    if message["kind"] != "recording":
        raise ServiceValidationError("Select a conversation recording")
    return archive, message


async def async_get_recording(call):
    archive, message = await _selected_recording(call)
    return {"recording_id": message["id"], "status": message["status"],
        **message_audio_reference(call.hass, archive, message)}


async def async_delete_recording(call):
    archive, message = await _selected_recording(call)
    await archive.delete(message["id"], message["mailbox_id"])
    return {"recording_id": message["id"], "deleted": True}
