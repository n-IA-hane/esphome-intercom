"""Cross-repository contracts for maintained ESPHome audio profiles."""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_profiles_do_not_use_removed_blocking_audio_stack_action() -> None:
    offenders: list[str] = []
    for base in (ROOT / "packages", ROOT / "yamls"):
        for path in base.rglob("*.yaml"):
            if ".esphome" in path.parts:
                continue
            if "esp_audio_stack.stop_and_wait" in path.read_text(encoding="utf-8"):
                offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_ota_waits_for_audio_stack_idle_without_blocking_main_loop() -> None:
    from tests.native_profile import profile
    from tests.test_package_composition import maintenance_begin_actions

    for relative in (
        'full-experience/single-bus/waveshare-s3-full-afe.yaml',
        'full-experience/single-bus/spotpear-ball-v2-full-afe.yaml',
    ):
        steps = maintenance_begin_actions(profile(relative))
        sink_index = next(i for i, step in enumerate(steps) if step.get('speaker.stop') == 'hw_speaker')
        stop_index = next(i for i, step in enumerate(steps) if 'esp_audio_stack.stop' in step)
        wait_index = next(i for i, step in enumerate(steps)
                          if 'esp_audio_stack.is_idle' in step.get('wait_until', {}).get('condition', {}))
        assert sink_index < stop_index < wait_index
        assert steps[sink_index]['speaker.stop'] == 'hw_speaker'
        assert steps[stop_index]['esp_audio_stack.stop'] in (None, {})
        assert steps[wait_index]['wait_until']['timeout'] == '2s'
        # Nothing may be deferred until after OTA's blocking data phase.
        assert wait_index == len(steps) - 1


def test_ws3_box_mixed_playback_limits_backlog_before_a_call() -> None:
    from tests.native_profile import by_id, profile

    box = profile("full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full-afe.yaml")
    speakers = box["speaker"]
    hw = by_id(speakers, "hw_speaker")
    mixer = by_id(speakers, "audio_mixer")
    assert str(mixer["output_speaker"]) == "hw_speaker"
    assert str(hw["buffer_duration"]) == "64ms"
    # Keep media, TTS and VoIP sharing the same DAC instead of flushing on a call.
    assert {"tts_mixer_input", "media_mixer_input", "voip_mixer_input"} <= {
        str(s["id"]) for s in mixer["source_speakers"]
    }
