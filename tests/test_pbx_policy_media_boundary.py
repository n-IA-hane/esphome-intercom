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
            "drivers/sip/sip_trunk.py", "drivers/sip/sip_client.py", "drivers/sip/sip_client_types.py", "drivers/sip/sip_client_invite.py",
            "drivers/sip/sip_client_offers.py", "drivers/sip/sip_endpoint.py", "drivers/sip/sip_listener.py", "drivers/sip/sip_tcp_server.py",
            "drivers/sip/sip_server_dialogs.py", "drivers/sip/sip_server_invite.py", "drivers/sip/sip_server_state.py",
            "drivers/sip/sip_server_offers.py", "drivers/sip/sip_udp_io.py", "ha/media/media_signaling.py", "core/dtmf.py",
            "drivers/sip/sip_participation_driver.py", "drivers/sip/sip_port_connection.py", "drivers/sip/video_renegotiation.py",
        ),
        "SIP media offers, committed contracts and SDP answer translation": (
            "drivers/sip/application_source.py", "drivers/sip/bridge_media_updates.py",
            "drivers/sip/bridge_signaling.py", "drivers/sip/retained_offer.py",
            "drivers/sip/media_update.py", "drivers/sip/peer_capabilities.py",
        ),
        "Permanent audio/video transports, codec adaptation and socket allocation": (
            "pbx/bridge/media_leg.py", "drivers/sip/media_stream.py", "drivers/sip/audio_media_leg.py", "drivers/sip/video_media_leg.py", "drivers/sip/streams.py",
            "drivers/ws/frame_audio_port.py", "core/media/rtp_audio_receiver.py", "drivers/sip/audio_rtcp.py", "drivers/ws/video_transcoder.py",
            "drivers/sip/sip_rtp_bridge.py", "drivers/sip/sip_video_relay.py", "drivers/ws/video_rtp_keepalive.py", "drivers/ws/video_rtcp_worker.py",
            "drivers/ws/frame_sip_video.py", "drivers/ws/video_codec_session.py",
            "drivers/sip/audio_acquisition.py", "drivers/sip/audio_process.py",
            "drivers/sip/audio_worker.py", "drivers/sip/audio_engine.py", "drivers/sip/audio_wire.py",
            "drivers/sip/audio_rtc_codec.py", "drivers/sip/audio_documents.py", "drivers/sip/audio_recording.py", "drivers/sip/audio_paging.py",
        ),
        "Accepted media contracts, connection preparation and owned attachment changes": (
            "ha/media/media_connections.py", "ha/media/connection_negotiation.py", "drivers/sip/media_leg_updates.py",
            "drivers/ws/media_session_updates.py", "ha/media/media_renegotiation.py", "ha/media/bridge_media_updates.py",
            # Committed media attachments select their technical SIP offer adapter.
            "ha/media/preanswered_offer.py", "ha/media/document_offer.py", "ha/media/application_offer.py",
            "ha/media/bridge_offer.py", "ha/media/bridge_video_offer.py", "ha/media/source_offer.py",
            "drivers/sip/bridge_contract.py",
            "drivers/sip/bridge_video_state.py", "ha/media/sip_bridge.py",
            "ha/composition/local_application.py",
            "pbx/bridge/pcm_connection.py",
            # Translates complete accepted SIP contracts and stages codecs;
            # admission, membership and committed facts stay in pbx/hold.py.
            "drivers/sip/hold.py",
            # Copies declared UAC/UAS fields into the immutable physical audio
            # contract; it cannot select a participant or an application.
            "drivers/sip/audio_contract.py",
        ),
        "Browser transport, camera consent and dialog-to-document adaptation": (
            "ha/web/audio_ws_view.py", "drivers/ws/audio_ws_frames.py", "ha/web/video_ws_view.py", "drivers/ws/video_ws_frames.py",
            "drivers/ws/video_ws_io.py", "drivers/ws/video_receive.py", "drivers/ws/video_receive_state.py", "drivers/ws/video_receive_generation.py",
            "ha/services/browser_video_intent.py",
            "local_video_source.py", "ha/media/local_call_media.py",
            "browser_answer_media.py",
            "drivers/ws/browser_application_source.py", "drivers/ws/document_connections.py", "ha/media/document_sip_video.py",
        ),
        "Initial endpoint/answer adapters and replacement admission": (
            "ha/services/browser_originate.py", "ha/services/browser_answer.py", "ha/automation/automation_originate.py",
            "ha/composition/routing/endpoint_dialing.py", "ha/composition/routing/endpoint_routing.py",
            "ha/composition/endpoint_runtime.py", "ha/composition/endpoint_call_routing.py", "drivers/sip/trunk_media.py",
            "inbound_routing/local.py", "ha/media/paging_sip.py",
        ),
        "Application PCM processing, mixer ports and application answer contracts": (
            "drivers/ws/paging.py", "ha/media/mailbox_actions.py", "apps/voicemail/menu.py",
        ),
        "Physical phone discovery owns network discovery sockets, not call media": (
            "ha/device/physical_phone_discovery.py",
        ),
    }.items()
    for module in modules
}
READ_ONLY_MEDIA = {
    "drivers/ws/document_processing.py": "Describe committed document processing without changing its media.",
    "ha/presentation/call_presentation.py": "Render accepted media formats into a view.",
    "ha/diagnostics/pbx_media_diagnostics.py": "Read accepted contract diagnostics.",
    "ha/diagnostics/video_receive_diagnostics.py": "Read counters and port/format diagnostics.",
    'pbx/call/snapshots.py': "Fingerprint owned presentation facts without changing media.",
    'pbx/runtime/registry.py': "Capture committed accepted media contracts in the canonical snapshot.",
    "ha/presentation/dialog_info.py": "Render accepted contract capabilities for SIP BLF.",
    "ha/automation/route_decisions.py": "Observe whether the inbound offer has an audio contract before connecting.",
    "ha/presentation/call_snapshot.py": "Fingerprint accepted connection formats for committed HA views.",
    "drivers/sip/progress.py": "Read offered formats before invoking common early-media admission.",
}
READ_ONLY_DESCRIPTORS = {"ha/diagnostics/video_receive_diagnostics.py": {"local_rtp_port"}}
CALLBACK_BOUNDARIES = {
    "drivers/sip/sip_client.py", "drivers/sip/sip_endpoint.py", "drivers/sip/sip_listener.py", "drivers/sip/sip_tcp_server.py",
    "drivers/sip/dialog_signaling.py", "ha/presentation/dtmf_events.py", "drivers/sip/sip_rtp_bridge.py",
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
    "configure_transcoding",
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
    media_owner = module.startswith("core/") or module in MEDIA_BOUNDARIES
    constructors = set() if media_owner else MEDIA_CONSTRUCTORS
    descriptors = set() if media_owner else DESCRIPTOR_DETAILS
    details = set() if media_owner else MEDIA_DETAILS
    raw_calls = set() if media_owner else RAW_MEDIA_CALLS
    # Only the SIP bridge update applies its peer's accepted answer to a new relay.
    if module != "drivers/sip/bridge_video_update.py":
        raw_calls = raw_calls | {"configure_answered_video_relay"}
    forbidden_details = raw_calls | (set() if module in READ_ONLY_MEDIA else details)
    violations = []
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            for name in node.names:
                aliases[name.asname or name.name] = name.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            chain = components(node)
            if (node.attr in forbidden_details
                    or (node.attr in details and isinstance(node.ctx, ast.Store))
                    or any(aliases.get(name, name) in constructors for name in chain)):
                violations.append(f"{module}:{node.lineno}: {ast.unparse(node)}")
        if isinstance(node, ast.keyword) and node.arg in descriptors:
            violations.append(f"{module}:{node.lineno}: descriptor {node.arg}")
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if (isinstance(key, ast.Constant) and key.value in descriptors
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
                and node.args[1].value in details | raw_calls):
            violations.append(f"{module}:{node.lineno}: {ast.unparse(node)}")
        chain = components(node.func)
        resolved = tuple(aliases.get(name, name) for name in chain)
        if resolved and (any(name in constructors for name in resolved)
                or resolved[-1] in raw_calls):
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


@pytest.mark.parametrize(
    "module",
    [
        "ha/media/media_ports.py",
        "drivers/media/future_policy.py",
        "drivers/future_policy.py",
        "drivers/sip/future_policy.py",
    ],
)
def test_stream_construction_boundary_is_the_exact_permanent_owner(module):
    tree = ast.parse('''
from engine import MediaStream as PermanentStream
import socket as network
def prepare(reservation):
    stream = PermanentStream(12000)
    network.socket()
    reservation.take_audio_socket(12000)
    return stream.rtp_socket
''')
    assert module not in MEDIA_BOUNDARIES
    assert len(_media_violations(module, tree)) == 6
    assert not _media_violations("drivers/sip/streams.py", tree)


def test_only_the_sip_bridge_update_configures_its_new_video_relay():
    configure = ast.parse("""
from drivers.sip.bridge_contract import configure_answered_video_relay as apply_answer
apply_answer(invite, dialog, relay, codecs=codecs)
""")
    owner = "drivers/sip/bridge_video_update.py"
    assert not _media_violations(owner, configure)
    assert _media_violations(owner, ast.parse("reservation.take_audio_socket()"))
    for module in ("pbx/routing.py", "apps/dial.py", "apps/voicemail/menu.py"):
        assert _media_violations(module, configure) == [f"{module}:3: apply_answer"]


def test_projection_can_read_contract_but_cannot_construct_or_mutate_media():
    for module in READ_ONLY_MEDIA:
        assert not _media_violations(module, ast.parse("value = contract.send_format"))
        assert _media_violations(module, ast.parse("AudioMediaLeg()"))
        assert _media_violations(module, ast.parse("peer.take_audio_socket()"))
        assert _media_violations(module, ast.parse("contract.send_format = other"))
        assert _media_violations(module, ast.parse('setattr(contract, "send_format", other)'))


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
