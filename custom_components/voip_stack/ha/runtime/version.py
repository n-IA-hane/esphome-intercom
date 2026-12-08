"""Installed integration version read from the Home Assistant manifest."""

import json
from pathlib import Path

# Version from manifest.json
_MANIFEST = Path(__file__).parents[2] / "manifest.json"
with open(_MANIFEST, encoding="utf-8") as _f:
    INTEGRATION_VERSION = json.load(_f).get("version", "unknown")
