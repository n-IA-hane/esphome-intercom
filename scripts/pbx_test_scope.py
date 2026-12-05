#!/usr/bin/env python3
"""Select PBX tests and their test-helper dependants without firmware builds.

This is a product-scope selection before pytest collection, not a result
filter. HA, real-browser, live and slow markers retain their separate lanes.
Import closure includes contract tests which use a shared module loader.
"""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PRODUCT_REFERENCES = (
    "custom_components.voip_stack", "custom_components/voip_stack",
    "load_voip_stack_module(", "audit_architecture.py",
)
COMPILER_REFERENCES = ("g++", "clang++", "esphome compile", "platformio")


def select(root=ROOT):
    sources = {path.relative_to(root).with_suffix("").as_posix().replace("/", "."):
        (path, path.read_text()) for path in (root / "tests").rglob("*.py")}
    trees = {name: ast.parse(source) for name, (_, source) in sources.items()}
    selected = set()
    for name, (_, source) in sources.items():
        literals = {node.value for node in ast.walk(trees[name])
            if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        # Path(__file__).parents[1] / "custom_components" / "voip_stack"
        # names the same product as a contiguous path or a Python import.
        # Contract tests using that loader must not disappear from the lane.
        if (any(reference in source for reference in PRODUCT_REFERENCES)
                or {"custom_components", "voip_stack"}.issubset(literals)):
            selected.add(name)
    imports = {}
    compiler_users = {name for name, (_, source) in sources.items()
        if any(reference in source for reference in COMPILER_REFERENCES)}
    for name, (_, source) in sources.items():
        dependencies = set()
        package = name.split(".")[:-1]
        for node in ast.walk(trees[name]):
            if isinstance(node, ast.Import):
                dependencies.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                prefix = (package[:len(package) - node.level + 1] if node.level else [])
                module = ".".join((*prefix, *(node.module or "").split("."))).strip(".")
                dependencies.add(module)
                dependencies.update(f"{module}.{alias.name}" for alias in node.names)
        imports[name] = dependencies
    while True:
        following = selected | {name for name, dependencies in imports.items()
            if dependencies.intersection(selected)}
        if following == selected:
            break
        selected = following
    while True:
        following = compiler_users | {name for name, dependencies in imports.items()
            if dependencies.intersection(compiler_users)}
        if following == compiler_users:
            break
        compiler_users = following
    selected -= compiler_users
    return sorted(path.relative_to(root).as_posix() for name, (path, _) in sources.items()
        if name in selected and path.name.startswith("test_") and path.parent == root / "tests")


if __name__ == "__main__":
    print("\n".join(select()))
