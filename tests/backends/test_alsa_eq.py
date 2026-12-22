"""Hardware-free tests for Loudness DSP and live ALSA switching."""

import asyncio
from dataclasses import replace
from unittest.mock import patch

import pytest

np = pytest.importorskip("numpy")
signal = pytest.importorskip("scipy.signal")

from qobuz_proxy.backends.alsa.backend import AlsaAudioBackend  # noqa: E402
from qobuz_proxy.backends.alsa.eq import (  # noqa: E402
    EqProcessor,
    decode_pcm,
    encode_pcm,
    shelf_coefficients,
)
from qobuz_proxy.backends.alsa.pcm import PcmFormat  # noqa: E402
from qobuz_proxy.config import EqConfig, ShelfConfig  # noqa: E402
from tests.backends.test_alsa_backend import FakeDecoder, FakePcm, _metadata  # noqa: E402

PRESET = EqConfig(
    False,
    -5.0,
    (
        ShelfConfig("low_shelf", 120, 4.0),
        ShelfConfig("high_shelf", 3500, 1.0),
    ),
)


@pytest.mark.parametrize("rate", [44100, 48000, 96000, 192000])
@pytest.mark.parametrize(
    "shelf, expected",
    [
        (PRESET.filters[0], [4.0, 2.0, 0.0]),
        (PRESET.filters[1], [0.0, 0.5, 1.0]),
    ],
)
def test_shelf_frequency_response(rate, shelf, expected):
    _, response = signal.sosfreqz(
        [shelf_coefficients(shelf, rate)],
        worN=[1, shelf.frequency_hz, rate / 2 - 1],
        fs=rate,
    )
    assert 20 * np.log10(np.abs(response)) == pytest.approx(expected, abs=0.01)


@pytest.mark.parametrize("rate", [44100, 192000])
@pytest.mark.parametrize("shelf", PRESET.filters)
def test_shelf_slope_controls_transition(rate, shelf):
    frequencies = [shelf.frequency_hz / 2, shelf.frequency_hz, shelf.frequency_hz * 2]
    responses = []
    for slope in (0.01, 0.5, 1.0):
        _, response = signal.sosfreqz(
            [shelf_coefficients(replace(shelf, slope=slope), rate)],
            worN=frequencies,
            fs=rate,
        )
        db = 20 * np.log10(np.abs(response))
        assert db[1] == pytest.approx(shelf.gain_db / 2, abs=0.001)
        responses.append(abs(db[0] - db[2]))
    assert responses[0] < responses[1] < responses[2]
    assert shelf_coefficients(shelf, rate) == shelf_coefficients(replace(shelf, slope=0.5), rate)


@pytest.mark.parametrize("bits", [16, 24, 32])
def test_pcm_signed_rounding_and_saturation(bits):
    limit = 1 << (bits - 1)
    fmt = PcmFormat(48000, 2, bits)
    samples = np.array([[-limit - 1, limit], [-0.6, 0.6], [-limit, limit - 1]])
    data = encode_pcm(samples, bits)
    expected = [-limit, limit - 1, -1, 1, -limit, limit - 1]
    assert data == b"".join(x.to_bytes(bits // 8, "little", signed=True) for x in expected)
    np.testing.assert_array_equal(decode_pcm(data, fmt).ravel(), expected)


@pytest.mark.parametrize("rate", [48000, 192000])
def test_filter_state_across_chunks_and_channels(rate):
    fmt = PcmFormat(rate, 2, 24)
    # Excite one channel only. Chunk boundaries must not reset filter history.
    dry = np.zeros((8192, 2))
    dry[0, 0] = 1_000_000
    data = encode_pcm(dry, 24)
    whole = EqProcessor(PRESET, fmt, initially_wet=True).process(data, True)
    chunks = EqProcessor(PRESET, fmt, initially_wet=True)
    split = 137 * 6
    assert chunks.process(data[:split], True) + chunks.process(data[split:], True) == whole
    assert np.any(decode_pcm(whole, fmt)[137:, 0] != 0)
    assert np.all(decode_pcm(whole, fmt)[:, 1] == 0)


async def test_live_toggle_returns_to_direct_bypass():
    pcm = FakePcm()
    fmt = PcmFormat(48000, 2, 24)
    chunk = encode_pcm(np.full((1440, 2), 1000000), 24)

    class StreamDecoder(FakeDecoder):
        def __init__(self):
            super().__init__()
            self.chunks = asyncio.Queue()
            self.written = asyncio.Queue()

        async def decode(self, url, *, skip_ms, on_format, on_pcm):
            await on_format(fmt)
            while True:
                data = await self.chunks.get()
                if data is None:
                    return
                await on_pcm(data)
                await self.written.put(True)

        async def cancel(self):
            await self.chunks.put(None)

    decoder = StreamDecoder()
    backend = AlsaAudioBackend(eq=PRESET, pcm_factory=lambda: pcm, decoder_factory=lambda: decoder)
    assert await backend.connect()

    async def send():
        await decoder.chunks.put(chunk)
        await asyncio.wait_for(decoder.written.get(), 2)
        return pcm.writes[-1]

    await decoder.chunks.put(chunk)
    await backend.play("url", _metadata())
    await decoder.written.get()
    assert pcm.writes[-1] is chunk

    assert await backend.set_loudness(True) is True
    on = await send()
    assert len(on) == len(chunk)
    assert on != chunk
    assert abs(decode_pcm(on, fmt)[0, 0] - 1000000) < 2000
    steady = await send()
    assert decode_pcm(steady, fmt)[-1, 0] == pytest.approx(
        1000000 * 10 ** (-1 / 20),
        abs=5,
    )

    assert await backend.set_loudness(False) is False
    off = await send()
    assert off != chunk
    assert off[960 * 6 :] == chunk[960 * 6 :]
    with patch.object(EqProcessor, "process", side_effect=AssertionError("DSP called in bypass")):
        assert await send() is chunk
    assert PRESET.enabled is False
    assert backend.telemetry().frames_submitted == 5 * 1440
    await backend.stop()


def test_crossfade_spans_chunks_and_reverses_without_a_jump():
    fmt = PcmFormat(48000, 1, 16)
    preset = EqConfig(False, -6.0, (ShelfConfig("low_shelf", 120, 0),))
    processor = EqProcessor(preset, fmt, initially_wet=False)
    data = encode_pcm(np.full((240, 1), 10000), 16)
    on = decode_pcm(processor.process(data, True), fmt).ravel()
    assert on[0] == pytest.approx(9995, abs=1)
    assert on[-1] == pytest.approx(8753, abs=1)
    off = decode_pcm(processor.process(data, False), fmt).ravel()
    assert off[0] - on[-1] == pytest.approx(5, abs=1)
    assert off[-1] == 10000
    assert processor.bypassed


async def test_startup_enabled_applies_preset_to_first_chunk():
    pcm = FakePcm()
    decoder = FakeDecoder()
    preset = replace(PRESET, enabled=True)
    backend = AlsaAudioBackend(eq=preset, pcm_factory=lambda: pcm, decoder_factory=lambda: decoder)
    assert await backend.connect()
    await backend.play("url", _metadata())
    original = b"\x01\x02\x03\x04\x05\x06" * 480
    expected = EqProcessor(preset, pcm.format, initially_wet=True).process(original, True)
    assert pcm.writes == [expected]
    assert expected != original
    await backend.stop()


async def test_speaker_api_reports_runtime_state_without_saving_yaml(tmp_path):
    from unittest.mock import MagicMock
    from aiohttp.test_utils import TestClient, TestServer

    from qobuz_proxy.app import QobuzProxy
    from qobuz_proxy.config import load_config
    from qobuz_proxy.backends.factory import BackendFactory
    from qobuz_proxy.speaker import Speaker
    from tests.webui.test_speaker_routes import make_app

    path = tmp_path / "config.yaml"
    original = """speakers:
  - name: Test
    backend: alsa
    eq:
      enabled: false
      preamp_db: -5
      filters:
        - type: low_shelf
          frequency_hz: 120
          gain_db: 4
        - type: high_shelf
          frequency_hz: 3500
          gain_db: 1
"""
    path.write_text(original)
    config = load_config(path)
    proxy = QobuzProxy(config)
    speaker = Speaker(config.speakers[0], MagicMock(), "test")
    with patch.object(AlsaAudioBackend, "connect", return_value=True):
        backend = await BackendFactory.create_from_config(speaker._build_component_config())
    speaker._backend = backend
    speaker._is_running = True
    proxy._speakers.append(speaker)

    app = make_app()
    app["get_speakers"] = proxy._speakers_for_api
    app["on_set_loudness"] = proxy._on_set_loudness
    async with TestClient(TestServer(app)) as client:
        for desired in (True, False):
            result = await client.put("/api/speakers/test/loudness", json={"enabled": desired})
            assert result.status == 200
            assert await result.json() == {"enabled": desired}
            status = await client.get("/api/status")
            assert (await status.json())["speakers"][0]["config"]["loudness_enabled"] is desired
            assert backend.loudness_enabled is desired
            assert path.read_text() == original
        assert config.speakers[0].eq.enabled is False
