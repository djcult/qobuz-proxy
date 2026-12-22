"""Configuration and factory wiring for the ALSA backend."""

from unittest.mock import patch

import pytest

from qobuz_proxy.backends.alsa import AlsaAudioBackend
from qobuz_proxy.backends.factory import BackendFactory
from qobuz_proxy.config import Config, ConfigError, dict_to_config, validate_config


def test_alsa_config_parses_exact_device_and_latency() -> None:
    config = dict_to_config(
        {"backend": {"type": "alsa", "alsa": {"device": "hw:Audiolab,0", "latency_us": 250000}}}
    )
    assert config.backend.alsa.device == "hw:Audiolab,0"
    assert config.backend.alsa.latency_us == 250000


@pytest.mark.parametrize("device", ["default", "plughw:1,0", "sysdefault"])
def test_alsa_config_rejects_conversion_devices(device: str) -> None:
    config = Config()
    config.backend.type = "alsa"
    config.backend.alsa.device = device
    with pytest.raises(ConfigError, match="explicit hw:"):
        validate_config(config)


async def test_factory_creates_configured_alsa_backend() -> None:
    config = Config()
    config.backend.type = "alsa"
    config.backend.alsa.device = "hw:Audiolab,0"
    with patch.object(AlsaAudioBackend, "connect", return_value=True):
        backend = await BackendFactory.create_from_config(config)
    assert isinstance(backend, AlsaAudioBackend)
    assert backend.get_info().device_id == "alsa-hw:Audiolab,0"


def test_loudness_preset_round_trip(tmp_path):
    from qobuz_proxy.config import load_config
    from qobuz_proxy.webui.config_writer import save_config

    path = tmp_path / "config.yaml"
    path.write_text("""
backend:
  type: alsa
  eq:
    enabled: false
    preamp_db: -5.0
    filters:
      - type: low_shelf
        frequency_hz: 120
        gain_db: 4.0
        slope: 0.75
      - type: high_shelf
        frequency_hz: 3500
        gain_db: 1.0
""")
    config = load_config(path)
    preset = config.backend.alsa.eq
    assert preset is not None
    assert preset.enabled is False
    assert preset.preamp_db == -5
    assert preset.filters[0].slope == 0.75
    assert preset.filters[1].slope == 0.5
    assert config.speakers[0].eq == preset
    save_config(config, path)
    assert load_config(path).speakers[0].eq == preset


@pytest.mark.parametrize(
    "eq, error",
    [
        (None, "mapping"),
        ({"enabled": "false"}, "enabled"),
        ({"preamp_db": float("nan")}, "preamp_db"),
        ({"filters": []}, "filters"),
        ({"filters": [{"type": "peak", "frequency_hz": 120, "gain_db": 4}]}, "type"),
        ({"filters": [{"type": "low_shelf", "frequency_hz": 24000, "gain_db": 4}]}, "frequency_hz"),
        ({"filters": [{"type": "high_shelf", "frequency_hz": 120, "gain_db": "4"}]}, "gain_db"),
    ],
)
def test_invalid_eq_config(eq, error):
    with pytest.raises(ConfigError, match=error):
        dict_to_config({"backend": {"type": "alsa", "eq": eq}})


@pytest.mark.parametrize("slope", [0, 0.001, -0.5, 1.01, True, "0.5", float("nan"), float("inf")])
def test_invalid_shelf_slope(slope):
    eq = {"filters": [{"type": "low_shelf", "frequency_hz": 120, "gain_db": 4, "slope": slope}]}
    with pytest.raises(ConfigError, match=r"filters\[0\]\.slope"):
        dict_to_config({"backend": {"type": "alsa", "eq": eq}})
