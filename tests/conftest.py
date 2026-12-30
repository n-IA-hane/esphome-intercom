"""Shared checkout fixtures, without loading another repository's tests."""

import importlib.util
import os
from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def product_architecture():
    """Scan the checkout once per test session. Synthetic violations use their own source trees."""
    import json
    from scripts import audit_architecture

    root = Path(__file__).resolve().parents[1]
    policy = json.loads((root / "docs/refactor/architecture-policy.json").read_text())
    return audit_architecture.scan(root, policy)


@pytest.fixture(scope="session", autouse=True)
def offline_schema_model_sources():
    # New upstream providers revalidate model URLs even with seeded caches.
    # A subprocess-only HTTP boundary supplies our authentic pinned assets.
    root = Path(__file__).resolve().parent / "fixtures"
    previous = {key: os.environ.get(key) for key in ("PYTHONPATH", "VOIP_SCHEMA_MODEL_FIXTURES")}
    os.environ["VOIP_SCHEMA_MODEL_FIXTURES"] = str(root / "wake_word_models")
    os.environ["PYTHONPATH"] = str(root / "offline_schema") + (
        os.pathsep + previous["PYTHONPATH"] if previous["PYTHONPATH"] else "")
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture(scope="session", autouse=True)
def runtime_native_core_headers(request, tmp_path_factory):
    # HA-only lanes do not need ESPHome or this compiler adapter.
    consumers = {"test_primary_voice_controls_runtime.py", "test_lvgl_settings_composition.py"}
    if not any(item.path.name in consumers for item in request.session.items):
        yield
        return
    runtime = Path(os.environ.get(
        "RUNTIME_CONTROLLER_REPO", Path(__file__).resolve().parents[2] / "esphome-runtime-controller"
    ))
    utility = runtime / "tests/native_core_headers.py"
    spec = importlib.util.spec_from_file_location("_runtime_native_core_headers", utility)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    directory = module.write_static_ring_buffer_header(
        tmp_path_factory.mktemp("runtime-native-core-headers")
    )
    previous = os.environ.get("CPLUS_INCLUDE_PATH")
    os.environ["CPLUS_INCLUDE_PATH"] = str(directory) + (os.pathsep + previous if previous else "")
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("CPLUS_INCLUDE_PATH", None)
        else:
            os.environ["CPLUS_INCLUDE_PATH"] = previous


@pytest.fixture
def received_voice(monkeypatch):
    """Return the exact PCM given to a saved message, checking the Opus file holds all of it."""
    from custom_components.voip_stack.core.opus_recorder import OpusRecorder

    given = {}
    write = OpusRecorder.write

    def tap(recorder, pcm, fmt, offset):
        given.setdefault(recorder.path, bytearray()).extend(pcm)
        write(recorder, pcm, fmt, offset)

    monkeypatch.setattr(OpusRecorder, "write", tap)

    def voice(archive, message_id, mailbox_id):
        path = archive.segment_path(message_id, mailbox_id)
        assert path.suffix == ".opus" and path.read_bytes().startswith(b"OggS")
        segment, = archive.message(message_id, mailbox_id)["segments"]
        assert segment["frames"] > 0
        return bytes(given[path])

    return voice
