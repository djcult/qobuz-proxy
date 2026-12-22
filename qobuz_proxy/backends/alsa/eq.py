"""Optional Loudness DSP. Imported only when the preset is enabled."""

import math

import numpy as np
from scipy.signal import sosfilt

from qobuz_proxy.config import EqConfig, ShelfConfig

from .pcm import PcmFormat


def shelf_coefficients(shelf: ShelfConfig, sample_rate: int) -> list[float]:
    """Audio EQ Cookbook shelf biquad with configurable slope S."""
    a = 10 ** (shelf.gain_db / 40)
    omega = 2 * math.pi * shelf.frequency_hz / sample_rate
    cosine = math.cos(omega)
    sine = math.sin(omega)
    slope = shelf.slope
    alpha = sine / 2 * math.sqrt((a + 1 / a) * (1 / slope - 1) + 2)
    beta = 2 * math.sqrt(a) * alpha
    if shelf.type == "low_shelf":
        b0 = a * ((a + 1) - (a - 1) * cosine + beta)
        b1 = 2 * a * ((a - 1) - (a + 1) * cosine)
        b2 = a * ((a + 1) - (a - 1) * cosine - beta)
        a0 = (a + 1) + (a - 1) * cosine + beta
        a1 = -2 * ((a - 1) + (a + 1) * cosine)
        a2 = (a + 1) + (a - 1) * cosine - beta
    else:
        b0 = a * ((a + 1) + (a - 1) * cosine + beta)
        b1 = -2 * a * ((a - 1) + (a + 1) * cosine)
        b2 = a * ((a + 1) + (a - 1) * cosine - beta)
        a0 = (a + 1) - (a - 1) * cosine + beta
        a1 = 2 * ((a - 1) - (a + 1) * cosine)
        a2 = (a + 1) - (a - 1) * cosine - beta
    return [b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]


def decode_pcm(data: bytes, audio_format: PcmFormat) -> np.ndarray:
    """Decode signed little-endian interleaved PCM into float64 sample units."""
    bits = audio_format.bits_per_sample
    if bits == 24:
        packed = np.frombuffer(data, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        values = packed[:, 0] | (packed[:, 1] << 8) | (packed[:, 2] << 16)
        values = (values ^ 0x800000) - 0x800000
    else:
        values = np.frombuffer(data, dtype="<i2" if bits == 16 else "<i4")
    return values.astype(np.float64).reshape(-1, audio_format.channels)


def encode_pcm(samples: np.ndarray, bits: int) -> bytes:
    """Round and saturate to the original packed integer representation."""
    limit = 1 << (bits - 1)
    values = np.clip(np.rint(samples), -limit, limit - 1)
    if bits == 24:
        integers = values.astype(np.int32).ravel()
        packed = np.empty((integers.size, 3), dtype=np.uint8)
        packed[:, 0] = integers & 0xFF
        packed[:, 1] = (integers >> 8) & 0xFF
        packed[:, 2] = (integers >> 16) & 0xFF
        return packed.tobytes()
    return values.astype("<i2" if bits == 16 else "<i4").tobytes()


class EqProcessor:
    """One stream's shelf cascade and 20 ms dry/wet crossfade."""

    def __init__(self, config: EqConfig, audio_format: PcmFormat, *, initially_wet: bool):
        self._format = audio_format
        self._preamp = 10 ** (config.preamp_db / 20)
        self._sos = np.array(
            [shelf_coefficients(shelf, audio_format.sample_rate) for shelf in config.filters]
        )
        # sosfilt's axis is frames; keep two delays per section and channel.
        self._zi = np.zeros((len(self._sos), 2, audio_format.channels))
        self._fade_frames = max(1, audio_format.sample_rate // 50)
        self._wet_frames = self._fade_frames if initially_wet else 0

    @property
    def bypassed(self) -> bool:
        return self._wet_frames == 0

    def process(self, data: bytes, enabled: bool) -> bytes:
        frame_bytes = self._format.channels * (self._format.bits_per_sample // 8)
        frames = len(data) // frame_bytes
        # Once a fade completes, leave the remaining original bytes untouched.
        if not enabled:
            frames = min(frames, self._wet_frames)
        if not frames:
            return data
        byte_count = frames * frame_bytes
        dry = decode_pcm(data[:byte_count], self._format)
        wet, self._zi = sosfilt(self._sos, dry * self._preamp, axis=0, zi=self._zi)

        target = self._fade_frames if enabled else 0
        if self._wet_frames != target:
            direction = 1 if enabled else -1
            weights = np.clip(
                self._wet_frames + direction * np.arange(1, frames + 1),
                0,
                self._fade_frames,
            )
            self._wet_frames = int(weights[-1])
            wet = dry + (wet - dry) * (weights[:, None] / self._fade_frames)
        return encode_pcm(wet, self._format.bits_per_sample) + data[byte_count:]
