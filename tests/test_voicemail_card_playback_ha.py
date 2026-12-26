"""Card playback uses the current account's call and explicit DTMF selection."""

import asyncio
import json
import struct
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType
from homeassistant.config_entries import ConfigSubentry
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.configuration.voicemail_config import require_voicemail_config
from custom_components.voip_stack.ha.media.mailbox import get_archive
from custom_components.voip_stack.ha.sip.trunk_runtime import async_stop_sip_trunk
from custom_components.voip_stack.ha.web.mailbox_api import _call_selections
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from .native_document_test_inputs import begin_call, register_documents, until
from .test_automation_originate_ha import lab as lab
from .test_trunk_calls_ha import trunks as trunks

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("voice", [{}, {"tts_entity_id": "tts.missing", "language": "it"}])
@pytest.mark.parametrize("remove", [False, True])
async def test_card_selects_only_requested_recording_without_voice(trunks, tmp_path, hass_admin_user, voice, remove):
    lab = trunks
    await async_stop_sip_trunk(lab.hass)
    lab.runtime.trunk_configs = {}
    lab.runtime.trunk_config = {}
    lab.runtime.default_trunk_id = ""
    lab.hass.config.config_dir = str(tmp_path)
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": voice})
    with pytest.raises(ServiceValidationError):
        require_voicemail_config(lab.hass)
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title="Kitchen", unique_id="phone:kitchen",
        data={"endpoint_id": "kitchen", "name": "Kitchen", "kind": "sip_account",
              "username": "kitchen", "voicemail": {"enabled": True}},
    ))
    source = PhoneEndpoint(endpoint_id="kitchen", username="kitchen", name="Kitchen",
        kind=EndpointKind.SIP_ACCOUNT, device_id="kitchen-device", availability="available")
    context = await register_documents(lab, (source,), hass_admin_user, ("kitchen-document",))
    archive = await get_archive(lab.hass)
    messages = []
    for level in (1100, 2200):
        writer = await archive.begin("kitchen", caller="Caller")
        assert writer.offer(struct.pack("<h", level) * 3200, AudioFormat(16000, frame_ms=20))
        messages.append((await writer.finish())["id"])
    tasks = []
    try:
        session, document, command = await begin_call(lab, source, "*97", "kitchen-document", context, tasks)
        await command
        selections = await _call_selections(lab.hass, session.call_id, "kitchen")
        assert selections[messages[0]] == "02#"
        with pytest.raises(ValueError, match="own mailbox"):
            await _call_selections(lab.hass, session.call_id, "another")
        for digit in selections[messages[0]] + ("2" if remove else ""):
            document.socket.messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT,
                data=json.dumps({"type": "dtmf", "digit": digit, "duration_ms": 80})))
        if remove:
            await until(lambda: [entry["id"] for entry in archive.list("kitchen")] == [messages[1]])
            assert not archive.message(messages[1], "kitchen")["read"]
            return
        async with asyncio.timeout(3):
            while True:
                frame = decode_audio_frame(await document.socket.frames.get())
                if any(frame):
                    assert 1090 <= struct.unpack_from("<h", frame, len(frame) // 2)[0] <= 1110
                    break
        await until(lambda: archive.message(messages[0], "kitchen")["read"])
        assert not archive.message(messages[1], "kitchen")["read"]
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert session.termination_intent.reason == TerminalReason.COMPLETED
    finally:
        for active in tuple(lab.calls.sessions.values()):
            if active.live:
                await lab.calls.request_termination(active.call_id, TerminationIntent(TerminalReason.COMPLETED))
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
