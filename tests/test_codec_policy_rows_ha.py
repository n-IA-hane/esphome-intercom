"""Trunk codec lists filter automatic negotiation without introducing a rank."""

from types import SimpleNamespace

import pytest

from custom_components.voip_stack.core.codec_policy import (
    AUDIO_CODECS, CodecPolicy, DEFAULT_AUDIO_CODECS, normalize_codecs,
)

pytestmark = pytest.mark.ha


def test_legacy_disabled_rows_exclude_codecs_without_reordering_the_catalogue():
    rows = [{"codec": "PCMA", "enabled": True}, {"codec": "OPUS", "enabled": False},
            {"codec": "L16", "enabled": True}]
    assert normalize_codecs(rows, AUDIO_CODECS) == ("PCMA", "L16")
    policy = CodecPolicy.from_config({"trunk_audio_codecs": rows})
    formats = [SimpleNamespace(encoding=name) for name in ("L16", "OPUS", "PCMA")]
    assert [item.encoding for item in policy.audio_formats(formats)] == ["L16", "PCMA"]


def test_absent_trunk_filters_keep_default_audio_and_allow_video():
    default = CodecPolicy.from_config({})
    assert default.audio == DEFAULT_AUDIO_CODECS and default.video is None
    no_video = CodecPolicy.from_config({"trunk_video_codecs": []})
    assert no_video.audio == default.audio and no_video.video == ()


@pytest.mark.parametrize("raw", [("PCMU", "G722"), ("G722", "PCMU"), ("PCMU", "G722", "PCMU")])
def test_trunk_filters_have_canonical_storage_and_preserve_catalogue_order(raw):
    policy = CodecPolicy.from_config({"trunk_audio_codecs": raw})
    assert policy.audio == ("G722", "PCMU")
    formats = [SimpleNamespace(encoding=name) for name in ("PCMU", "L16", "G722")]
    assert policy.audio_formats(formats) == (formats[0], formats[2])


def test_removed_global_and_account_preferences_do_not_supply_trunk_filters():
    policy = CodecPolicy.from_config({"audio_codecs": ["PCMU"], "video_codecs": []})
    assert policy == CodecPolicy.from_config({})


@pytest.mark.parametrize("rows", [
    [{"codec": "PCMA", "enabled": "false"}],
    [{"codec": "unknown", "enabled": False}],
    [{"codec": "PCMA"}, {"codec": "PCMA"}],
    [{"codec": "PCMA", "enabled": False}],
    ["CN"],
])
def test_invalid_or_unusable_audio_filter_is_rejected(rows):
    with pytest.raises(ValueError):
        CodecPolicy.from_config({"trunk_audio_codecs": rows})
