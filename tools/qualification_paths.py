"""Explicit filesystem configuration for reusable qualification tools."""

from __future__ import annotations

import os
from pathlib import Path


def configured_path(*variables: str) -> Path | None:
    """Return the first configured path without discovering personal profiles."""
    for variable in variables:
        if value := os.environ.get(variable):
            return Path(value).expanduser()
    return None


def lab_path(variable: str, relative: str) -> Path | None:
    """Resolve an explicit path override or a path under HA_LAB_ROOT."""
    if path := configured_path(variable):
        return path
    if root := configured_path("HA_LAB_ROOT", "HA_VOIP_LAB_ROOT"):
        return root / relative
    return None
