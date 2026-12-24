"""Provider-neutral voice-conversion contract.

Audio crosses this boundary as mono 16-bit PCM. A provider handles its own model
rates and preprocessing, and reports the format of the sound it returns.
"""

from __future__ import annotations

import enum
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from runtime.inference.voice_conversion.catalog import VoiceConversionDescriptor


class VoiceConversionErrorCode(str, enum.Enum):
    NOT_CONFIGURED = "voice_conversion_not_configured"
    BUSY = "voice_conversion_busy"
    LOAD_FAILED = "voice_conversion_provider_load_failed"
    PROFILE_FAILED = "voice_conversion_profile_failed"
    INCOMPATIBLE_AUDIO = "voice_conversion_incompatible_audio"
    DEVICE_FAILED = "voice_conversion_device_failed"
    PROVIDER_CRASHED = "voice_conversion_provider_crashed"
    CONVERSION_FAILED = "voice_conversion_failed"


class VoiceConversionError(RuntimeError):
    def __init__(self, code: VoiceConversionErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code.value, "message": str(self)}


@dataclass(frozen=True, slots=True)
class PreparedVoice:
    """A provider's own form of one saved voice."""

    profile_id: str
    path: Path
    fingerprint: str


@dataclass(frozen=True, slots=True)
class VoiceConversionStreamInfo:
    input_sample_rate_hz: int
    output_sample_rate_hz: int
    block_samples: int
    algorithmic_latency_ms: float
    execution: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class VoiceConversionSession(ABC):
    """One live stream of speech in one direction. Calls must not overlap."""

    @property
    @abstractmethod
    def info(self) -> VoiceConversionStreamInfo: ...

    @abstractmethod
    async def convert(self, block: bytes) -> bytes:
        """Convert exactly one block. The result can be empty while the model gathers context."""

    @abstractmethod
    async def flush(self, rest: bytes = b"") -> bytes:
        """End the current speech: convert a shorter last block and return all remaining sound."""

    @abstractmethod
    async def reset(self) -> None:
        """Forget the current speech without returning it, after an interruption."""

    @abstractmethod
    async def close(self) -> None: ...


class VoiceConversionProvider(ABC):
    """Lifecycle of one conversion model."""

    @property
    @abstractmethod
    def descriptor(self) -> VoiceConversionDescriptor: ...

    @abstractmethod
    def missing_requirements(self) -> list[str]:
        """What must be installed before this provider can load, in words for the user."""

    @abstractmethod
    async def load(self) -> None: ...

    @abstractmethod
    async def unload(self) -> None:
        """Release the model, its process and its memory. Safe to call twice."""

    @abstractmethod
    async def healthy(self) -> bool: ...

    @abstractmethod
    async def diagnostics(self) -> dict[str, Any]: ...

    @abstractmethod
    async def prepare_profile(self, reference: Path, output: Path) -> dict[str, Any]:
        """Derive this provider's form of a saved voice. Must not change ``reference``."""

    @abstractmethod
    async def open_session(self, *, voice: PreparedVoice, sample_rate_hz: int) -> VoiceConversionSession: ...
