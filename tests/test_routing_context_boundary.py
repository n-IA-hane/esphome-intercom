"""Selection policy belongs to one operation, never a copied metadata marker."""

import ast
from pathlib import Path


PRODUCTION = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"


def test_no_feature_carries_a_private_collected_input_marker():
    forbidden = "_collected_local_only"
    offenders = []
    for path in sorted(PRODUCTION.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            value = node.value if isinstance(node, ast.Constant) else None
            name = (node.attr if isinstance(node, ast.Attribute) else
                    node.id if isinstance(node, ast.Name) else
                    node.arg if isinstance(node, (ast.arg, ast.keyword)) else None)
            if value == forbidden or name in {forbidden, forbidden.removeprefix("_")}:
                offenders.append(f"{path.relative_to(PRODUCTION)}:{node.lineno}")
    assert offenders == [], "Destination authority escaped its selection: " + ", ".join(offenders)


def test_selection_admission_is_owned_by_the_selection_context():
    offenders = []
    for path in sorted(PRODUCTION.rglob("*.py")):
        if path.relative_to(PRODUCTION).as_posix() == "pbx/call/route_selection.py":
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in {
                "LOCAL_DESTINATIONS", "EXTERNAL_DESTINATIONS", "KEYPAD",
            }:
                offenders.append(f"{path.relative_to(PRODUCTION)}:{node.lineno}")
    assert offenders == [], "Feature selected routing permissions: " + ", ".join(offenders)


def test_operation_selection_is_never_serialized_into_feature_metadata():
    offenders = []
    keys = {"selection", "destination_scope", "destination_source"}
    for path in sorted(PRODUCTION.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict) and any(
                isinstance(key, ast.Constant) and key.value in keys for key in node.keys
            ):
                offenders.append(f"{path.relative_to(PRODUCTION)}:{node.lineno}")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"transition", "upsert", "update_metadata"}
                    and any(keyword.arg in keys for keyword in node.keywords)):
                offenders.append(f"{path.relative_to(PRODUCTION)}:{node.lineno}")
    assert offenders == [], "Operation context was copied into a metadata bag: " + ", ".join(offenders)
