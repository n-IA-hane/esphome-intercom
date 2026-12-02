"""All call presentations originate from committed owners, not feature paths."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"

# These are transport/serialization boundaries, not feature exceptions. ESP
# input is external telemetry: the adapter normalizes it and cannot overwrite
# a managed session. browser_phone_runtime is the projector's HA view writer.
LIFECYCLE_ADAPTERS = {"browser_phone_runtime.py", "esphome_state_bridge.py"}
VIEW_WRITERS = {"browser_phone_runtime.py", "browser_phone_data.py"}
VIEW_READERS = {"browser_phone_projection.py", "browser_phone_runtime.py", "websocket_api.py", "sensor.py"}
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
        if function == "_ha_softphone_state" and path not in VIEW_READERS:
            violations.append(f"{node.lineno}: operational dependency on a rendered phone view")
        if function in {"fire_call_event", "_fire_call_event"} and path not in LIFECYCLE_ADAPTERS:
            violations.append(f"{node.lineno}: lifecycle publication")
        if (function in {"async_fire", "fire_with_call_context"} and path != "call_events.py"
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
                    and name(node.value.func) == "_ha_softphone_store"):
                stores.update(target.id for target in node.targets if isinstance(target, ast.Name))
        for node in ast.walk(function):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Name)
                    and node.value.id in stores):
                stores.update(target.id for target in node.targets if isinstance(target, ast.Name))

        def view(node):
            if isinstance(node, ast.Name):
                return node.id in stores
            if isinstance(node, ast.Call):
                return name(node.func) == "_ha_softphone_store"
            if isinstance(node, ast.Subscript):
                return isinstance(node.value, ast.Attribute) and node.value.attr == "softphones"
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
from .browser_phone_data import _ha_softphone_store as phone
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
    view = _ha_softphone_store(hass, 'office')
    view.update(rtp_rx_packets=2, send_video=False)
    view['last_media_event'] = 'audio_detached'
''', "diagnostics.py")


def test_new_features_cannot_read_the_phone_view_as_operational_state():
    source = '''
from .browser_phone_projection import _ha_softphone_state as phone
def future_operation(hass):
    return phone(hass, 'office')['call_id']
'''
    assert _event_and_view_violations(source, "future_feature/nested.py")
    assert not _event_and_view_violations(source, "sensor.py")


def test_phone_view_adapters_do_not_own_participation_or_termination():
    forbidden = {"claim_endpoint", "release_endpoint_claim", "observe_leg", "request_termination",
                 "begin_termination", "terminate_call_wait", "transition"}
    for name in ("browser_phone_data.py", "browser_phone_runtime.py", "browser_phone_projection.py"):
        tree = ast.parse((ROOT / name).read_text())
        assert not [ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute) and node.func.attr in forbidden]


def test_only_projector_dispatches_call_projections():
    forbidden = {
        "publish_call_projection", "publish_phone_projection",
        "publish_bridge_projection", "publish_phone_departure",
        "stage_bridge_presentation", "stage_phone_termination_projection",
        "observe_phone_leg_projection", "_set_ha_softphone_call_state",
        "_set_sip_bridge_call_state",
    }
    violations = []
    for path in ROOT.rglob("*.py"):
        if path.name in {"call_projection.py", "browser_phone_runtime.py"}:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                name = (node.func.id if isinstance(node.func, ast.Name) else
                        node.func.attr if isinstance(node.func, ast.Attribute) else "")
                if name in forbidden:
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: {name}")
    assert not violations, "\n".join(violations)


def test_operation_facts_cannot_select_a_view_or_override_call_state():
    tree = ast.parse((ROOT / "call_activity.py").read_text())
    activity = next(node for node in tree.body
                    if isinstance(node, ast.ClassDef) and node.name == "CallActivity")
    fields = {node.target.id for node in activity.body
              if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)}
    assert fields.isdisjoint({"state", "sip_state", "scope", "view", "details", "payload",
                              "caller", "callee", "owner", "leg_state", "event_type"})


def test_media_commits_cannot_write_phone_views_or_build_parallel_projection_payloads():
    for name in ("browser_dialog_updates.py", "media_renegotiation.py",
                 "browser_answer_media.py", "outbound_bridge_commit.py"):
        tree = ast.parse((ROOT / name).read_text())
        violations = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in {"browser_phone_data", "call_events"}:
                violations.append(f"{name}:{node.lineno}: projection dependency {node.module}")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {
                    "media_projection", "browser_media_projection"}:
                violations.append(f"{name}:{node.lineno}: competing media renderer")
        assert not violations, "\n".join(violations)


def test_outbound_lifecycle_cannot_authorize_from_a_phone_view():
    tree = ast.parse((ROOT / "outbound_lifecycle.py").read_text())
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                and node.module in {"browser_phone_data", "browser_phone_projection"}]
