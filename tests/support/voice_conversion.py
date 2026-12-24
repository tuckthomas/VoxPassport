"""Fakes for voice-conversion tests. The fake model turns every sample into its negative."""

from __future__ import annotations

import array
import asyncio
from pathlib import Path
from types import SimpleNamespace

from runtime.inference.protocol import AudioFrame, SampleFormat
from runtime.inference.voice_conversion.catalog import VoiceConversionCatalog
from runtime.inference.voice_conversion.contract import (
    VoiceConversionError,
    VoiceConversionErrorCode,
    VoiceConversionProvider,
    VoiceConversionSession,
    VoiceConversionStreamInfo,
)
from runtime.inference.voice_conversion.manager import VoiceConversionManager
from runtime.inference.voice_conversion.profiles import VoiceConversionProfiles


def pcm(value: int, samples: int) -> bytes:
    return array.array("h", [value] * samples).tobytes()


def values(data: bytes) -> list[int]:
    return array.array("h", data).tolist()


def frame(data: bytes, *, rate: int = 48000, channels: int = 1, fmt: SampleFormat = SampleFormat.PCM_S16LE) -> AudioFrame:
    return AudioFrame("test", 0, 0, rate, channels, fmt, data)


def crash() -> VoiceConversionError:
    return VoiceConversionError(VoiceConversionErrorCode.PROVIDER_CRASHED, "gone")


async def until(condition, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.001)


class FakeSession(VoiceConversionSession):
    def __init__(self, rate: int, *, failures: list[Exception | None] | None = None, gate: asyncio.Event | None = None) -> None:
        self._info = VoiceConversionStreamInfo(rate, rate, rate * 160 // 1000, 220.0, "fake")
        self.failures = failures if failures is not None else []
        self.gate = gate
        self.blocks: list[bytes] = []
        self.flushed: list[bytes] = []
        self.resets = 0
        self.closed = False

    @property
    def info(self):
        return self._info

    async def convert(self, block: bytes) -> bytes:
        assert not self.closed
        self.blocks.append(block)
        if self.gate is not None:
            await self.gate.wait()
        if self.failures and (failure := self.failures.pop(0)):
            raise failure
        return array.array("h", (-value for value in values(block))).tobytes()

    async def flush(self, rest: bytes = b"") -> bytes:
        self.flushed.append(rest)
        return array.array("h", (-value for value in values(rest))).tobytes()

    async def reset(self) -> None:
        self.resets += 1

    async def close(self) -> None:
        self.closed = True


class FakeProvider(VoiceConversionProvider):
    def __init__(self, descriptor, world: SimpleNamespace) -> None:
        self._descriptor = descriptor
        self.world = world
        self.loaded = False

    @property
    def descriptor(self):
        return self._descriptor

    def missing_requirements(self) -> list[str]:
        return self.world.missing.get(self._descriptor.provider_id, [])

    async def load(self) -> None:
        self.world.events.append(("load", self._descriptor.provider_id))
        if self._descriptor.provider_id in self.world.broken:
            raise RuntimeError("out of memory")
        self.loaded = True

    async def unload(self) -> None:
        if self.loaded:
            self.world.events.append(("unload", self._descriptor.provider_id))
        self.loaded = False

    async def healthy(self) -> bool:
        return self.loaded

    async def diagnostics(self) -> dict:
        return {"execution": "fake"}

    async def prepare_profile(self, reference: Path, output: Path) -> dict:
        self.world.events.append(("prepare", self._descriptor.provider_id))
        output.write_bytes(b"derived:" + reference.read_bytes())
        return {"duration_seconds": 1.0}

    async def open_session(self, *, voice, sample_rate_hz: int) -> VoiceConversionSession:
        assert self.loaded
        session = FakeSession(sample_rate_hz, failures=self.world.failures)
        session.voice = voice
        self.world.sessions.append(session)
        return session


def make_world(tmp_path: Path, *, keep_loaded: bool = True):
    """A manager with fake providers and two saved voices."""

    profiles_dir = tmp_path / "voice_profiles"
    for name in ("anna", "ben"):
        (profiles_dir / name).mkdir(parents=True)
        (profiles_dir / name / "reference.wav").write_bytes(name.encode())
    world = SimpleNamespace(
        events=[], broken=set(), missing={}, sessions=[], failures=[], profiles_dir=profiles_dir,
        state_path=tmp_path / "voice_conversion.json", catalog=VoiceConversionCatalog().load(), keep_loaded=keep_loaded,
    )

    def manager() -> VoiceConversionManager:
        return VoiceConversionManager(
            state_path=world.state_path,
            profiles=VoiceConversionProfiles(profiles_dir),
            provider_factory=lambda descriptor: FakeProvider(descriptor, world),
            catalog=world.catalog,
            keep_loaded=lambda: world.keep_loaded,
        )

    world.new_manager = manager
    world.manager = manager()
    return world
