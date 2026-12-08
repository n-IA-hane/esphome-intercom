"""Keep RTP identity and packet geometry below negotiation and host composition."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


ROOT = Path(__file__).resolve().parents[1]
PREFIX = "custom_components.voip_stack."
FACT_DEPENDENCIES = {
    "core.rtp_codecs": set(),
    "core.rtp_payload_map": {"core.rtp_codecs"},
    "core.packet_time": {"core.rtp_codecs"},
}
SPEC = importlib.util.spec_from_file_location(
    "rtp_fact_architecture_audit", ROOT / "scripts/audit_architecture.py"
)
audit = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = audit
SPEC.loader.exec_module(audit)


def unexpected_dependencies(result):
    """Apply the leaf contract to the unchanged scanner's complete import graph."""
    unexpected = []
    for edge in result["imports"]:
        source = edge["source"].removeprefix(PREFIX)
        if source not in FACT_DEPENDENCIES:
            continue
        target = edge["target"]
        if target == "homeassistant" or target.startswith("homeassistant."):
            unexpected.append(edge)
        elif target.startswith(PREFIX):
            relative = target.removeprefix(PREFIX)
            allowed = FACT_DEPENDENCIES[source]
            if not any(
                relative == name or relative.startswith(name + ".") for name in allowed
            ):
                unexpected.append(edge)
    fact_paths = {name.replace(".", "/") + ".py" for name in FACT_DEPENDENCIES}
    unexpected.extend(
        item
        for item in result["findings"]
        if item["file"] in fact_paths and item["rule"] == "dynamic_import_unknown"
    )
    return unexpected


@pytest.mark.architecture
@pytest.mark.timeout(120)
def test_rtp_fact_owners_have_no_reverse_dependency_or_legacy_definition():
    policy = json.loads((ROOT / "docs/refactor/architecture-policy.json").read_text())
    result = audit.scan(ROOT, policy)
    assert not unexpected_dependencies(result)
    for name in ("codecs", "payload_map", "packet_time"):
        assert not (ROOT / audit.PRODUCT / "core/media" / f"{name}.py").exists()


@pytest.mark.architecture
@pytest.mark.parametrize(
    "source",
    [
        "from custom_components.voip_stack.core.media.negotiator import choose\n",
        "from .media import negotiator as chooser\n",
        "def choose():\n    from .media.negotiator import choose as select\n    return select()\n",
        "from typing import TYPE_CHECKING as Check\nif Check:\n    from .media.negotiator import choose\n",
        "from importlib import import_module as load\ndef choose():\n    return load('custom_components.voip_stack.core.media.negotiator')\n",
        "from importlib import import_module as load\ndef choose(name):\n    return load(name)\n",
    ],
    ids=(
        "absolute",
        "relative-alias",
        "local",
        "type-checking",
        "dynamic",
        "unresolved",
    ),
)
def test_reverse_negotiation_import_cannot_escape_the_fact_boundary(tmp_path, source):
    policy = json.loads((ROOT / "docs/refactor/architecture-policy.json").read_text())
    product = tmp_path / audit.PRODUCT
    (product / "core/media").mkdir(parents=True)
    (product / "__init__.py").write_text("")
    (product / "core/rtp_codecs.py").write_text(source)
    (product / "core/media/negotiator.py").write_text("def choose(): return None\n")
    assert unexpected_dependencies(audit.scan(tmp_path, policy))


def test_rtp_fact_operations_use_the_ordinary_package_without_media_or_home_assistant():
    source = textwrap.dedent(
        """
        import importlib.abc
        from pathlib import Path
        import sys

        denied = []
        forbidden = (
            "homeassistant",
            "custom_components.voip_stack.ha",
            "custom_components.voip_stack.pbx",
            "custom_components.voip_stack.apps",
            "custom_components.voip_stack.drivers",
            "custom_components.voip_stack.core.media",
        )

        class ProtocolOnly(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if any(fullname == name or fullname.startswith(name + ".") for name in forbidden):
                    denied.append(fullname)
                    raise AssertionError("Protocol fact imported an upper owner: " + fullname)

        sys.meta_path.insert(0, ProtocolOnly())
        import custom_components.voip_stack as package
        assert Path(package.__file__).resolve() == Path("custom_components/voip_stack/__init__.py").resolve()
        assert package.__spec__ is not None
        from custom_components.voip_stack.core.rtp_codecs import CODECS
        from custom_components.voip_stack.core.rtp_payload_map import PayloadConflict, PayloadMap
        from custom_components.voip_stack.core.packet_time import (
            PacketTimes, ReceiverBounds, choose_transmit_packet_ms, payload_octets,
        )
        from custom_components.voip_stack.core.sdp_types import RtpPcmFormat

        for rate, expected in ((48000, 10), (16000, 20)):
            chosen = choose_transmit_packet_ms(
                CODECS["L16"], rate, 1, producible=PacketTimes(), default_ms=20,
                receiver=ReceiverBounds(), budget=1200,
            )
            assert chosen.packet_ms == expected
        assert payload_octets(CODECS["L16"], 48000, 1, 10) == 960
        assert RtpPcmFormat(9, "G722", 8000, 1, 20).audio_format.sample_rate == 16000
        original = PayloadMap(receive={110: ("L16", 48000, 1)})
        retired = original.with_mappings(receive={}, send={})
        try:
            retired.with_mappings(receive={110: ("L16", 16000, 1)}, send={})
        except PayloadConflict:
            pass
        else:
            raise AssertionError("Retired RTP number changed meaning")
        assert original.receive[110] == ("L16", 48000, 1)
        assert retired.receive_history[110] == ("L16", 48000, 1)
        assert not denied, denied
        assert "tests.support.module_loader" not in sys.modules
        print("ordinary protocol facts, packet geometry and retired payload identity")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", source],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ordinary protocol facts" in result.stdout
