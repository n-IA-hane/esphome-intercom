"""Write a voicemail directly and decode it through the production playback reader."""
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from .voip_phase1_support import audio_format
from custom_components.voip_stack.core.mailbox_media import OpusReader
from custom_components.voip_stack.core.opus_recorder import OpusRecorder

AudioFormat = audio_format.AudioFormat


def read(path):
    reader = OpusReader(path)
    try:
        return np.frombuffer(reader.readframes(48000 * 10), dtype="<i2")
    finally:
        reader.close()


def tone(rate, duration, scale=12000):
    return scale * np.sin(np.arange(int(rate * duration)) * (2 * np.pi * 440 / rate))


def test_opus_is_the_only_file_even_before_hangup(tmp_path):
    path = tmp_path / "Casa-2026-12-27_12-05-38.opus"
    recorder = OpusRecorder(path)
    fmt = AudioFormat(16000)
    for i in range(50):
        recorder.write(tone(16000, .02).astype("<i2").tobytes(), fmt, i / 50)
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes().startswith(b"OggS")
    assert len(read(path)) > 24000
    recorder.write(tone(48000, .01).astype("<i2").tobytes(), AudioFormat(48000, frame_ms=10), 2)
    assert recorder.finish() == 96480
    audio = read(path)
    assert len(audio) == 96480
    assert np.max(np.abs(audio[1000:47000])) > 4000
    assert np.max(np.abs(audio[53000:92000])) < 100
    assert np.max(np.abs(audio[-440:])) > 4000
    with pytest.raises(FileExistsError):
        OpusRecorder(path)


def test_empty_has_no_message(tmp_path):
    path = tmp_path / "empty.opus"
    assert OpusRecorder(path).finish() == 0
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("rate,width,channels", [(8000,"s16le",1),(16000,"s24le_in_s32",1),
    (24000,"s24le",1),(44100,"s32le",2),(48000,"s16le",2),(48000,"s16le",1)])
def test_formats_and_partial_tail(tmp_path, rate, width, channels):
    path = tmp_path / "message.opus"
    rec = OpusRecorder(path)
    fmt = AudioFormat(rate, width, channels, 10)
    pcm = np.repeat(tone(rate, .11),channels).astype("<i4")
    if width == "s16le":
        data = pcm.astype("<i2").tobytes()
    elif width == "s24le":
        data = (pcm << 8).view('u1').reshape(-1,4)[:,:3].tobytes()
    else:
        data = (pcm << (16 if width=="s32le" else 8)).tobytes()
    n = fmt.nominal_frame_bytes
    for i in range(0,len(data),n):
        rec.write(data[i:i+n],fmt,i/n/100)
    assert rec.finish() == 5280
    samples = read(path)
    assert len(samples) == 5280
    assert 4000 < np.std(samples) < 14000


def test_process_exit_leaves_completed_pages_playable(tmp_path):
    path = tmp_path / "interrupted.opus"
    subprocess.run([sys.executable, "-c", """
import os, sys
from pathlib import Path
from tests.test_opus_recorder import OpusRecorder, AudioFormat, tone
rec = OpusRecorder(Path(sys.argv[1]))
for i in range(100):
    rec.write(tone(16000,.02).astype('<i2').tobytes(),AudioFormat(16000),i*.02)
os._exit(0)
""", str(path)], cwd=Path(__file__).resolve().parents[1], check=True, timeout=20)
    audio = read(path)
    assert 72000 <= len(audio) <= 96000
    assert np.std(audio) > 4000


def test_packet_jitter_does_not_insert_silence(tmp_path):
    path = tmp_path / "voice.opus"
    fmt = AudioFormat(16000, frame_ms=10)
    rec = OpusRecorder(path)
    for i in range(100):
        rec.write(tone(16000, .01).astype("<i2").tobytes(), fmt, i * .01 + .004 * (i % 3))
    assert rec.finish() == 48000
    assert len(read(path)) == 48000


def test_encoder_failure_never_creates_a_wav(tmp_path, monkeypatch):
    import av
    def unavailable(*args, **kwargs):
        raise RuntimeError("no encoder")
    monkeypatch.setattr(av, "open", unavailable)
    with pytest.raises(RuntimeError, match="no encoder"):
        OpusRecorder(tmp_path / "failed.opus")
    assert not list(tmp_path.iterdir())
