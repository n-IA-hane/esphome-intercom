"""Architecture boundary for Home Assistant independent protocol code."""

from __future__ import annotations

import ast
from pathlib import Path


CORE = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "voip_stack"
    / "core"
)


def _home_assistant_imports(root: Path) -> list[str]:
    violations = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = tuple(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names = (node.module or "",)
            else:
                continue
            if not all(
                name != "homeassistant" and not name.startswith("homeassistant.")
                for name in names
            ):
                violations.append(f"{path.relative_to(root)}:{node.lineno}")
    return violations


def test_core_does_not_import_home_assistant() -> None:
    assert not _home_assistant_imports(CORE), "Protocol code imports Home Assistant"


def test_new_nested_core_module_cannot_import_home_assistant(tmp_path) -> None:
    nested = tmp_path / "media" / "new_protocol"
    nested.mkdir(parents=True)
    (nested / "future.py").write_text("from homeassistant.core import HomeAssistant\n")
    (tmp_path / "neutral.py").write_text("import asyncio\n")
    assert _home_assistant_imports(tmp_path) == ["media/new_protocol/future.py:1"]
