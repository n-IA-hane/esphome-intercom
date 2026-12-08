"""Validate package feature selection through real ESPHome component schemas."""
import subprocess
import sys

import pytest
from esphome import yaml_util

from tests.test_package_composition import device_config


@pytest.mark.parametrize('profile', [
    'yamls/full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full-afe.yaml',
    'yamls/voip-only/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-voip.yaml',
])
def test_directory_blf_mwi_use_native_component_validation(tmp_path, profile):
    config = device_config(tmp_path, ['voip', 'directory', 'blf', 'mwi'], profile)
    result = subprocess.run([sys.executable, '-m', 'esphome', 'config', '--no-defaults', str(config)],
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    path = tmp_path / 'expanded.yaml'
    path.write_text(result.stdout)
    document = yaml_util.load_yaml(path)
    assert 'ldap_directory' in document
    assert document['voip_stack']['blf']['max_subscriptions'] == 16
    assert document['voip_stack']['registration']['message_waiting'] is True
    assert 'firmware_feature_check' not in document


@pytest.mark.parametrize('feature,absent_component', [
    ('sendspin', 'sendspin'),
    ('wake_word', 'micro_wake_word'),
    ('timers', 'voice_assistant'),
    ('video', 'esp32_camera'),
])
def test_missing_feature_dependencies_remain_disabled(tmp_path, feature, absent_component):
    config = device_config(tmp_path, [feature])
    result = subprocess.run([sys.executable, '-m', 'esphome', 'config', '--no-defaults', str(config)],
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    path = tmp_path / 'expanded.yaml'
    path.write_text(result.stdout)
    assert absent_component not in yaml_util.load_yaml(path)
