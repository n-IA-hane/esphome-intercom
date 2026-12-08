"""Real media contracts accept neutral policy without integration adapters."""

from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SdpCoreBoundaryTest(unittest.TestCase):
    def _run_core(self, body: str) -> None:
        bootstrap = """
import importlib.abc
from pathlib import Path
import sys

class RejectIntegration(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        forbidden = ("homeassistant", "custom_components.voip_stack.ha",
            "custom_components.voip_stack.pbx", "custom_components.voip_stack.apps",
            "custom_components.voip_stack.drivers")
        if any(fullname == name or fullname.startswith(name + ".") for name in forbidden):
            raise AssertionError("Core imported an integration owner: " + fullname)
        if fullname.endswith("peer_media_profile"):
            raise AssertionError("Core imported a contact adapter: " + fullname)

sys.meta_path.insert(0, RejectIntegration())
import custom_components.voip_stack as package
assert Path(package.__file__).resolve() == Path("custom_components/voip_stack/__init__.py").resolve()
assert package.__spec__ is not None
from custom_components.voip_stack.core import sdp
"""
        result = subprocess.run(
            [sys.executable, "-c", bootstrap + textwrap.dedent(body)],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_sdp_imports_without_any_home_assistant_or_contact_adapter(self):
        self._run_core("""
            assert not any(name.startswith("homeassistant") for name in sys.modules)
            assert not any(name.endswith("peer_media_profile") for name in sys.modules)
            assert sdp.parse_sdp("v=0\\r\\no=- 1 1 IN IP4 192.0.2.1\\r\\ns=Call\\r\\n"
                "c=IN IP4 192.0.2.1\\r\\nt=0 0\\r\\nm=audio 40000 RTP/AVP 0\\r\\n")["payload_order"] == [0]
        """)

    def test_public_media_contracts_preserve_a_neutral_optional_mapping_policy(self):
        self._run_core("""
            from custom_components.voip_stack.core.audio_capabilities import HA_AUDIO_CAPABILITIES
            from custom_components.voip_stack.core.audio_format import AudioFormat
            from custom_components.voip_stack.core.codec_policy import CodecPolicy
            from custom_components.voip_stack.core.media.capability import MediaCompatibility
            from custom_components.voip_stack.core.media import negotiator

            compatibility = MediaCompatibility(
                optional_mappings=(("PCM", 16000, 1),),
                payload_preferences=((("PCM", 16000, 1), 112),),
            )
            preferred = [AudioFormat(16000, frame_ms=20)]
            codec_policy = CodecPolicy(audio=("PCM",))
            offer = negotiator.build_offer_directional(
                "192.0.2.1", "192.0.2.1", 40000, preferred, preferred,
                include_common_codecs=True, compatibility=compatibility,
                codec_policy=codec_policy, local_capabilities=HA_AUDIO_CAPABILITIES,
            )
            assert not sdp.offered_pcm_formats(offer)
            mappings = sdp.offered_pcm_formats(
                offer, optional_mappings=compatibility.optional_mappings)
            assert [(fmt.payload_type, fmt.encoding, fmt.sample_rate) for fmt in mappings] == [(112, "PCM", 16000)]

            answer = offer.replace("192.0.2.1", "192.0.2.2").replace("40000", "41000")
            options = dict(compatibility=compatibility, codec_policy=codec_policy,
                capabilities=HA_AUDIO_CAPABILITIES)
            selected = negotiator.answer_offer(answer, preferred, preferred, **options)
            assert isinstance(selected, negotiator.LegContract)
            assert selected.send.encoding == selected.receive.encoding == "PCM"
            assert selected.send.payload_type == selected.receive.payload_type == 112
            applied = negotiator.apply_answer(offer, answer, preferred, preferred, **options)
            assert isinstance(applied, negotiator.LegContract)
            assert applied.send.payload_type == applied.receive.payload_type == 112
            assert not any(name.endswith("peer_media_profile") for name in sys.modules)
        """)
