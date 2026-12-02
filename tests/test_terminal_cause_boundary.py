"""The lifecycle core accepts a closed cause, not diagnostic sentences."""

import ast
import importlib
from pathlib import Path
import sys
from types import ModuleType

import pytest


PRODUCTION = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"
PACKAGE = "voip_stack_cause_boundary_test"
package = ModuleType(PACKAGE)
package.__path__ = [str(PRODUCTION)]
sys.modules[PACKAGE] = package
fsm = importlib.import_module(f"{PACKAGE}.fsm")
session = importlib.import_module(f"{PACKAGE}.endpoint_session")


def test_internal_termination_intent_rejects_strings_even_if_they_name_a_cause():
    for reason in ("busy", "media_handoff_failed", "an arbitrary new diagnostic"):
        with pytest.raises(TypeError):
            session.TerminationIntent(reason)
    intent = session.TerminationIntent(fsm.TerminalReason.MEDIA_ERROR,
                                       detail="media_handoff_failed")
    assert intent.reason is fsm.TerminalReason.MEDIA_ERROR
    assert intent.detail == "media_handoff_failed"


def test_features_do_not_feed_text_or_enum_values_back_into_lifecycle_core():
    offenders = []
    for path in sorted(PRODUCTION.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            intent = (isinstance(function, ast.Name) and function.id == "TerminationIntent")
            factory = (isinstance(function, ast.Attribute)
                       and isinstance(function.value, ast.Name)
                       and function.value.id == "TerminationIntent"
                       and function.attr in {"bye", "final_response"})
            convenience = isinstance(function, ast.Attribute) and function.attr in {
                "terminate_reason", "request_reason",
            }
            index = 1 if convenience else 0
            if not (intent or factory or convenience) or len(node.args) <= index:
                continue
            reason = node.args[index]
            if (isinstance(reason, ast.Constant) and isinstance(reason.value, str)
                    or isinstance(reason, ast.Attribute) and reason.attr == "value"):
                offenders.append(f"{path.relative_to(PRODUCTION)}:{node.lineno}")
    assert offenders == [], "Text reached the terminal core: " + ", ".join(offenders)


def test_legacy_cause_parser_is_confined_to_identified_input_adapters():
    boundaries = {
        ("__init__.py", "_handle_sip_hangup_service"),
        ("bridge_manager.py", "async_watch_owned_sip_dialog"),
        ("bridge_manager.py", "async_watch_sip_bridge_destination"),
        ("conference_ringing.py", "async_ring_conference_members.watch_member"),
        ("endpoint_termination.py", "_EndpointTerminationHandler.handle"),
        ("outbound_lifecycle.py", "async_track_outbound_sip_client"),
        ("outbound_lifecycle.py", "async_track_outbound_sip_client._watch_sip_lifecycle"),
        ("phone_control.py", "SipAccountPhoneAdapter.control"),
        ("phone_control.py", "EspHomePhoneAdapter.control"),
        ("service_errors.py", "termination_for_service_error"),
        ("softphone_commands.py", "async_decline_browser_call"),
    }
    offenders = []
    for path in sorted(PRODUCTION.rglob("*.py")):
        def inspect(node, scope=()):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = (*scope, node.name)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "from_external"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "TerminationIntent"
                    and (str(path.relative_to(PRODUCTION)), ".".join(scope)) not in boundaries):
                offenders.append(f"{path.relative_to(PRODUCTION)}:{node.lineno}")
            for child in ast.iter_child_nodes(node):
                inspect(child, scope)

        inspect(ast.parse(path.read_text(), filename=str(path)))
    assert offenders == [], "Feature parsed a free cause instead of receiving an outcome: " + ", ".join(offenders)
