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
# New modules are inspected by default. These are concrete transport/codec
# owners and ingress adapters, not a list of the current routing features.
# A new exception must state which resource or external boundary it owns.
MEDIA_BOUNDARIES = {
    module: responsibility
    for responsibility, modules in {
        "SIP transport, dialogs, offers and permanent signaling callbacks": (
            "sip_trunk.py", "sip_client.py", "sip_client_types.py", "sip_client_invite.py",
            "sip_client_offers.py", "sip_endpoint.py", "sip_listener.py", "sip_tcp_server.py",
            "sip_server_dialogs.py", "sip_server_invite.py", "sip_server_state.py",
            "sip_server_offers.py", "media_signaling.py", "dtmf.py",
        ),
        "Permanent audio/video transports, codec adaptation and socket allocation": (
            "media_leg.py", "audio_media_leg.py", "video_media_leg.py", "media_ports.py",
            "frame_audio_port.py", "rtp_audio_receiver.py", "audio_rtcp.py", "video_transcoder.py",
            "sip_rtp_bridge.py", "sip_video_relay.py", "video_rtp_keepalive.py", "video_rtcp_worker.py",
        ),
        "Accepted media contracts, connection preparation and owned attachment changes": (
            "media_connections.py", "connection_negotiation.py", "media_leg_updates.py",
            "media_session_updates.py", "media_renegotiation.py", "bridge_media_updates.py",
            "bridge_video_state.py", "sip_bridge.py", "outbound_bridge_commit.py",
            "owned_sip_source.py", "pending_sip_destination.py", "local_application.py",
        ),
        "Browser transport, camera consent and dialog-to-document adaptation": (
            "audio_ws_view.py", "audio_ws_frames.py", "video_ws_view.py", "video_ws_frames.py",
            "video_ws_io.py", "video_receive.py", "video_receive_state.py", "video_receive_generation.py",
            "video_browser_connection.py", "browser_gateway_video.py", "softphone_video_intent.py",
            "local_video_source.py", "local_call_media.py", "local_softphone_runtime.py",
            "browser_answer_media.py", "browser_media_connection.py", "browser_dialog_updates.py",
        ),
        "Initial endpoint/answer adapters and replacement admission": (
            "softphone_originate.py", "softphone_answer.py", "automation_originate.py",
            "browser_replacement.py", "endpoint_dialing.py", "endpoint_routing.py",
            "endpoint_runtime.py", "endpoint_call_routing.py", "assist_endpoint.py", "trunk_media.py",
            "inbound_routing/softphone.py", "inbound_routing/local.py", "inbound_routing/bridge.py",
        ),
        "Application PCM processing, mixer ports and application answer contracts": (
            "conference.py", "paging.py", "browser_paging.py", "mailbox_actions.py", "voicemail_menu.py",
            "assist_call.py",
        ),
        "Physical phone discovery owns network discovery sockets, not call media": (
            "physical_phone_discovery.py",
        ),
    }.items()
    for module in modules
}
READ_ONLY_MEDIA = {
    "call_presentation.py": "Render accepted media formats into a view.",
    "pbx_media_diagnostics.py": "Read accepted contract diagnostics.",
    "video_receive_diagnostics.py": "Read counters and port/format diagnostics.",
    "call_state.py": "Fingerprint owned presentation facts without changing media.",
    "pbx_runtime.py": "Capture committed accepted media contracts in the canonical snapshot.",
    "dialog_info.py": "Render accepted contract capabilities for SIP BLF.",
    "route_decisions.py": "Observe whether the inbound offer has an audio contract before connecting.",
}
READ_ONLY_DESCRIPTORS = {"video_receive_diagnostics.py": {"local_rtp_port"}}
CALLBACK_BOUNDARIES = {
    "sip_client.py", "sip_endpoint.py", "sip_listener.py", "sip_tcp_server.py",
    "media_signaling.py", "dtmf_events.py", "sip_rtp_bridge.py",
}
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


def _media_violations(module, tree):
    # The HA-independent protocol/codec package is itself the low-level owner.
    if module.startswith("core/") or module in MEDIA_BOUNDARIES:
        return []
    violations = []
    forbidden_details = RAW_MEDIA_CALLS | (set() if module in READ_ONLY_MEDIA else MEDIA_DETAILS)
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            for name in node.names:
                aliases[name.asname or name.name] = name.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            chain = components(node)
            if (node.attr in forbidden_details
                    or (node.attr in MEDIA_DETAILS and isinstance(node.ctx, ast.Store))
                    or any(aliases.get(name, name) in MEDIA_CONSTRUCTORS for name in chain)):
                violations.append(f"{module}:{node.lineno}: {ast.unparse(node)}")
        if isinstance(node, ast.keyword) and node.arg in DESCRIPTOR_DETAILS:
            violations.append(f"{module}:{node.lineno}: descriptor {node.arg}")
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if (isinstance(key, ast.Constant) and key.value in DESCRIPTOR_DETAILS
                        and key.value not in READ_ONLY_DESCRIPTORS.get(module, ())):
                    violations.append(f"{module}:{key.lineno}: descriptor {key.value}")
        if not isinstance(node, ast.Call):
            continue
        if (isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in forbidden_details):
            violations.append(f"{module}:{node.lineno}: {ast.unparse(node)}")
        if (isinstance(node.func, ast.Name) and node.func.id == "setattr" and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in MEDIA_DETAILS | RAW_MEDIA_CALLS):
            violations.append(f"{module}:{node.lineno}: {ast.unparse(node)}")
        chain = components(node.func)
        resolved = tuple(aliases.get(name, name) for name in chain)
        if resolved and (any(name in MEDIA_CONSTRUCTORS for name in resolved)
                or resolved[-1] in RAW_MEDIA_CALLS):
            violations.append(f"{module}:{node.lineno}: {ast.unparse(node.func)}")
    return violations


def _all_media_violations(root):
    return [violation for path in sorted(root.rglob("*.py"))
            for violation in _media_violations(path.relative_to(root).as_posix(), ast.parse(path.read_text()))]


def test_policy_does_not_construct_media_or_operate_transports():
    violations = _all_media_violations(COMPONENT)
    assert not violations, "Move media preparation into the common engine:\n" + "\n".join(violations)


def _callback_violations(root):
    permanent = {"on_media_update", "on_info_dtmf", "on_info_video", "on_connected_identity"}
    violations = []
    for path in sorted(root.rglob("*.py")):
        module = path.relative_to(root).as_posix()
        if module in CALLBACK_BOUNDARIES:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr in permanent:
                violations.append(f"{module}:{node.lineno}: {ast.unparse(node)}")
    return violations


def test_policy_never_replaces_permanent_sip_media_callbacks():
    violations = _callback_violations(COMPONENT)
    assert not violations, "A connection must publish a strategy token, not replace SIP callbacks:\n" + "\n".join(violations)


def test_new_nested_policy_cannot_bypass_media_or_callback_boundaries(tmp_path):
    path = tmp_path / "new" / "future_feature.py"
    path.parent.mkdir()
    path.write_text('''
from engine import AudioMediaLeg as AnotherName
def future_feature(peer):
    AnotherName()
    getattr(peer, "take_audio_socket")()
    peer.on_media_update = None
    return {"rtp_reservation": peer}
''')
    assert len(_all_media_violations(tmp_path)) == 3
    assert len(_callback_violations(tmp_path)) == 1


def test_projection_can_read_contract_but_cannot_construct_or_mutate_media():
    assert not _media_violations("call_presentation.py", ast.parse("value = contract.send_format"))
    assert _media_violations("call_presentation.py", ast.parse("AudioMediaLeg()"))
    assert _media_violations("call_presentation.py", ast.parse("peer.take_audio_socket()"))
    assert _media_violations("call_presentation.py", ast.parse("contract.send_format = other"))
    assert _media_violations("call_presentation.py", ast.parse('setattr(contract, "send_format", other)'))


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
