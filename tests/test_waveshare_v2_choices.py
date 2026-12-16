"""Same-board codec calibration and native package choices for Waveshare V2."""
from __future__ import annotations

import math

import pytest

from tests.native_profile import profile

LEGACY_PROFILES = {
    'aec': 'experimental/waveshare-s3-touch-lcd-1.85c-box-v2/waveshare-s3-touch-lcd-1.85c-box-v2-full-aec.yaml',
    'afe': 'full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full-afe.yaml',
}


@pytest.mark.parametrize('backend', ['aec', 'afe'])
def test_v2_codec_calibration_belongs_to_board_not_processor(backend: str) -> None:
    document = profile(LEGACY_PROFILES[backend])
    audio = document['esp_audio_stack']
    codec = audio['codec']
    # NS4150B Av=240k/Rin with the V2 board's 100k input resistors.
    assert codec['output'].get('pa_gain', 0.0) == pytest.approx(20 * math.log10(2.4), abs=0.01)
    # Both DSP choices receive the same unclipped analog microphone input and
    # independently amplified MIC3 playback reference (serial TDM slot 1).
    assert codec['input']['gain_db'] == 0.0
    assert codec['input']['ref_channel'] == 2
    assert codec['input']['ref_gain_db'] == 24.0
    assert audio['tdm_ref_slot'] == 1
    assert audio['sample_rate'] == 48000
    assert audio['output_sample_rate'] == 16000


PUBLIC = 'yamls/full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full.yaml'


def _config(directory, **choices):
    from esphome import yaml_util
    from tests.test_package_composition import device_config

    config = device_config(directory, ['voice', 'wake_word', 'voip', 'music', 'sendspin', 'timers', 'display', 'diagnostics'], PUBLIC)
    document = yaml_util.load_yaml(config)
    document['substitutions'].update(choices)
    config.write_text(yaml_util.dump(document))
    return config


def _expand(config):
    from pathlib import Path
    import subprocess
    import sys

    from esphome import yaml_util

    result = subprocess.run([sys.executable, '-m', 'esphome', 'config', '--no-defaults', str(config)],
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Could not resolve substitution' not in result.stderr
    output = Path(config).with_name('expanded.yaml')
    output.write_text(result.stdout)
    return yaml_util.load_yaml(output)


@pytest.mark.parametrize('backend', ['aec', 'afe'])
@pytest.mark.parametrize('mix', ['passthrough', 'average'])
@pytest.mark.parametrize('transport', ['udp', 'tcp'])
def test_v2_native_choices_bind_one_processor_and_same_consumer(tmp_path, backend, mix, transport):
    document = _expand(_config(tmp_path, audio_processor=backend, mic_mix=mix,
                               voip_transport=transport, mic_id='custom_processed_mic'))
    assert ('esp_aec' in document) is (backend == 'aec')
    assert ('esp_afe' in document) is (backend == 'afe')
    assert 'audio_dsp_iram' not in document
    audio = document['esp_audio_stack']
    assert audio['mic_mix'] == ('average' if backend == 'afe' else mix)
    assert audio['tdm_mic_slots'] == ([0, 2] if backend == 'afe' or mix == 'average' else [0])
    assert str(audio['processor_id']) == backend + '_processor'
    assert document['voip_stack']['transport'] == transport
    assert document['voip_stack'].get('tx_task_core', 0) == 0
    assert document['micro_wake_word'].get('task_core', -1) == -1
    assert document['esp32']['framework']['advanced']['compiler_optimization'] == 'SIZE'
    for consumer in ('voice_assistant', 'micro_wake_word', 'voip_stack'):
        assert 'custom_processed_mic' in str(document[consumer]['microphone'])
    assert str(document['microphone'][0]['id']) == 'custom_processed_mic'
    assert len(document['microphone']) == 1
    assert 'wake_calibration' not in str(document['button'])
    assert 'ui_wake_calibration' not in str(document['lvgl'])
    if backend == 'afe':
        processor = document['esp_afe']
        assert processor['mic_num'] == 1
        assert processor['se_enabled'] is False
        assert processor['ns_enabled'] is True
        assert processor['output_prebuffer_frames'] == 0
        assert processor['agc_enabled'] is False
        agc = [item['agc'] for item in document['switch'] if 'agc' in item]
        assert len(agc) == 1
        if agc:
            assert agc[0]['restore_mode'] == 'RESTORE_DEFAULT_OFF'
    components = {component for provider in document['external_components']
                  for component in provider.get('components', [])}
    assert ('esp_afe' in components) is (backend == 'afe')
    assert ('esp_aec' in components) is (backend == 'aec')
    # Hardware calibration survives every choice rather than following a DSP.
    assert audio['codec']['input']['gain_db'] == 0.0
    assert audio['codec']['input']['ref_gain_db'] == 24.0
    assert audio['codec']['output']['pa_gain'] == 7.6


@pytest.mark.parametrize('choice,value', [('audio_processor', 'afee'), ('mic_mix', 'stereo-ish'), ('voip_transport', 'sctp')])
def test_v2_invalid_choices_fail_validation(tmp_path, choice, value):
    import subprocess
    import sys

    config = _config(tmp_path, **{choice: value})
    result = subprocess.run([sys.executable, '-m', 'esphome', 'config', '--no-defaults', str(config)],
                            capture_output=True, text=True, timeout=180)
    assert result.returncode != 0
    assert value in result.stdout + result.stderr


def test_v2_uppercase_choices_resolve_same_backend(tmp_path):
    document = _expand(_config(tmp_path, audio_processor='AFE', mic_mix='AVERAGE', voip_transport='TCP'))
    assert 'esp_aec' not in document and document['esp_afe']['mic_num'] == 1
    # `config --no-defaults` preserves scalar spelling; codegen receives the
    # validated lower-case enum from the VoIP component's existing schema.
    assert str(document['voip_stack']['transport']).lower() == 'tcp'


@pytest.mark.parametrize('backend, mix, expected', [
    ('afe', 'passthrough', [0, 2]),
    ('afe', 'average', [0, 2]),
    ('aec', 'passthrough', [0]),
    ('aec', 'average', [0, 2]),
])
def test_v2_swap_does_not_change_average_without_wake_filter(tmp_path, backend, mix, expected):
    document = _expand(_config(tmp_path, audio_processor=backend, mic_mix=mix,
                               swap_afe_microphones='true'))
    audio = document['esp_audio_stack']
    assert audio['tdm_mic_slots'] == expected
    assert audio['tdm_ref_slot'] == 1
    assert audio['codec']['input']['ref_channel'] == 2


@pytest.mark.parametrize('panel', [True, False])
@pytest.mark.parametrize('processor,mix', [('afe', 'average'), ('afe', 'passthrough'), ('aec', 'average'), ('aec', 'passthrough')])
def test_v2_wake_filter_only_feeds_wake_word(tmp_path, panel, processor, mix):
    from tests.test_package_composition import device_config

    features = ['voice', 'wake_word', 'wake_filter']
    if panel:
        features += ['voip', 'music', 'timers', 'display', 'sendspin']
    config = device_config(tmp_path, features, PUBLIC, overrides={
        'audio_processor': processor, 'mic_mix': mix, 'mic_id': 'custom_processed_mic',
        'swap_afe_microphones': 'true',
    })
    document = _expand(config)
    expected_slots = [0, 2] if (processor, mix) == ('aec', 'passthrough') else [2, 0]
    assert document['esp_audio_stack']['tdm_mic_slots'] == expected_slots
    assert document['esp_audio_stack']['mic_mix'] == ('average' if processor == 'afe' else mix)
    assert document['esp_audio_stack']['tdm_ref_slot'] == 1
    mics = {m['id']: m for m in document['microphone']}
    assert set(mics) == {'custom_processed_mic', 'mic_focus'}
    wake = mics['mic_focus']['wake_filter']
    assert wake['id'] == 'wake_dsp'
    assert wake['source'] == 'custom_processed_mic'
    assert wake['calibration'] == 'automatic'
    assert wake['max_gain'] == 20
    assert 'initial_profile' not in wake
    assert 'mic_focus' in str(document['micro_wake_word']['microphone'])
    assert 'custom_processed_mic' in str(document['voice_assistant']['microphone'])
    mixer = next(s for s in document['speaker'] if s['id'] == 'audio_mixer')
    port = next(s for s in mixer['source_speakers'] if s['id'] == wake['speaker'])
    assert port['id'] == 'wake_calibration_speaker'
    assert (port['sample_rate'], port['bits_per_sample'], port['num_channels']) == (48000, 16, 1)
    guard = str(wake['can_calibrate'])
    for owner in ('va', 'speaker_media_player', 'mute', 'speaker_mute', 'mww', 'tts_mixer_input'):
        assert f'id({owner})' in guard
    buttons = {b.get('id'): str(b) for b in document['button']}
    assert 'start_calibration()' in buttons['wake_calibration_start']
    assert 'cancel_calibration()' in buttons['wake_calibration_cancel']
    assert 'wake_calibration_progress' in buttons['wake_calibration_start']
    publish = next(s for s in document['script'] if s['id'] == 'wake_calibration_publish')
    assert 'calibration_progress()' in str(publish)
    assert 'calibration_status()' in str(publish)
    sensor = next(s for s in document['text_sensor'] if s['id'] == 'wake_calibration_status')
    assert sensor['update_interval'] == 'never'
    if panel:
        assert 'custom_processed_mic' in str(document['voip_stack']['microphone'])
        assert 'id(phone).is_idle()' in guard
        assert 'id(media_mixer_input).is_stopped()' in guard
        assert 'timer_ringing' in guard
        page = str(document['lvgl'])
        for marker in ('wake_calibration_start', 'wake_calibration_cancel', 'ui_wake_calibration_status',
                       'Sound will play', 'Keep the room quiet'):
            assert marker in page
        assert 'settings_sync_wake_filter' in str(sensor)
        sync = next(s for s in document['script'] if s['id'] == 'settings_sync_wake_filter')
        assert 'id(wake_calibration_status).get_state()' in str(sync)
    else:
        assert 'lvgl' not in document
        assert 'settings_sync_wake_filter' not in str(sensor)


@pytest.mark.parametrize('processor,mix,wake', [
    ('afe', 'average', False),
    ('aec', 'passthrough', False),
    ('afe', 'passthrough', False),
])
def test_v2_wake_filter_requires_two_physical_inputs_and_mww(tmp_path, processor, mix, wake):
    from tests.test_package_composition import device_config

    features = ['voice', 'wake_filter'] + (['wake_word'] if wake else [])
    document = _expand(device_config(tmp_path, features, PUBLIC, overrides={
        'audio_processor': processor, 'mic_mix': mix,
    }))
    assert len(document['microphone']) == 1
    assert 'wake_calibration' not in str(document['button'])
    assert 'wake_calibration' not in str(document['speaker'])


@pytest.mark.parametrize('path', [
    LEGACY_PROFILES['afe'],
    'full-experience/single-bus/waveshare-s3-full-afe.yaml',
    'experimental/esp32-s3-box-3/esp32-s3-box-3-full-afe.yaml',
    'full-experience/single-bus/waveshare-p4-touch-full-afe-portrait.yaml',
    'full-experience/single-bus/waveshare-p4-touch-full-afe-landscape-videophone-jpeg.yaml',
    'voip-only/single-bus/waveshare-p4-touch-videophone-jpeg.yaml',
    'voip-only/single-bus/waveshare-p4-touch-videophone-h264.yaml',
])
def test_two_physical_inputs_remain_available_before_mono_afe(path):
    document = profile(path)
    stack, afe = document['esp_audio_stack'], document['esp_afe']
    slots = stack.get('tdm_mic_slots', stack.get('rx_mic_slots'))
    assert len(set(slots)) == 2
    assert stack.get('tdm_ref_slot') not in slots
    assert stack['mic_mix'] == 'average'
    assert afe['mic_num'] == 1
    assert afe['se_enabled'] is False
    assert afe['ns_enabled'] is True
    assert afe['vad_enabled'] is True
    assert afe.get('aec_enabled', True) is True
    switches = {name: control[name] for control in document['switch']
                for name in ('aec', 'ns', 'vad') if name in control}
    assert switches.keys() == {'aec', 'ns', 'vad'}
    assert all(item['restore_mode'] in ('ALWAYS_ON', 'RESTORE_DEFAULT_ON') for item in switches.values())
    assert afe['agc_enabled'] is False
    for control in document.get('switch', []):
        if 'agc' in control:
            assert control['agc']['restore_mode'] == 'RESTORE_DEFAULT_OFF'


@pytest.mark.parametrize('orientation', ['portrait', 'landscape-videophone-jpeg'])
def test_p4_wake_filter_is_an_explicit_separate_microphone(tmp_path, orientation):
    from tests.test_package_composition import device_config

    path = f'yamls/full-experience/single-bus/waveshare-p4-touch-full-afe-{orientation}.yaml'
    document = _expand(device_config(tmp_path, ['voice', 'wake_word', 'wake_filter', 'voip', 'display'], path))
    assert document['esp_audio_stack']['mic_mix'] == 'average'
    assert set(document['esp_audio_stack']['tdm_mic_slots']) == {0, 2}
    assert document['esp_audio_stack']['tdm_ref_slot'] == 1
    assert 'mic_focus' in str(document['micro_wake_word']['microphone'])
    assert 'mic_afe' in str(document['voice_assistant']['microphone'])
    assert 'mic_afe' in str(document['voip_stack']['microphone'])
    assert 'wake_calibration_start' in str(document['button'])


@pytest.mark.parametrize("path", [
    LEGACY_PROFILES["afe"],
    "voip-only/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-voip.yaml",
])
def test_box_v2_avoids_direct_psram_qspi_underflow(path):
    panel = next(item for item in profile(path)["display"] if item.get("id") == "s3_box_lcd")
    assert panel["psram_dma"] is False
