"""Global policy boundaries for current control and participant operations.

Every production Python module, including a newly added file, is inspected.
Configured kinds are interpreted only where declarations become a transport,
identity, authorization principal or read-only projection. Those boundaries
are explicit below; PBX features cannot add a type/owner dispatch silently.
"""

import ast
from pathlib import Path

import pytest


pytestmark = pytest.mark.architecture
COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"

# These modules own an actual external boundary, not a feature exception list.
KIND_BOUNDARIES = {
    "account_dialing.py": "Compose saved HA association and registered SIP Contact offers.",
    "endpoint_dialing.py": "Construct concrete browser and SIP outbound participants.",
    "endpoint_admission.py": "Admit native offers, Contact redirects and transport reservations.",
    "pickup_destination.py": "Select the receiving transport driver for a service ingress.",
    "browser_source_control.py": "Restore an actual browser transport offer and association.",
    "phone_control.py": "Resolve an authorized control handle and select its physical/HA adapter.",
    "service_endpoints.py": "Translate service selectors into configured identities.",
    "phone_auth.py": "Authenticate native SIP account and ESP transport principals.",
    "authorization.py": "Map a declared device to HA authorization principals.",
    "pbx_runtime.py": "Own atomic logical claims and native consultation admission.",
    "phone_endpoint.py": "Validate and serialize the immutable endpoint declaration.",
    "endpoint_registry.py": "Validate, migrate and index persistent endpoint declarations.",
    "phone_config.py": "Read and validate persisted account/phone configuration.",
    "config_validation.py": "Validate saved phone declarations.",
    "config_flow.py": "Configure phone declarations through HA forms.",
    "config_entry_runtime.py": "Materialize or retire configured endpoint declarations.",
    "physical_phone_flow.py": "Configure a physical phone's account bindings.",
    "physical_phone_validation.py": "Validate hardware-to-account bindings.",
    "physical_phone_provisioning.py": "Build authenticated hardware configuration from account bindings.",
    "esphome_provisioning.py": "Provision the physical ESPHome adapter.",
    "esphome_phone_inventory.py": "Translate physical discovery into declarations.",
    "esphome_state_bridge.py": "Translate ESP transport state into its account identity.",
    "esphome_actions.py": "Invoke actual ESP action entities and resolve their identities.",
    "peer_snapshot.py": "Read discovery/configuration into a transport-neutral directory.",
    "phone_directory.py": "Decode saved row types into identities and transport targets.",
    "ha_bindings.py": "Resolve configured dashboard/card bindings to supported account identities.",
    "managed_phones.py": "Index saved native accounts by their ESP hardware configuration owner.",
    "phone_queue_membership.py": "Validate and persist group membership declarations and their configuration owners.",
    "repairs.py": "Identify obsolete entities and their configured account replacements for migration.",
    "sip_account_identity.py": "Validate and migrate account identities and native hardware associations.",
    "directory_runtime.py": "Compose current registrar/HA-binding directory snapshots.",
    "services.py": "Validate/configure service composition references.",
    "phonebook_coordinator.py": "Render directory diagnostics and configuration labels.",
    "call_projection.py": "Derive read-only endpoint delivery from committed facts.",
    "browser_phone_projection.py": "Derive a read-only browser/account presentation.",
    "dialog_info.py": "Serialize committed calls as SIP dialog-info/BLF.",
    "system_health.py": "Read-only hardware diagnostics.",
}
# External compatibility accepts a label guard. No feature may call that API;
# real operations carry the captured CallControl identity instead.
OWNER_COMPATIBILITY = {("call_registry.py", "transition"), ("call_registry.py", "is_current")}


def _named_attribute(node, names):
    return isinstance(node, ast.Attribute) and node.attr in names


def _owner_comparison(node):
    if not isinstance(node, ast.Compare):
        return False
    values = (node.left, *node.comparators)
    if not any(_named_attribute(value, {"owner", "resume_owner", "original_owner", "expected_owner"})
               for value in values):
        return False
    if any(isinstance(value, ast.Constant) and isinstance(value.value, str) for value in values):
        return True
    # Resource attachment ownership is identity, not a legacy call label.
    return any(not isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops) and not (
        all(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)
        and all(isinstance(other, (ast.Tuple, ast.List, ast.Set)) and not any(
            isinstance(value, ast.Constant) and isinstance(value.value, str) for value in ast.walk(other))
            for other in node.comparators))


def _kind_dispatch(node):
    if _named_attribute(node, {"is_softphone", "is_esphome", "is_sip_account"}):
        return True
    if not isinstance(node, ast.Compare):
        return False
    children = tuple(ast.walk(node))
    endpoint_literal = any(isinstance(child, ast.Constant) and isinstance(child.value, str)
        and child.value in {"browser", "ha_softphone", "sip_account", "esphome"}
        for child in children)
    for child in children:
        if isinstance(child, ast.Name) and child.id in {"EndpointKind", "endpoint_kind", "phone_kind"}:
            return True
        if _named_attribute(child, {"endpoint_kind"}):
            return True
        if (isinstance(child, ast.Call) and child.args
                and isinstance(child.func, ast.Attribute) and child.func.attr == "get"
                and isinstance(child.args[0], ast.Constant) and child.args[0].value == "endpoint_kind"):
            return True
        if endpoint_literal:
            if _named_attribute(child, {"kind"}):
                return True
            if (isinstance(child, ast.Subscript) and isinstance(child.slice, ast.Constant)
                    and child.slice.value == "kind"):
                return True
            if isinstance(child, ast.Call):
                if (isinstance(child.func, ast.Attribute) and child.func.attr == "get"
                        and child.args and isinstance(child.args[0], ast.Constant)
                        and child.args[0].value == "kind"):
                    return True
                if (isinstance(child.func, ast.Name) and child.func.id == "getattr"
                        and len(child.args) > 1 and isinstance(child.args[1], ast.Constant)
                        and child.args[1].value == "kind"):
                    return True
    return False


def _violations(module, tree):
    violations = []

    class Inspect(ast.NodeVisitor):
        function = ""

        def visit_FunctionDef(self, node):
            previous, self.function = self.function, node.name
            self.generic_visit(node)
            self.function = previous

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit(self, node):
            if _owner_comparison(node) and (module, self.function) not in OWNER_COMPATIBILITY:
                violations.append(f"{module}:{node.lineno}: owner label selects {ast.unparse(node)}")
            if _kind_dispatch(node) and module not in KIND_BOUNDARIES:
                violations.append(f"{module}:{node.lineno}: endpoint type selects {ast.unparse(node)}")
            if (isinstance(node, ast.Call) and module != "call_registry.py"
                    and any(item.arg == "expected_owner" for item in node.keywords)):
                violations.append(f"{module}:{node.lineno}: capture expected_control instead of a label")
            return super().visit(node)

    Inspect().visit(tree)
    return violations


def test_all_production_policies_consume_control_and_driver_operations():
    violations = []
    for path in sorted(COMPONENT.rglob("*.py")):
        violations.extend(_violations(path.relative_to(COMPONENT).as_posix(), ast.parse(path.read_text())))
    assert not violations, "Ask the current control or participant driver for an operation:\n" + "\n".join(violations)


def test_new_policy_modules_cannot_bypass_the_global_boundary():
    tree = ast.parse('''
def future_feature(session, endpoint, row):
    if session.owner == "parking": pass
    if session.owner is "parking": pass
    if endpoint.kind.is_softphone: pass
    if row.metadata.get("endpoint_kind") == "sip_account": pass
''')
    violations = _violations("new/future_feature.py", tree)
    assert len(violations) == 4


def test_resource_identity_is_not_mistaken_for_a_session_owner_label():
    tree = ast.parse('''
def current(source, state, attachment, video, hold):
    return getattr(source, "media", None) is state.owner and attachment.owner in (video, hold)
''')
    assert not _violations("new/media_attachment_driver.py", tree)


@pytest.mark.parametrize("expression", [
    'endpoint.kind == "browser"',
    'endpoint.kind == "ha_softphone"',
    'endpoint.kind.value == "sip_account"',
    'endpoint.kind in {"browser", "esphome"}',
    '"sip_account" == endpoint.kind',
    'str(endpoint.kind) != "esphome"',
    'row.get("kind") == "browser"',
    'row["kind"] in {"browser", "sip_account"}',
    'getattr(endpoint, "kind") == "browser"',
])
def test_new_features_cannot_select_endpoint_operations_with_literal_kinds(expression):
    assert _violations("new/future_feature.py", ast.parse(f"if {expression}: pass"))


def test_application_route_kind_is_not_an_endpoint_kind_discriminator():
    assert not _violations("new/future_feature.py", ast.parse('''
if route.kind == "ivr": pass
if route.kind.value in {"queue", "conference"}: pass
'''))


def test_parking_has_one_topology_operation_for_every_ingress():
    tree = ast.parse((COMPONENT / "parking.py").read_text())
    retired = {"park_local_browser_call", "park_browser_sip_call", "park_established_sip_call", "pickup_browser_call"}
    assert not [node.name for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in retired]
    forbidden = {"PendingLocalSource", "OwnedSipSource", "prepare_leg_retirement",
                 "prepare_leg_application", "prepare_local_application", "async_watch_owned_sip_dialog"}
    assert not [ast.unparse(node) for node in ast.walk(tree)
                if isinstance(node, ast.Name) and node.id in forbidden]


def test_slot_and_directed_pickup_share_the_claim_and_route_operation():
    parking = ast.parse((COMPONENT / "parking.py").read_text())
    ingress = next(node for node in parking.body if isinstance(node, ast.AsyncFunctionDef)
                   and node.name == "pickup_phone_call")
    assert any(isinstance(node, ast.Name) and node.id == "run_pickup" for node in ast.walk(ingress))
    assert not [node for node in ast.walk(ingress)
                if isinstance(node, ast.Attribute) and node.attr == "forward_call"]
    incoming = ast.parse((COMPONENT / "incoming_pickup.py").read_text())
    assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and isinstance(node.func.value, ast.Name) and node.func.value.id == "claim"
               and node.func.attr == "install" for node in ast.walk(incoming))


@pytest.mark.parametrize("module", ["parking.py", "browser_transfer.py", "call_transfer.py"])
def test_topology_features_do_not_select_or_export_sip_role_internals(module):
    tree = ast.parse((COMPONENT / module).read_text())
    forbidden = {"client", "server", "dialog", "dialog_ids", "remote_uri", "local_uri", "caller_uri",
                 "async_refer", "async_send_bye", "incoming_refer_dialog"}
    violations = [f"{module}:{node.lineno}: {ast.unparse(node)}" for node in ast.walk(tree)
                  if isinstance(node, ast.Attribute) and node.attr in forbidden]
    assert not violations, "Signaling belongs to the retained participant driver:\n" + "\n".join(violations)


def test_sip_dialog_resolution_cannot_return_to_the_transfer_feature():
    retired = {"_inbound_dialog", "_client_for_call", "_inbound_server",
               "_server_local_uri", "_attended_target"}
    violations = []
    for path in sorted(COMPONENT.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (isinstance(node, ast.ImportFrom) and node.module == "call_transfer"
                    and any(alias.name in retired for alias in node.names)):
                violations.append(f"{path.name}:{node.lineno}: {ast.unparse(node)}")
            if (path.name == "call_transfer.py"
                    and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name in retired):
                violations.append(f"{path.name}:{node.lineno}: {node.name}")
    assert not violations, "Resolve SIP dialogs at the leg boundary:\n" + "\n".join(violations)


def test_control_authority_is_rolled_back_with_the_owned_graph():
    tree = ast.parse((COMPONENT / "endpoint_session.py").read_text())
    handoff = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "SessionHandoff")
    assert any(isinstance(node, ast.Attribute) and node.attr == "_control"
               and isinstance(node.ctx, ast.Store) for node in ast.walk(handoff))
