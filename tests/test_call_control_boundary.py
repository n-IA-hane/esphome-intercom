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
    "ha/configuration/phone_flow.py": "Validate SIP and browser account settings in the native phone form.",
    "ha/configuration/account_references.py": "Migrate saved references to the original default browser account.",
    "ha/presentation/account_fields.py": "Expose configured hardware and account device identities in HA payloads.",
    "ha/directory/account_dialing.py": "Compose saved HA association and registered SIP Contact offers.",
    "ha/composition/routing/endpoint_dialing.py": "Construct concrete browser and SIP outbound participants.",
    "drivers/sip/endpoint_admission.py": "Admit native offers, Contact redirects and transport reservations.",
    "ha/services/pickup_receiver.py": "Select the receiving transport driver for a service ingress.",
    "browser_source_control.py": "Restore an actual browser transport offer and association.",
    "ha/services/phone_control.py": "Resolve an authorized control handle and select its physical/HA adapter.",
    "ha/services/service_endpoints.py": "Translate service selectors into configured identities.",
    "ha/device/phone_auth.py": "Authenticate native SIP account and ESP transport principals.",
    "ha/web/authorization.py": "Map a declared device to HA authorization principals.",
    'pbx/runtime/registry.py': "Own atomic logical claims and native consultation admission.",
    "pbx/account/phone_endpoint.py": "Validate and serialize the immutable endpoint declaration.",
    "pbx/account/endpoint_registry.py": "Validate, migrate and index persistent endpoint declarations.",
    "ha/configuration/account_records.py": "Read native HA account subentries and exclude physical-device declarations.",
    "ha/configuration/change_signature.py": "Serialize persisted HA account declarations for configuration equality, without Call or participant dispatch.",
    "ha/configuration/phone_config.py": "Read and validate persisted account/phone configuration.",
    "ha/configuration/config_validation.py": "Validate saved phone declarations.",
    "config_flow.py": "Configure phone declarations through HA forms.",
    "ha/composition/config_entry_runtime.py": "Materialize or retire configured endpoint declarations.",
    "ha/configuration/physical_phone_flow.py": "Configure a physical phone's account bindings.",
    "ha/configuration/physical_phone_validation.py": "Validate hardware-to-account bindings.",
    "ha/device/physical_phone_provisioning.py": "Build authenticated hardware configuration from account bindings.",
    "ha/device/esphome_provisioning.py": "Provision the physical ESPHome adapter.",
    "ha/directory/esphome_phone_inventory.py": "Translate physical discovery into declarations.",
    "ha/presentation/esphome_state_bridge.py": "Translate ESP transport state into its account identity.",
    "ha/device/esphome_actions.py": "Invoke actual ESP action entities and resolve their identities.",
    "ha/directory/peer_snapshot.py": "Read discovery/configuration into a transport-neutral directory.",
    "pbx/plan/phone_directory.py": "Decode saved row types into identities and transport targets.",
    "ha/web/ha_bindings.py": "Resolve configured dashboard/card bindings to supported account identities.",
    "ha/configuration/managed_phones.py": "Index saved native accounts by their ESP hardware configuration owner.",
    "ha/services/phone_queue_membership.py": "Validate and persist group membership declarations and their configuration owners.",
    "repairs.py": "Identify obsolete entities and their configured account replacements for migration.",
    "ha/configuration/sip_account_identity.py": "Validate and migrate account identities and native hardware associations.",
    "ha/directory/directory_runtime.py": "Compose current registrar/HA-binding directory snapshots.",
    "ha/services/services.py": "Validate/configure service composition references.",
    "ha/composition/phonebook.py": "Render directory diagnostics and configuration labels.",
    'ha/presentation/call_projection.py': "Derive read-only endpoint delivery from committed facts.",
    "ha/presentation/browser_phone_projection.py": "Derive a read-only browser/account presentation.",
    "ha/presentation/dialog_info.py": "Serialize committed calls as SIP dialog-info/BLF.",
    "system_health.py": "Read-only hardware diagnostics.",
}
# External compatibility accepts a label guard. No feature may call that API;
# real operations carry the captured CallControl identity instead.
OWNER_COMPATIBILITY = {('pbx/call/registry.py', "transition"), ('pbx/call/registry.py', "is_current")}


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
    if _named_attribute(node, {"is_legacy_browser", "is_esphome", "is_sip_account"}):
        return True
    if not isinstance(node, ast.Compare):
        return False
    children = tuple(ast.walk(node))
    endpoint_literal = any(isinstance(child, ast.Constant) and isinstance(child.value, str)
        and child.value in {"browser", 'browser_phone', "sip_account", "esphome"}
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
            if (isinstance(node, ast.Call) and module != 'pbx/call/registry.py'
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
    if endpoint.kind.is_legacy_browser: pass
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
    'endpoint.kind == "browser_phone"',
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
    tree = ast.parse((COMPONENT / "pbx/park.py").read_text())
    assert not (COMPONENT / "parking.py").exists()
    assert not (COMPONENT / "parking_lot.py").exists()
    retired = {"park_local_browser_call", "park_browser_sip_call", "park_established_sip_call", "pickup_browser_call"}
    assert not [node.name for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in retired]
    forbidden = {"PendingLocalSource", "OwnedSipSource", "prepare_leg_retirement",
                 "prepare_leg_application", "prepare_local_application", "async_watch_owned_sip_dialog"}
    assert not [ast.unparse(node) for node in ast.walk(tree)
                if isinstance(node, ast.Name) and node.id in forbidden]


def test_slot_and_directed_pickup_share_the_claim_and_route_operation():
    services = ast.parse((COMPONENT / "ha/services/pickup.py").read_text())
    ingress = next(node for node in services.body if isinstance(node, ast.AsyncFunctionDef)
                   and node.name == "pickup_phone_call")
    assert any(isinstance(node, ast.Name) and node.id == "run_parked_pickup" for node in ast.walk(ingress))
    assert not [node for node in ast.walk(ingress)
                if isinstance(node, ast.Attribute) and node.attr == "forward_call"]
    owner = ast.parse((COMPONENT / "pbx/pickup.py").read_text())
    parked = next(node for node in owner.body if isinstance(node, ast.AsyncFunctionDef)
                  and node.name == "run_parked_pickup")
    assert any(isinstance(node, ast.Name) and node.id == "run_pickup" for node in ast.walk(parked))
    incoming = ast.parse((COMPONENT / "ha/sip/pickup.py").read_text())
    assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
               and node.func.id == "PreparedIncomingPickup" for node in ast.walk(incoming))
    connection = ast.parse((COMPONENT / "pbx/bridge/pickup_connection.py").read_text())
    prepared = next(node for node in connection.body if isinstance(node, ast.ClassDef)
                    and node.name == "PreparedIncomingPickup")
    assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and isinstance(node.func.value, ast.Attribute)
               and node.func.value.attr == "admission"
               and node.func.attr == "install" for node in ast.walk(prepared))
    for retired in ("call_pickup.py", "incoming_pickup.py", "fork_pickup.py",
                    "pickup_destination.py", "pickup_offers.py"):
        assert not (COMPONENT / retired).exists(), "A retired pickup owner returned"


def test_pickup_transport_selection_stays_at_the_relocated_ingress():
    tree = ast.parse("if endpoint.kind.is_legacy_browser: pass")
    assert not _violations("ha/services/pickup_receiver.py", tree)
    assert _violations("pbx/pickup.py", tree)
    assert _violations("pickup_destination.py", tree)


@pytest.mark.parametrize("module", [
    "pbx/park.py", "ha/composition/parking.py", "pbx/pickup.py", "pbx/transfer.py", "ha/services/transfer.py",
    "pbx/dial/pickup_admission.py", "pbx/dial/preliminary_pickup.py", "pbx/dial/pickup_offers.py",
    "pbx/dial/pickup_recovery.py", "pbx/bridge/pickup_connection.py",
])
def test_topology_features_do_not_select_or_export_sip_role_internals(module):
    tree = ast.parse((COMPONENT / module).read_text())
    forbidden = {"client", "server", "dialog", "dialog_ids", "remote_uri", "local_uri", "caller_uri",
                 "async_refer", "async_send_bye", "incoming_refer_dialog"}
    violations = [f"{module}:{node.lineno}: {ast.unparse(node)}" for node in ast.walk(tree)
                  if isinstance(node, ast.Attribute) and node.attr in forbidden]
    assert not violations, "Signaling belongs to the retained participant driver:\n" + "\n".join(violations)


def test_pickup_has_one_operational_definition_and_no_retired_parallel_classes():
    owners = {}
    for path in COMPONENT.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            assert node.name not in {"ForkPickup", "PickupDestination", "BrowserPickupDestination"}
            if node.name in {"run_pickup", "run_parked_pickup", "PreparedIncomingPickup", "pickup_selection"}:
                owners.setdefault(node.name, []).append(path.relative_to(COMPONENT).as_posix())
    assert owners == {
        "run_pickup": ["pbx/pickup.py"],
        "run_parked_pickup": ["pbx/pickup.py"],
        "PreparedIncomingPickup": ["pbx/bridge/pickup_connection.py"],
        "pickup_selection": ["pbx/dial/pickup_admission.py"],
    }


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
    tree = ast.parse((COMPONENT / 'pbx/call/session.py').read_text())
    handoff = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "SessionHandoff")
    assert any(isinstance(node, ast.Attribute) and node.attr == "_control"
               and isinstance(node.ctx, ast.Store) for node in ast.walk(handoff))
