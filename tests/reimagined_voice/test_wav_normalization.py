"""XTTS servers on newer torchaudio write 32-bit float WAVs ("unknown format: 3"); the adapter must normalize them."""
from __future__ import annotations

import io
import struct
import wave
from array import array

import morrowind_voice_adapter as adapter


def _wav_bytes(tag: int, bits: int, frames: bytes, *, rate: int = 24000, channels: int = 1, extensible: bool = False,
               data_size: int | None = None) -> bytes:
    align = channels * bits // 8
    if extensible:
        sub_format = struct.pack("<H", tag) + b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
        fmt_body = struct.pack("<HHIIHHHHI", 0xFFFE, channels, rate, rate * align, align, bits, 22, bits, 0x4) + sub_format
    else:
        fmt_body = struct.pack("<HHIIHH", tag, channels, rate, rate * align, align, bits)
    size = len(frames) if data_size is None else data_size
    chunks = b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body + b"data" + struct.pack("<I", size) + frames
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks


def _read_pcm16(data: bytes) -> tuple[wave._wave_params, list[int]]:
    with wave.open(io.BytesIO(data), "rb") as wf:
        params = wf.getparams()
        samples = array("h")
        samples.frombytes(wf.readframes(wf.getnframes()))
    return params, list(samples)


def test_float32_wav_becomes_pcm16_with_matching_samples():
    floats = array("f", [0.0, 0.5, -0.5, 1.0, -1.0, 1.7, -3.0])
    src = _wav_bytes(3, 32, floats.tobytes())

    params, samples = _read_pcm16(adapter._normalize_wav_to_pcm16(src))

    assert params.sampwidth == 2 and params.nchannels == 1 and params.framerate == 24000
    # Out-of-range floats are clipped instead of wrapping around into loud noise.
    assert samples == [0, 16384, -16384, 32767, -32768, 32767, -32768]


def test_extensible_float_and_24_bit_pcm_are_converted():
    ext = _wav_bytes(3, 32, array("f", [0.25, -0.25]).tobytes(), extensible=True)
    _, ext_samples = _read_pcm16(adapter._normalize_wav_to_pcm16(ext))
    assert ext_samples == [8192, -8192]

    pcm24 = b"".join(v.to_bytes(3, "little", signed=True) for v in (4194304, -4194304, 0))
    _, s24 = _read_pcm16(adapter._normalize_wav_to_pcm16(_wav_bytes(1, 24, pcm24, channels=1)))
    assert s24 == [16384, -16384, 0]


def test_streamed_unknown_data_size_still_converts():
    floats = array("f", [0.5] * 10)
    src = _wav_bytes(3, 32, floats.tobytes(), data_size=0xFFFFFFFF)
    params, samples = _read_pcm16(adapter._normalize_wav_to_pcm16(src))
    assert params.nframes == 10 and samples[0] == 16384


def test_pcm16_and_non_wav_bytes_pass_through_unchanged():
    pcm16 = _wav_bytes(1, 16, array("h", [1, -1, 300]).tobytes())
    assert adapter._normalize_wav_to_pcm16(pcm16) is pcm16
    junk = b"not a wav file at all"
    assert adapter._normalize_wav_to_pcm16(junk) is junk


def test_duration_reads_float_wav_without_raising(tmp_path):
    one_second = array("f", [0.0] * 24000).tobytes()
    float_file = tmp_path / "float.wav"
    float_file.write_bytes(_wav_bytes(3, 32, one_second))
    assert abs(adapter.get_audio_duration_seconds(str(float_file)) - 1.0) < 1e-6

    broken = tmp_path / "broken.wav"
    broken.write_bytes(b"RIFF\x00\x00")
    assert adapter.get_audio_duration_seconds(str(broken)) == 0.0


def test_voice_server_down_fails_fast_after_one_failed_cycle(monkeypatch):
    """With XTTS not running, only the first sentence waits on retries; later ones fail at once."""
    import time
    import urllib.error

    import pytest

    calls = {"n": 0}

    def refuse(*args, **kwargs):
        calls["n"] += 1
        raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))

    class _Cfg:
        class xtts:
            service_url = "http://127.0.0.1:8021"
            language = "en"
            timeout_seconds = 1.0

    monkeypatch.setattr(adapter, "_config", _Cfg)
    monkeypatch.setattr(adapter, "urlopen_local", refuse)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(adapter, "_xtts_down_until", 0.0)

    with pytest.raises(adapter.VoiceServiceUnavailableError):
        adapter._post_xtts("Hello.", "mw_dunmer_m", "r1")
    first_cycle = calls["n"]
    with pytest.raises(adapter.VoiceServiceUnavailableError):
        adapter._post_xtts("Second line.", "mw_dunmer_m", "r2")
    assert first_cycle == 9  # one /status check (is the model still loading?), then 8 connection retries
    assert calls["n"] == first_cycle  # no new connection attempts while marked down
