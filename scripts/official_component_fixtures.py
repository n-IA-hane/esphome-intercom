"""Verify the historical MWW regression witness independently of the installed builder."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/official_esphome"


def verified_fixture_directory(relative, *, revision):
    directory = FIXTURES / relative
    provenance = json.loads((FIXTURES / "sources.json").read_text())
    selected = {name: entry for name, entry in provenance.items() if name.startswith(relative + "/")}
    if not selected:
        raise ValueError(f"No recorded official fixture: {relative}")
    for name, entry in selected.items():
        if entry["repository"] != "esphome/esphome" or entry["revision"] != revision:
            raise ValueError(f"Official fixture revision mismatch: {name}")
        if hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() != entry["sha256"]:
            raise ValueError(f"Official fixture SHA256 mismatch: {name}")
    return directory
