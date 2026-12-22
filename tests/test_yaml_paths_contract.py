import json
import os
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
import subprocess
from types import ModuleType

import pytest


ROOT = Path(__file__).resolve().parents[1]
RELEASES = {name: item["release_tag"] for name, item in
            json.loads((ROOT / "qualification/sources.json").read_text())["repositories"].items()}
CAMERA_TAG = RELEASES["esphome-esp-video-camera"]


def _load_yaml_paths() -> ModuleType:
    loader = SourceFileLoader(
        "yaml_paths_contract", str(ROOT / "scripts/yaml_paths.sh")
    )
    spec = spec_from_loader(loader.name, loader)
    assert spec is not None
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


def _expected_mode() -> str:
    mode = os.environ.get("YAML_PATH_MODE", "remote").strip().lower()
    if mode not in {"local", "remote"}:
        raise AssertionError("YAML_PATH_MODE must be local or remote")
    return mode


def test_checked_yaml_paths_are_consistent() -> None:
    subprocess.run(
        [
            str(ROOT / "scripts/yaml_paths.sh"),
            "check",
            "--expect",
            _expected_mode(),
        ],
        cwd=ROOT,
        check=True,
    )


def test_check_file_limits_the_expected_mode_gate() -> None:
    target = "yamls/voip-only/single-bus/generic-s3-voip.yaml"
    expected = _expected_mode()
    opposite = "remote" if expected == "local" else "local"
    result = subprocess.run(
        [
            str(ROOT / "scripts/yaml_paths.sh"),
            "check",
            "--expect",
            opposite,
            "--file",
            target,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    failures = [
        line for line in (result.stdout + result.stderr).splitlines() if line.startswith("FAIL:")
    ]
    assert f"FAIL: {target} ({expected}, expected {opposite})" in failures
    # One selected file may fail multiple guards, but no other file may leak
    # into this scoped mode/source check.
    assert all(line.startswith(f"FAIL: {target} (") for line in failures)


def test_p4_camera_package_path_is_relative_to_the_top_level_yaml() -> None:
    yaml_paths = _load_yaml_paths()
    package = ROOT / "packages/voip/p4_video_h264.yaml"

    source_root = yaml_paths.camera_source_root(package)
    source = yaml_paths.relative(
        source_root, yaml_paths.CAMERA_ROOT / "components"
    )

    top_level_yaml_directory = ROOT / "yamls/voip-only/single-bus"
    camera_components = ROOT.parent / "esphome-esp-video-camera/components"
    assert source_root == top_level_yaml_directory
    assert not Path(source).is_absolute()
    assert (top_level_yaml_directory / source).resolve() == camera_components.resolve()


@pytest.mark.parametrize("ref,expected", [
    ("dev", "n-IA-hane/esphome-esp-video-camera@dev"),
    ("main", f"n-IA-hane/esphome-esp-video-camera@{CAMERA_TAG}"),
    ("v2026.12.0", "n-IA-hane/esphome-esp-video-camera@main"),
    ("v2026.12.0-rc.1", "n-IA-hane/esphome-esp-video-camera@main"),
    ("v2026.12.0-dev", "n-IA-hane/esphome-esp-video-camera@dev"),
])
def test_remote_camera_source_follows_the_selected_channel(tmp_path: Path, ref, expected) -> None:
    tool = _load_yaml_paths()
    config = tmp_path / "camera.yaml"
    config.write_text("external_components:\n  - source: placeholder\n    components: [esp_video_camera]\n")
    tool.rewrite_camera(config, ref)
    assert f"source: github://{expected}" in config.read_text()


def test_global_selection_preserves_private_local_overrides(tmp_path: Path) -> None:
    tool = _load_yaml_paths()
    maintained = tmp_path / "phone.yaml"
    private = tmp_path / "phone-local.yaml"
    assert tool.selected([maintained, private], None) == [maintained]
    assert tool.selected([maintained, private], str(private)) == [private]


@pytest.mark.parametrize('channel', ['dev', 'main', 'v2026.12.0-dev', 'v2026.12.0'])
def test_audio_ref_follows_selected_channel_and_local_roundtrip_preserves_the_path(tmp_path, channel):
    tool = _load_yaml_paths()
    config = tmp_path / 'phone.yaml'
    url, checkout = tool.REPOS['audio_stack_components_source']
    local = tool.relative(config.parent, checkout / 'esphome/components')
    original = 'substitutions:\n  audio_stack_components_source: "' + local + '"\n'
    config.write_text(original)
    tool.rewrite_sources(config, channel)
    actual = RELEASES["esphome-audio-stack"] if channel == "main" else channel
    assert config.read_text() == f'substitutions:\n  audio_stack_components_source: "{url}@{actual}"\n'
    assert list(tool.source_errors(config, channel, True)) == []
    other_channel = "main" if channel == "dev" else "dev"
    expected = RELEASES["esphome-audio-stack"] if other_channel == "main" else other_channel
    assert list(tool.source_errors(config, other_channel, True)) == [
        f"source channel {actual}, expected {expected}"
    ]
    tool.rewrite_sources(config, 'local')
    assert config.read_text() == original


def test_managed_files_include_new_public_yaml_and_exclude_gitignored_work(tmp_path: Path) -> None:
    tool = _load_yaml_paths()
    tool.ROOT = tmp_path
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("yamls/private.yaml\npackages/private.yaml\n")
    for folder in ("yamls", "packages"):
        directory = tmp_path / folder
        directory.mkdir()
        for name in ("tracked.yaml", "new-phone.yaml", "private.yaml", "phone-local.yaml", "secrets.yaml"):
            (directory / name).write_text("substitutions: {}\n")
        subprocess.run(["git", "add", f"{folder}/tracked.yaml"], cwd=tmp_path, check=True)
        assert tool.managed_files(directory) == sorted([
            directory / "new-phone.yaml", directory / "tracked.yaml"
        ])


def test_standalone_native_example_checks_exact_channel_and_roundtrips(tmp_path: Path) -> None:
    tool = _load_yaml_paths()
    example = tmp_path / 'native-phone.yaml'
    example.write_text('esphome:\n  name: native-phone\nexternal_components:\n'
                       '  - source: github://n-IA-hane/esphome-voip-stack@main\n'
                       '    components: [voip_stack]\n')
    assert tool.mode(example) == 'remote'
    assert list(tool.source_errors(example, 'dev', True)) == ['source channel main, expected dev']
    tool.rewrite_sources(example, 'dev')
    assert '@dev' in example.read_text()
    assert list(tool.source_errors(example, 'dev', True)) == []
    tool.rewrite_sources(example, 'local')
    assert tool.mode(example) == 'local'
    assert '@dev' not in example.read_text()
    tool.rewrite_sources(example, 'main')
    assert tool.mode(example) == 'remote'
    assert list(tool.source_errors(example, 'main', True)) == []


def test_coordinated_sources_include_the_tracked_native_example() -> None:
    tool = _load_yaml_paths()
    repository = tool.REPOS['voip_stack_components_source'][1]
    expected = repository / 'examples/native-full-duplex.yaml'
    if not expected.is_file():
        return  # An Intercom-only checkout has no sibling examples to update.
    assert expected in tool.standalone_examples()


def test_remote_check_follows_package_includes(tmp_path: Path) -> None:
    tool = _load_yaml_paths()
    tool.ROOT = tmp_path
    (tmp_path / 'yamls').mkdir()
    (tmp_path / 'packages').mkdir()
    (tmp_path / 'yamls/device.yaml').write_text(
        'esphome:\n  name: package-check\npackages:\n'
        '  voice: github://n-IA-hane/esphome-intercom/packages/voice.yaml@main\n'
    )
    (tmp_path / 'packages/voice.yaml').write_text(
        'packages:\n  controller: !include ../../undeclared-repository/controller.yaml\n'
    )
    assert tool.check('remote', None) == 1


def test_single_device_entrypoint_gets_all_local_and_remote_source_overrides(tmp_path):
    tool = _load_yaml_paths()
    config = tmp_path / 'waveshare-p4-test.yaml'
    config.write_text('substitutions:\n  firmware_features: [voip, display, video]\n'
                      'packages:\n  device: github://n-IA-hane/esphome-intercom/packages/devices/waveshare-p4-phone-jpeg.yaml@main\n')
    tool.rewrite_yaml(config, 'local')
    text = config.read_text()
    for key in ('ext_components_source', 'voip_stack_components_source', 'audio_stack_components_source',
                'runtime_controller_components_source', 'esp_video_renderer_components_source',
                'esp_screenshot_components_source'):
        assert key + ':' in text
    assert 'camera_components_source:' in text
    assert 'intercom_idf_root:' in text
    assert '!include ' in text
    tool.rewrite_yaml(config, 'dev')
    text = config.read_text()
    assert 'packages/devices/waveshare-p4-phone-jpeg.yaml@dev' in text
    assert 'github://n-IA-hane/esphome-audio-stack@dev' in text
    assert 'github://n-IA-hane/esphome-video-renderer@dev' in text
    assert 'github://n-IA-hane/esphome-screenshot@dev' in text
    assert 'github://n-IA-hane/esphome-esp-video-camera@dev' in text
    assert 'intercom_idf_ref: "dev"' in text
    assert 'intercom_idf_root: ""' in text


def test_camera_source_variable_is_owned_by_the_top_level_profile(tmp_path):
    tool = _load_yaml_paths()
    config = tmp_path / 'camera.yaml'
    text = 'external_components:\n  - source: ${camera_components_source}\n    components: [esp_video_camera]\n'
    config.write_text(text)
    tool.rewrite_camera(config, 'local')
    assert config.read_text() == text


def test_remote_ref_check_rejects_mixed_component_channels(tmp_path):
    tool = _load_yaml_paths()
    tool.ROOT = tmp_path
    (tmp_path / 'yamls').mkdir()
    (tmp_path / 'packages').mkdir()
    config = tmp_path / 'yamls/device.yaml'
    text = ('substitutions:\n'
            '  ext_components_source: "github://n-IA-hane/esphome-intercom@dev"\n'
            '  voip_stack_components_source: "github://n-IA-hane/esphome-voip-stack@main"\n'
            '  camera_components_source: "github://n-IA-hane/esphome-esp-video-camera@dev"\n'
            'packages:\n  device: github://n-IA-hane/esphome-intercom/packages/devices/phone.yaml@dev\n')
    config.write_text(text)
    assert tool.check('remote', None, 'dev') == 1
    config.write_text(text.replace('esphome-voip-stack@main', 'esphome-voip-stack@dev'))
    assert tool.check('remote', None, 'dev') == 0


def test_package_defaults_and_direct_sources_follow_channel_without_changing_includes(tmp_path):
    tool = _load_yaml_paths()
    package = tmp_path / "fragment.yaml"
    original = ('substitutions:\n'
                '  esp_video_renderer_components_source: ${ esp_video_renderer_components_source | default("github://n-IA-hane/esphome-video-renderer@main") }\n'
                'packages:\n  audio: !include ../audio/profile.yaml\n'
                'external_components:\n  - source: github://n-IA-hane/esphome-esp-video-camera@main\n'
                '  - source:\n      type: git\n      url: https://github.com/n-IA-hane/esphome-screenshot.git\n      ref: main\n'
                '  - source: github://Psix-anp/esphome-esp-video-camera@main\n')
    package.write_text(original)
    tool.rewrite_sources(package, "dev")
    text = package.read_text()
    assert 'default("github://n-IA-hane/esphome-video-renderer@dev")' in text
    assert 'audio: !include ../audio/profile.yaml' in text
    assert 'github://n-IA-hane/esphome-esp-video-camera@dev' in text
    assert '      ref: dev' in text
    assert 'github://Psix-anp/esphome-esp-video-camera' not in text
    assert list(tool.source_errors(package, "dev", True)) == []
    package.write_text(text.replace('      ref: dev', '      ref: main'))
    assert list(tool.source_errors(package, "dev", True)) == ['git source channel main, expected dev']


def test_package_default_round_trip_preserves_expression(tmp_path):
    tool = _load_yaml_paths()
    tool.ROOT = tmp_path
    directory = tmp_path / 'packages'
    directory.mkdir()
    package = directory / 'source.yaml'
    original = 'substitutions:\n  ext_components_source: ${ ext_components_source | default("github://n-IA-hane/esphome-intercom@dev") }\n'
    package.write_text(original)
    tool.rewrite_sources(package, 'local')
    assert 'default("' + str(tool.URLS['github://n-IA-hane/esphome-intercom'] / 'esphome/components') + '")' in package.read_text()
    assert list(tool.source_errors(package, 'dev', True)) == ['absolute local source path in public YAML']
    tool.rewrite_sources(package, 'dev')
    assert package.read_text() == original


@pytest.mark.parametrize('source', [
    '/workspace/checkouts/esphome/components',
    '/srv/esphome/components',
    '/Users/developer/VoIP Stack/esphome/components',
    '/opt/esphome/components',
    '/',
])
@pytest.mark.parametrize('expression', [False, True])
def test_remote_sources_reject_absolute_paths_under_any_checkout_root(tmp_path, source, expression):
    tool = _load_yaml_paths()
    value = '${ ext_components_source | default("' + source + '") }' if expression else '"' + source + '"'
    package = tmp_path / 'source.yaml'
    package.write_text('substitutions:\n  ext_components_source: ' + value + '\n')
    assert list(tool.source_errors(package, 'dev', True)) == ['absolute local source path in public YAML']
    assert list(tool.source_errors(package, 'dev', False)) == []


@pytest.mark.parametrize('value', [
    '"https://example.invalid/components"',
    '"github://n-IA-hane/esphome-intercom@dev"',
    '"../esphome/components"',
    '"../../other/components"',
    '${ ext_components_source | default("github://n-IA-hane/esphome-intercom@dev") }',
    '${ ext_components_source | default("https://example.invalid/components") }',
])
def test_remote_source_guard_preserves_portable_values(tmp_path, value):
    tool = _load_yaml_paths()
    package = tmp_path / 'source.yaml'
    package.write_text('substitutions:\n  ext_components_source: ' + value + '\n')
    assert list(tool.source_errors(package, 'dev', True)) == []


def test_remote_source_guard_keeps_non_source_settings_out_of_scope(tmp_path):
    tool = _load_yaml_paths()
    package = tmp_path / 'source.yaml'
    package.write_text('substitutions:\n  label: "/workspace/example"\n')
    assert list(tool.source_errors(package, 'dev', True)) == []


def test_global_managed_files_exclude_debug_not_ready_and_private(tmp_path):
    tool = _load_yaml_paths()
    tool.ROOT = tmp_path
    directory = tmp_path / 'yamls'
    (directory / 'debug').mkdir(parents=True)
    for relative in ('phone.yaml', 'phone-local.yaml', 'secrets.yaml', 'future_NOT_READY.yaml', 'debug/test.yaml'):
        (directory / relative).write_text('substitutions: {}\n')
    assert tool.yaml_files() == [directory / 'phone.yaml']


def test_relative_sources_do_not_require_optional_checkouts(tmp_path):
    tool = _load_yaml_paths()
    assert tool.relative(tmp_path / 'project/yamls', tmp_path / 'native/esphome/components') == '../../native/esphome/components'


def test_global_ref_gate_checks_package_defaults(tmp_path):
    tool = _load_yaml_paths()
    tool.ROOT = tmp_path
    (tmp_path / 'yamls').mkdir()
    (tmp_path / 'packages').mkdir()
    (tmp_path / 'yamls/device.yaml').write_text('packages:\n  device: github://n-IA-hane/esphome-intercom/packages/phone.yaml@dev\n')
    package = tmp_path / 'packages/phone.yaml'
    package.write_text('substitutions:\n  ext_components_source: github://n-IA-hane/esphome-intercom@main\n')
    assert tool.check('remote', None, 'dev') == 1
    tool.rewrite_sources(package, 'dev')
    assert tool.check('remote', None, 'dev') == 0


def test_absent_local_gmf_keeps_registry_dependency(tmp_path):
    tool = _load_yaml_paths()
    tool.ROOT = tmp_path / "intercom"
    tool.ROOT.mkdir()
    config = tool.ROOT / "device.yaml"
    config.write_text("substitutions: {}\npackages:\n  device: github://n-IA-hane/esphome-intercom/packages/devices/generic-s3-afe.yaml@dev\n")
    tool.rewrite_yaml(config, "local")
    assert 'gmf_ai_audio_source: ""' in config.read_text()
    local_gmf = tmp_path / "esp-gmf/elements/gmf_ai_audio"
    local_gmf.mkdir(parents=True)
    tool.rewrite_yaml(config, "local")
    assert f'gmf_ai_audio_source: "{local_gmf}"' in config.read_text()


@pytest.mark.parametrize("ref,expected", [("dev", "n-IA-hane/esphome-esp-video-camera@dev"),
                                          ("main", f"n-IA-hane/esphome-esp-video-camera@{CAMERA_TAG}")])
def test_camera_package_defaults_includes_and_nested_git_roundtrip(tmp_path, ref, expected):
    tool = _load_yaml_paths()
    config = tmp_path / "waveshare-p4-camera.yaml"
    camera = tool.CAMERA_ROOT
    config.write_text('substitutions:\n  camera_components_source: ${ camera_components_source | default("github://Psix-anp/esphome-esp-video-camera@main") }\n'
        'packages:\n  camera: !include ' + tool.relative(tmp_path, camera / 'packages/camera.yaml') + '\n'
        'external_components:\n  - source:\n      type: git\n      url: https://github.com/Psix-anp/esphome-esp-video-camera.git\n      ref: main\n')
    original_include = '!include ' + tool.relative(tmp_path, camera / 'packages/camera.yaml')
    tool.rewrite_sources(config, ref)
    assert f'default("github://{expected}")' in config.read_text()
    assert f'url: https://github.com/{expected.split("@")[0]}.git' in config.read_text()
    assert list(tool.source_errors(config, ref, True)) == []
    tool.rewrite_yaml(config, ref)
    assert f'github://{expected.split("@")[0]}/packages/camera.yaml@{expected.split("@")[1]}' in config.read_text()
    tool.rewrite_yaml(config, 'local')
    tool.rewrite_sources(config, 'local')
    assert original_include in config.read_text()
    assert '  camera_components_source: \"' + tool.relative(tmp_path, camera / 'components') + '\"' in config.read_text()
    tool.rewrite_yaml(config, ref)
    tool.rewrite_sources(config, ref)
    assert list(tool.source_errors(config, ref, True)) == []


@pytest.mark.parametrize("channel,source", [
    ("main", "Psix-anp/esphome-esp-video-camera@main"),
    ("dev", "Psix-anp/esphome-esp-video-camera@main"),
    ("dev", "n-IA-hane/esphome-esp-video-camera@main"),
    ("main", "n-IA-hane/esphome-esp-video-camera@dev"),
])
def test_camera_checker_rejects_wrong_owner_or_ref(tmp_path, channel, source):
    tool = _load_yaml_paths()
    config = tmp_path / "camera.yaml"
    config.write_text(f'external_components:\n  - source: github://{source}\n    components: [esp_video_camera]\n')
    assert list(tool.source_errors(config, channel, True))
    tool.rewrite_camera(config, channel)
    assert list(tool.source_errors(config, channel, True)) == []


@pytest.mark.parametrize("camera_owner", ["n-IA-hane", "Psix-anp"])
def test_exact_manifest_preserves_per_repository_revisions(tmp_path: Path, camera_owner: str) -> None:
    tool = _load_yaml_paths()
    catalog = json.loads((ROOT / "qualification/sources.json").read_text())
    components = {
        name: {"repository": source["repository"], "sha": str(index) * 40}
        for index, (name, source) in enumerate(
            ((name, source) for name, source in catalog["repositories"].items()
             if name != "esphome-intercom"), 1)
    }
    components["esphome-esp-video-camera"]["repository"] = f"{camera_owner}/esphome-esp-video-camera"
    manifest = tmp_path / "sources.json"
    manifest.write_text(json.dumps({"version": 1, "backend_sha": "a" * 40,
                                    "components": components}))
    tool.load_manifest(manifest)
    config = tmp_path / "dependencies.yaml"
    config.write_text("\n".join(
        f"{name}: github://{item['repository']}@dev" for name, item in components.items()
    ) + "\n")
    tool.rewrite_sources(config, "main")
    assert not list(tool.source_errors(config, "main", True))
    for name, item in components.items():
        assert f"github://{item['repository']}@{item['sha']}" in config.read_text()


def test_round_avatar_provider_switches_with_component_sources(tmp_path, monkeypatch):
    paths = _load_yaml_paths()
    monkeypatch.setattr(paths, "ROOT", tmp_path)
    package = tmp_path / "packages/round_avatar.yaml"
    package.parent.mkdir()
    package.write_text((ROOT / "packages/features/presentation/round_avatar.yaml").read_text())
    paths.rewrite_sources(package, "local")
    local = package.read_text()
    assert str(paths.URLS[paths.MEDIA_URL] / "components") in local
    assert "esphome/components" not in local
    paths.rewrite_sources(package, "dev")
    assert "github://n-IA-hane/esphome-lvgl-media@dev" in package.read_text()
    assert not list(paths.source_errors(package, "dev", True))
    paths.rewrite_sources(package, "main")
    assert paths.MEDIA_URL + "@" + RELEASES['esphome-lvgl-media'] in package.read_text()
    assert not list(paths.source_errors(package, "main", True))
    paths.EXACT_SOURCES["esphome-lvgl-media"] = (paths.MEDIA_URL, "a" * 40)
    paths.rewrite_sources(package, "dev")
    assert paths.MEDIA_URL + "@" + "a" * 40 in package.read_text()
    paths.rewrite_sources(package, "local")
    assert package.read_text() == local


def test_main_pins_every_source_including_package_assets_idf_and_camera(tmp_path):
    tool = _load_yaml_paths()
    catalog = json.loads((ROOT / 'qualification/sources.json').read_text())['repositories']
    config = tmp_path / 'p4.yaml'
    config.write_text('substitutions:\n  assets_base: "https://github.com/n-IA-hane/esphome-intercom/raw/main/"\n'
                      '  intercom_idf_ref: "main"\npackages:\n'
                      '  device: github://n-IA-hane/esphome-intercom/packages/devices/waveshare-p4-phone-jpeg.yaml@main\n'
                      'external_components:\n  - source: github://n-IA-hane/esphome-lvgl-media@main\n'
                      '  - source: github://example/other-component@main\n')
    assert list(tool.source_errors(config, 'main', True))
    for channel in ['main', 'local', 'dev', 'local', 'main']:
        tool.rewrite_yaml(config, channel)
        tool.rewrite_sources(config, channel)
        text = config.read_text()
        assert 'github://example/other-component@main' in text
        if channel == 'local':
            assert tool.mode(config) == 'local'
            continue
        refs = RELEASES if channel == 'main' else dict.fromkeys(catalog, 'dev')
        for name, source in catalog.items():
            assert 'github://' + source['repository'] + '@' + refs[name] in text
        backend = refs['esphome-intercom']
        assert f'packages/devices/waveshare-p4-phone-jpeg.yaml@{backend}' in text
        assert f'assets_base: "https://github.com/n-IA-hane/esphome-intercom/raw/{backend}/"' in text
        assert f'intercom_idf_ref: "{backend}"' in text
        assert not list(tool.source_errors(config, channel, True))
    for name, source in catalog.items():
        target = 'github://' + source['repository'] + '@'
        config.write_text(text.replace(target + source['release_tag'], target + 'main'))
        assert list(tool.source_errors(config, 'main', True)), name
