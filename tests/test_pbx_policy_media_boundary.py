"""Routing features select participants; transport and codec work stays in core.

These are architectural requirements in addition to the packet-level tests.
They deliberately reject a future feature-specific socket handoff even if its
happy-path tests pass. Codec application, initial SIP endpoint acquisition and
the PCM/video applications themselves are separate reviewed engine boundaries.
"""

import ast
from pathlib import Path

import pytest


pytestmark = pytest.mark.architecture
COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"
POLICY_MODULES = (
    "parking.py", "call_pickup.py", "call_replaces.py", "local_transfer.py",
    "call_transfer.py", "softphone_forward.py", "call_forwarder.py",
    "forward_operation.py", "forward_group.py", "ring_group_orchestrator.py",
    "browser_transfer.py", "browser_transfer_handoff.py",
    "browser_application_handoff.py", "queue_call.py", "call_ivr.py",
)
MEDIA_CONSTRUCTORS = {
    "RtpPortReservation", "RtpPeer", "VideoRtpPeer", "AudioMediaLeg", "MediaStream",
    "RtpPayloadEncoder", "RtpAudioReceiver", "PcmFrameConverter", "RtpPcmFormat",
    "RtpVideoFormat", "AudioFormat", "ApplicationCallSource", "LocalAudioContract",
    "SipRtpRelay", "SipVideoRelay", "VideoHoldConnection", "VideoBrowserConnection",
}
RAW_MEDIA_CALLS = {
    "socket", "dup", "dup2", "create_datagram_endpoint", "set_protocol",
    "take_audio_socket", "reserve_sip_video_media", "reserve_rtp_pair",
    "configure_transcoding", "configure_answered_invite_video_relay",
    "build_answer_directional", "build_offer", "build_sdp",
    "prepare_peer_reconfiguration", "prepare_media_update",
    "prepare_video_session_update", "commit_audio_session_update",
    "commit_video_session_update", "async_prepare_video_reinvite",
    "async_prepare_local_offer", "async_reinvite_video",
}
MEDIA_DETAILS = {
    "send_format", "recv_format", "video_format", "send_video_format", "recv_video_format",
    "local_port", "rtp_socket", "rtcp_socket", "left_media", "right_media",
}
DESCRIPTOR_DETAILS = {
    "local_rtp_port", "local_video_rtp_port", "video_rtp_socket", "video_rtcp_socket",
    "rtp_reservation", "video_rtp_reservation", "audio_rtp_source", "video_rtp_source",
}


def components(node):
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.Attribute):
        return (*components(node.value), node.attr)
    return ()


@pytest.mark.parametrize("module", POLICY_MODULES)
def test_policy_does_not_construct_media_or_operate_transports(module):
    tree = ast.parse((COMPONENT / module).read_text())
    violations = []
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            for name in node.names:
                aliases[name.asname or name.name] = name.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            chain = components(node)
            if (node.attr in MEDIA_DETAILS | RAW_MEDIA_CALLS
                    or any(aliases.get(name, name) in MEDIA_CONSTRUCTORS for name in chain)):
                violations.append(f"{module}:{node.lineno}: {ast.unparse(node)}")
        if isinstance(node, ast.keyword) and node.arg in DESCRIPTOR_DETAILS:
            violations.append(f"{module}:{node.lineno}: descriptor {node.arg}")
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if isinstance(key, ast.Constant) and key.value in DESCRIPTOR_DETAILS:
                    violations.append(f"{module}:{key.lineno}: descriptor {key.value}")
        if not isinstance(node, ast.Call):
            continue
        if (isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in MEDIA_DETAILS | RAW_MEDIA_CALLS):
            violations.append(f"{module}:{node.lineno}: {ast.unparse(node)}")
        chain = components(node.func)
        resolved = tuple(aliases.get(name, name) for name in chain)
        if resolved and (any(name in MEDIA_CONSTRUCTORS for name in resolved)
                or resolved[-1] in RAW_MEDIA_CALLS):
            violations.append(f"{module}:{node.lineno}: {ast.unparse(node.func)}")
    assert not violations, "Move media preparation into the common engine:\n" + "\n".join(violations)


def test_policy_never_replaces_permanent_sip_media_callbacks():
    permanent = {"on_media_update", "on_info_dtmf", "on_info_video", "on_connected_identity"}
    violations = []
    for module in POLICY_MODULES:
        for node in ast.walk(ast.parse((COMPONENT / module).read_text())):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr in permanent:
                violations.append(f"{module}:{node.lineno}: {ast.unparse(node)}")
    assert not violations, "A connection must publish a strategy token, not replace SIP callbacks:\n" + "\n".join(violations)


def test_legacy_transport_moving_layer_is_not_imported_by_the_component():
    retired = {
        "local_media_bridge", "media_transition", "media_owner_adapters",
        "media_endpoint_application", "media_video_application",
        "media_connection_negotiation", "browser_connection_application",
    }
    violations = []
    for path in COMPONENT.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[-1] in retired:
                violations.append(f"{path.relative_to(COMPONENT)}:{node.lineno}: {node.module}")
    assert not violations, "A legacy media ownership layer was reintroduced:\n" + "\n".join(violations)
