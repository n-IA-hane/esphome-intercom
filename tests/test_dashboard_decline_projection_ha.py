"""Closing the last ringing offer must publish idle to the exact browser document."""

import pytest

from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
from custom_components.voip_stack.ha.web.websocket_api import websocket_subscribe_account_state
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from .native_document_test_inputs import register_documents, until
from .sip_peer_sockets import bind_media_pair
from .test_automation_originate_ha import assert_call_resources_released, lab as lab
from .test_browser_media_projection_authority_ha import Connection
from .test_trunk_calls_ha import sip_test_account

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("transport, video_offer", [("UDP", False), ("TCP", True)])
async def test_declined_browser_call_returns_idle(lab, hass_admin_user, transport, video_offer):
    lab.runtime.transport_config[CONF_SIP_VIDEO] = True
    for listener in sip_endpoint_manager(lab.hass)._dialog_endpoints():
        listener.enable_video = True
    endpoint = PhoneEndpoint(
        endpoint_id="desk",
        name="Desk",
        username="desk",
        device_id="desk-device",
        kind="sip_account",
        availability="available",
        capabilities={"audio", "video", "dtmf"},
    )
    document = "dashboard-desk"
    context = await register_documents(lab, (endpoint,), hass_admin_user, (document,))
    state_stream = Connection(hass_admin_user)
    account = sip_test_account(lab, "bedroom1")
    audio, audio_control = bind_media_pair()
    video, video_control = bind_media_pair()
    caller = SipCallClient(
        local_ip="127.0.0.1",
        local_name="Phone",
        signaling_transport=transport,
        username=account.username,
        password=account.password,
        local_sip_port=0,
        local_rtp_port=audio.getsockname()[1],
        supported_formats=[AudioFormat(16000, frame_ms=20)],
        local_video_rtp_port=video.getsockname()[1] if video_offer else 0,
        video_format=sdp.RtpVideoFormat(payload_type=116, encoding="VP8") if video_offer else None,
    )
    try:
        websocket_subscribe_account_state(
            lab.hass,
            state_stream,
            {"id": 1, "endpoint_id": endpoint.endpoint_id, "media_client_id": document},
        )
        assert (
            await caller.invite(
                target=endpoint.username,
                remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"],
                timeout=3,
            )
            == "ringing"
        )
        await until(lambda: state_stream.events[-1][1]["state"] == "ringing")
        ringing = state_stream.events[-1][1]
        assert ringing["video_offered"] is video_offer
        await lab.hass.services.async_call(
            "voip_stack",
            "decline",
            {
                "device_id": endpoint.device_id,
                "call_id": ringing["call_id"],
                "expected_generation": ringing["generation"],
                "dial_id": ringing["dial_id"],
            },
            blocking=True,
            context=context,
        )
        await caller.wait_for_final(timeout=3)
        assert caller.last_sip_status_code == 603
        await until(lambda: not lab.calls.sessions)
        await lab.hass.async_block_till_done()
        terminal = state_stream.events[-1][1]
        assert terminal["state"] == "idle"
        assert terminal["call_id"] == ringing["call_id"]
        assert terminal["generation"] == ringing["generation"]
        assert not terminal["can_attach_media"] and not terminal["can_answer"]
    finally:
        for unsub in state_stream.subscriptions.values():
            unsub()
        await caller.close()
        for sock in (audio, audio_control, video, video_control):
            sock.close()
    assert_call_resources_released(lab)
