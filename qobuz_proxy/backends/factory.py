"""
Backend factory and registry.

Provides factory methods to instantiate backends by type name.
"""

import logging
from importlib.util import find_spec
from typing import Optional

from qobuz_proxy.config import Config, EqConfig

from .base import AudioBackend
from .dlna import DLNABackend

logger = logging.getLogger(__name__)


class BackendNotFoundError(Exception):
    """Raised when requested backend type is not available."""

    pass


class BackendRegistry:
    """
    Registry of available backend types.

    Backends register themselves here with their type name.
    Factory uses this to instantiate backends.
    """

    _backends: dict[str, type[AudioBackend]] = {}

    @classmethod
    def register(cls, type_name: str, backend_class: type[AudioBackend]) -> None:
        """Register a backend class."""
        cls._backends[type_name] = backend_class
        logger.debug(f"Registered backend type: {type_name}")

    @classmethod
    def get(cls, type_name: str) -> Optional[type[AudioBackend]]:
        """Get backend class by type name."""
        if type_name == "local" and type_name not in cls._backends:
            try:
                from .local import LocalAudioBackend
            except ImportError:
                return None
            cls.register("local", LocalAudioBackend)
        return cls._backends.get(type_name)

    @classmethod
    def available_types(cls) -> list[str]:
        """Get list of registered backend type names."""
        available = list(cls._backends)
        if "local" not in available and find_spec("numpy") is not None:
            available.append("local")
        return available


class BackendFactory:
    """
    Factory for creating audio backend instances.

    Usage:
        backend = await BackendFactory.create_from_config(config)
    """

    @classmethod
    async def create_from_config(cls, config: Config) -> AudioBackend:
        """Create a backend based on configuration."""
        backend_type = config.backend.type

        # Check if type is available
        backend_class = BackendRegistry.get(backend_type)
        if not backend_class:
            available = BackendRegistry.available_types()
            raise BackendNotFoundError(
                f"Backend type '{backend_type}' not available. Available types: {available}"
            )

        # Dispatch to type-specific factory method
        if backend_type == "dlna":
            description_url = config.backend.dlna.description_url or None
            if not description_url:
                description_url = await cls._discover_description_url(
                    config.backend.dlna.ip, config.backend.dlna.port or 1400
                )
            return await cls.create_dlna(
                ip=config.backend.dlna.ip,
                port=config.backend.dlna.port or 1400,
                description_url=description_url,
            )
        elif backend_type == "local":
            return await cls.create_local(
                device=config.backend.local.device,
                buffer_size=config.backend.local.buffer_size,
            )
        elif backend_type == "alsa":
            return await cls.create_alsa(
                device=config.backend.alsa.device,
                latency_us=config.backend.alsa.latency_us,
                eq=config.backend.alsa.eq,
            )
        else:
            # Generic instantiation for registered backends
            return backend_class(name=f"{backend_type} Backend")

    @classmethod
    async def create_dlna(
        cls,
        ip: str,
        port: int = 1400,
        fixed_volume: bool = False,
        name: Optional[str] = None,
        description_url: Optional[str] = None,
    ) -> AudioBackend:
        """
        Create a DLNA backend.

        Args:
            ip: DLNA device IP address
            port: DLNA device port (default 1400 for Sonos)
            fixed_volume: If True, ignore volume commands
            name: Display name (auto-detected if not provided)
            description_url: Full URL to UPnP device description XML

        Returns:
            Connected DLNABackend instance

        Raises:
            BackendNotFoundError: If connection fails
        """
        backend = DLNABackend(
            ip=ip,
            port=port,
            fixed_volume=fixed_volume,
            name=name,
            description_url=description_url,
        )
        if await backend.connect():
            return backend
        raise BackendNotFoundError(f"Failed to connect to DLNA device at {ip}:{port}")

    @classmethod
    async def _discover_description_url(cls, target_ip: str, target_port: int) -> Optional[str]:
        """Run SSDP discovery and find the description URL for a device by IP.

        Uses a short timeout since we only need to match a specific device.

        Returns:
            SSDP LOCATION URL if found, None otherwise.
        """
        from qobuz_proxy.backends.dlna.discovery import DLNADiscovery

        try:
            discovery = DLNADiscovery()
            devices = await discovery.discover(timeout=3.0)
            for device in devices:
                if device.ip == target_ip and device.location:
                    logger.info(
                        f"Auto-discovered description URL for {target_ip}: {device.location}"
                    )
                    return device.location
            logger.debug(f"SSDP discovery did not find device at {target_ip}")
        except Exception as e:
            logger.debug(f"SSDP discovery failed: {e}")
        return None

    @classmethod
    async def create_local(
        cls,
        device: str = "default",
        buffer_size: int = 2048,
        name: Optional[str] = None,
    ) -> AudioBackend:
        """Create a local audio backend."""
        # Lazy import to avoid requiring sounddevice for DLNA users
        from qobuz_proxy.backends.local import LocalAudioBackend

        backend = LocalAudioBackend(
            device=device,
            buffer_size=buffer_size,
            name=name or "Local Audio",
        )
        if await backend.connect():
            return backend
        raise BackendNotFoundError("Failed to initialize local audio backend")

    @classmethod
    async def create_alsa(
        cls,
        device: str = "hw:0,0",
        latency_us: int = 500_000,
        name: Optional[str] = None,
        *,
        eq: EqConfig | None = None,
    ) -> AudioBackend:
        """Create a direct ALSA hardware backend."""
        from qobuz_proxy.backends.alsa import AlsaAudioBackend

        backend = AlsaAudioBackend(
            device=device, latency_us=latency_us, name=name or "ALSA Audio", eq=eq
        )
        if await backend.connect():
            return backend
        raise BackendNotFoundError(f"Failed to initialize ALSA device {device}")

    @classmethod
    def list_available_backends(cls) -> list[str]:
        """List available backend types."""
        return BackendRegistry.available_types()


# Register backends
BackendRegistry.register("dlna", DLNABackend)

try:
    from qobuz_proxy.backends.alsa import AlsaAudioBackend

    BackendRegistry.register("alsa", AlsaAudioBackend)
except (ImportError, OSError):
    pass
