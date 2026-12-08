"""Keep wire SDP serialization below the single media negotiation owner."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "sdp_negotiation_architecture_audit", ROOT / "scripts/audit_architecture.py"
)
audit = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = audit
SPEC.loader.exec_module(audit)


def reverse_negotiation_dependencies(result):
    """Use every resolved edge and retain unresolved protocol imports as failures."""
    owners = {
        item["module"]: item["owner"]["component"] for item in result["inventory"]
    }
    protocol_files = {
        item["file"]
        for item in result["inventory"]
        if item["owner"]["component"] == "core.protocol"
    }
    dependencies = [
        (source, target)
        for source, target in result["graphs"]["normalized_all"]["edges"]
        if owners[source] == "core.protocol" and owners[target] == "core.media"
    ]
    dependencies.extend(
        item
        for item in result["findings"]
        if item["file"] in protocol_files and item["rule"] == "dynamic_import_unknown"
    )
    return dependencies


@pytest.mark.architecture
@pytest.mark.timeout(120)
def test_protocol_has_no_reverse_negotiation_dependency_or_operational_facade():
    policy = json.loads((ROOT / "docs/refactor/architecture-policy.json").read_text())
    result = audit.scan(ROOT, policy)
    assert not reverse_negotiation_dependencies(result)
    assert not (ROOT / audit.PRODUCT / "core/sdp_audio.py").exists()
    from custom_components.voip_stack.core import sdp

    for name in (
        "negotiate_directional",
        "negotiate_answer_directional",
        "negotiate_dtmf_answer",
        "negotiate_dtmf_answer_directional",
        "dtmf_format_for_clock",
        "first_offered_dtmf_format",
        "build_offer",
        "build_offer_directional",
    ):
        assert not hasattr(sdp, name), name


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
def test_reverse_import_cannot_escape_the_complete_protocol_boundary(tmp_path, source):
    policy = json.loads((ROOT / "docs/refactor/architecture-policy.json").read_text())
    product = tmp_path / audit.PRODUCT
    (product / "core/media").mkdir(parents=True)
    (product / "__init__.py").write_text("")
    (product / "core/sdp_composer.py").write_text(source)
    (product / "core/media/negotiator.py").write_text("def choose(): return None\n")
    assert reverse_negotiation_dependencies(audit.scan(tmp_path, policy))


def test_ordinary_protocol_import_and_wire_serialization_reject_upper_owners():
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
                    raise AssertionError("Wire protocol imported an upper owner: " + fullname)

        sys.meta_path.insert(0, ProtocolOnly())
        import custom_components.voip_stack as package
        assert Path(package.__file__).resolve() == Path("custom_components/voip_stack/__init__.py").resolve()
        assert package.__spec__ is not None
        from custom_components.voip_stack.core import sdp
        from custom_components.voip_stack.core.sdp_composer import SdpOfferDescription, serialize_offer
        from custom_components.voip_stack.core.sdp_types import RtpPcmFormat, RtpDtmfFormat

        audio = RtpPcmFormat(110, "L16", 48000, 1, 10)
        event = RtpDtmfFormat(101, 8000, frozenset(range(16)))
        description = SdpOfferDescription(
            audio_payloads=(110, 101), audio_formats=(audio,), dtmf_formats=(event,),
            packet_ms=10, maximum_ms=20, audio_direction="sendrecv", audio_rtcp=False,
            video_formats=(), video_direction="inactive",
        )
        rendered = serialize_offer(description, "192.0.2.1", "192.0.2.2", 40000)
        expected = (
            "v=0\\r\\no=- 0 0 IN IP4 192.0.2.1\\r\\ns=VoIP Stack\\r\\n"
            "c=IN IP4 192.0.2.2\\r\\nt=0 0\\r\\nm=audio 40000 RTP/AVP 110 101\\r\\n"
            "b=RS:0\\r\\nb=RR:0\\r\\na=rtpmap:110 L16/48000/1\\r\\n"
            "a=rtpmap:101 telephone-event/8000\\r\\na=fmtp:101 0-15\\r\\n"
            "a=ptime:10\\r\\na=maxptime:20\\r\\na=sendrecv\\r\\n"
        )
        assert rendered == expected
        parsed = sdp.parse_sdp(rendered)
        assert parsed["payload_order"] == [110, 101]
        assert not denied, denied
        assert "tests.support.module_loader" not in sys.modules
        print("ordinary wire-only SDP serialization")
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
    assert "ordinary wire-only SDP serialization" in result.stdout
