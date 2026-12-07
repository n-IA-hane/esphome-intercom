"""All call presentations originate from committed owners, not feature paths."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"

# These are transport/serialization boundaries, not feature exceptions. ESP
# input is external telemetry: the adapter normalizes it and cannot overwrite
# a managed session. browser_phone_runtime is the projector's HA view writer.
CALL_EVENT_PUBLISHERS = {
    "ha/presentation/call_events.py",       # Committed session and participant state.
    "ha/presentation/occurrence_events.py", # Committed application occurrences.
}
LIFECYCLE_ADAPTERS = {"ha/presentation/browser_phone_runtime.py", "ha/presentation/esphome_state_bridge.py"}
VIEW_WRITERS = {"ha/presentation/browser_phone_runtime.py", "ha/presentation/browser_phone_data.py"}
# Account settings returns the canonical projection after persisting its inputs.
VIEW_READERS = {"ha/presentation/browser_phone_projection.py", "ha/presentation/browser_phone_runtime.py", "ha/web/websocket_api.py", "ha/services/account_policy.py", "sensor.py"}
VIEW_FIELDS = {
    "call_id", "state", "sip_state", "caller", "callee", "peer_name", "direction",
    "selected_tx_format", "selected_rx_format", "selected_tx_rtp_format", "selected_rx_rtp_format",
    "video_format", "video_send_format", "video_receive_format", "video_status",
    "video_negotiated", "video_active", "video_direction", "video_failure_reason",
    "last_sip_event", "media_renegotiations", "sip_status_code",
}


def _event_and_view_violations(source, path):
    tree = ast.parse(source)
    aliases = {alias.asname or alias.name: alias.name for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) for alias in node.names}

    def name(node):
        raw = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
        return aliases.get(raw, raw)

    def is_bus(node):
        return (name(node) == "CALL_EVENT" or isinstance(node, ast.Constant)
                and node.value == "voip_stack.call_event")

    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = name(node.func)
        if function == "_account_state" and path not in VIEW_READERS:
            violations.append(f"{node.lineno}: operational dependency on a rendered phone view")
        if function in {"fire_call_event", "_fire_call_event"} and path not in LIFECYCLE_ADAPTERS:
            violations.append(f"{node.lineno}: lifecycle publication")
        if (function in {"async_fire", "fire_with_call_context"} and path not in CALL_EVENT_PUBLISHERS
                and any(is_bus(arg) for arg in node.args)):
            violations.append(f"{node.lineno}: direct call event bus publication")

    if path in VIEW_WRITERS:
        return violations
    # Track view aliases within each function, including closures. A helper's
    # arbitrary local name must not hide a second call-state writer.
    for function in (node for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
        stores = set()
        for node in ast.walk(function):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and name(node.value.func) == "_browser_phone_store"):
                stores.update(target.id for target in node.targets if isinstance(target, ast.Name))
        for node in ast.walk(function):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Name)
                    and node.value.id in stores):
                stores.update(target.id for target in node.targets if isinstance(target, ast.Name))

        def view(node):
            if isinstance(node, ast.Name):
                return node.id in stores
            if isinstance(node, ast.Call):
                return name(node.func) == "_browser_phone_store"
            if isinstance(node, ast.Subscript):
                return isinstance(node.value, ast.Attribute) and node.value.attr == "browser_phone_states"
            return False

        for node in ast.walk(function):
            if (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and view(node.value)
                    and isinstance(node.slice, ast.Constant) and node.slice.value in VIEW_FIELDS):
                violations.append(f"{node.lineno}: direct view field {node.slice.value}")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "update" and view(node.func.value)):
                keys = {item.arg for item in node.keywords}
                for arg in node.args:
                    if isinstance(arg, ast.Dict):
                        keys.update(key.value for key in arg.keys if isinstance(key, ast.Constant))
                    elif isinstance(arg, ast.Call) and name(arg.func) == "committed_video_format_state":
                        keys.add("video_format")
                for key in keys & VIEW_FIELDS:
                    violations.append(f"{node.lineno}: direct view update {key}")
    return sorted(set(violations))


def test_features_cannot_bypass_the_projector_through_events_or_view_writes():
    violations = []
    for path in ROOT.rglob("*.py"):
        relative = path.relative_to(ROOT).as_posix()
        violations.extend(f"{relative}:{item}" for item in _event_and_view_violations(path.read_text(), relative))
    assert not violations, "\n".join(violations)


def test_boundary_catches_aliases_nested_features_and_direct_bus_writes():
    source = '''
from .call_events import fire_call_event as emit
from .browser_phone_data import _browser_phone_store as phone
def feature(hass):
    view = phone(hass, 'office')
    cache = view
    cache['state'] = 'in_call'
    view.update(video_format='arbitrary')
    emit(hass, {}, 'session')
    hass.bus.async_fire(CALL_EVENT, {})
'''
    violations = _event_and_view_violations(source, "future_feature/nested.py")
    assert len(violations) == 4
    assert not _event_and_view_violations('''
def diagnostics(hass):
    view = _browser_phone_store(hass, 'office')
    view.update(rtp_rx_packets=2, send_video=False)
    view['last_media_event'] = 'audio_detached'
''', "diagnostics.py")


def test_new_features_cannot_read_the_phone_view_as_operational_state():
    source = '''
from .browser_phone_projection import _account_state as phone
def future_operation(hass):
    return phone(hass, 'office')['call_id']
'''
    assert _event_and_view_violations(source, "future_feature/nested.py")
    assert not _event_and_view_violations(source, "sensor.py")


def test_phone_view_adapters_do_not_own_participation_or_termination():
    forbidden = {"claim_endpoint", "release_endpoint_claim", "observe_leg", "request_termination",
                 "begin_termination", "terminate_call_wait", "transition"}
    for name in ("ha/presentation/browser_phone_data.py", "ha/presentation/browser_phone_runtime.py", "ha/presentation/browser_phone_projection.py"):
        tree = ast.parse((ROOT / name).read_text())
        assert not [ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute) and node.func.attr in forbidden]


def test_only_projector_dispatches_call_projections():
    forbidden = {
        "publish_call_projection", "publish_phone_projection",
        "publish_bridge_projection", "publish_phone_departure",
        "stage_bridge_presentation", "stage_phone_termination_projection",
        "observe_phone_leg_projection", "_set_browser_phone_call_state",
        "_set_sip_bridge_call_state",
    }
    violations = []
    for path in ROOT.rglob("*.py"):
        if path.relative_to(ROOT).as_posix() in {"ha/presentation/call_projection.py", "ha/presentation/browser_phone_runtime.py"}:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                name = (node.func.id if isinstance(node.func, ast.Name) else
                        node.func.attr if isinstance(node.func, ast.Attribute) else "")
                if name in forbidden:
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: {name}")
    assert not violations, "\n".join(violations)


def test_operation_facts_cannot_select_a_view_or_override_call_state():
    tree = ast.parse((ROOT / 'pbx/call/activity.py').read_text())
    activity = next(node for node in tree.body
                    if isinstance(node, ast.ClassDef) and node.name == "CallActivity")
    fields = {node.target.id for node in activity.body
              if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)}
    assert fields.isdisjoint({"state", "sip_state", "scope", "view", "details", "payload",
                              "caller", "callee", "owner", "leg_state", "event_type"})


def test_media_commits_cannot_write_phone_views_or_build_parallel_projection_payloads():
    for name in ("ha/media/media_renegotiation.py",
                 "ha/media/preanswered_offer.py", "ha/media/bridge_offer.py", "ha/media/bridge_video_offer.py",
                 "ha/media/document_offer.py", "ha/media/application_offer.py",
                 "pbx/bridge/connection.py",
                 "drivers/ws/document_connections.py", "ha/composition/connection_composition.py"):
        tree = ast.parse((ROOT / name).read_text())
        violations = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in {"browser_phone_data", "call_events"}:
                violations.append(f"{name}:{node.lineno}: projection dependency {node.module}")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {
                    "media_projection", "browser_media_projection"}:
                violations.append(f"{name}:{node.lineno}: competing media renderer")
        assert not violations, "\n".join(violations)


def test_retired_media_recipes_cannot_return_as_parallel_owners():
    for name in ("browser_answer_media.py", "local_video_source.py", "bridge_manager.py",
                 "video_browser_connection.py", "pending_sip_destination.py"):
        assert not (ROOT / name).exists(), name
    retired = {
        "drivers/ws/document_connections.py": {"PreparedDocumentPair", "prepare_document_pair",
            "PreparedSipDocumentOffer", "prepare_browser_offer"},
        "ha/media/media_connections.py": {"publish_browser_participant", "CallMediaSource", "DirectBrowserConnection"},
        "drivers/ws/browser_application_source.py": {"prepare_browser_connection", "connect_browser",
            "prepare_optional_sip_video", "video_offer_peer"},
        "ha/media/bridge_media_updates.py": {"prepare_retained_video_handoff"},
        "drivers/ws/document_video.py": {"capture", "schedule_document_video"},
        "ha/media/document_sip_video.py": {"capture"},
        "ha/directory/account_dialing.py": {"account_redirect_entry"},
        "core/sdp_audio_facts.py": {"_rtp_contract_key", "_rtp_encoding_key",
            "_dedupe_rtp_offer_encodings", "_same_rtp_audio_codec"},
        "drivers/sip/sip_client_types.py": {"_explicit_uri_transport"},
        "drivers/sip/sip_video_relay.py": {"update_staged_peer"},
        "pbx/call/registry.py": {"take_media", "_discard_dark_session"},
        "pbx/call/session.py": {"remove_metadata"},
    }
    for name, forbidden in retired.items():
        tree = ast.parse((ROOT / name).read_text())
        assert not [node.name for node in ast.walk(tree)
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in forbidden], name


def test_outbound_lifecycle_cannot_authorize_from_a_phone_view():
    tree = ast.parse((ROOT / "ha/sip/outbound_lifecycle.py").read_text())
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                and node.module in {"browser_phone_data", "browser_phone_projection"}]
