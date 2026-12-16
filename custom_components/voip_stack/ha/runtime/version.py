# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Installed integration version read from the Home Assistant manifest."""

import json
from pathlib import Path

# Version from manifest.json
_MANIFEST = Path(__file__).parents[2] / "manifest.json"
with open(_MANIFEST, encoding="utf-8") as _f:
    INTEGRATION_VERSION = json.load(_f).get("version", "unknown")
