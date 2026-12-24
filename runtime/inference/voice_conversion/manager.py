"""Selection, residency and streams of the active voice-conversion provider."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from runtime.inference.voice_conversion.catalog import VoiceConversionCatalog, VoiceConversionDescriptor
from runtime.inference.voice_conversion.contract import (
    VoiceConversionError,
    VoiceConversionErrorCode,
    VoiceConversionProvider,
    VoiceConversionSession,
)
from runtime.inference.voice_conversion.profiles import VoiceConversionProfiles
from runtime.inference.voice_conversion.stream import AudioSink, ErrorSink, VoiceConversionStream

logger = logging.getLogger(__name__)
STATE_SCHEMA_VERSION = 1
_CHECK_RATE = 48000

ProviderFactory = Callable[[VoiceConversionDescriptor], VoiceConversionProvider]


@dataclass(frozen=True, slots=True)
class VoiceConversionSelection:
    """What the user chose. Conversion of translated or synthesized speech is off until they turn it on."""

    provider_id: str | None = None
    profile_id: str | None = None
    translated_outbound: bool = False
    translated_inbound: bool = False
    synthesized: bool = False


class VoiceConversionManager:
    """Owns at most one loaded provider.

    Two conversion models are never resident together, because an 8 GB GPU may
    not hold both. A failed switch therefore loads the previous provider again.
    """

    def __init__(
        self,
        *,
        state_path: Path,
        profiles: VoiceConversionProfiles,
        provider_factory: ProviderFactory,
        catalog: VoiceConversionCatalog | None = None,
        keep_loaded: Callable[[], bool] = lambda: True,
    ) -> None:
        self.catalog = catalog or VoiceConversionCatalog().load()
        self.profiles = profiles
        self._state_path = Path(state_path)
        self._factory = provider_factory
        self._keep_loaded = keep_loaded
        self._selection = self._load_state()
        self._provider: VoiceConversionProvider | None = None
        self._streams: set[VoiceConversionStream] = set()
        self._sessions = 0
        self._lock = asyncio.Lock()
        self.last_error: VoiceConversionError | None = None
        # Work that holds a session between sentences, and can give it up before a change.
        self.before_change: list[Callable[[], Awaitable[None]]] = []

    @property
    def selection(self) -> VoiceConversionSelection:
        return self._selection

    @property
    def configured(self) -> bool:
        return bool(self._selection.provider_id and self._selection.profile_id)

    async def activate(self, provider_id: str, profile_id: str) -> None:
        """Validate, load, check with the chosen voice, and only then commit the choice."""

        await self._give_up_sessions()
        async with self._lock:
            self._require_idle()
            try:
                descriptor = self.catalog.resolve(provider_id)
            except ValueError as exc:
                raise VoiceConversionError(VoiceConversionErrorCode.NOT_CONFIGURED, str(exc)) from exc
            self.profiles.reference(profile_id)
            previous, reuse = self._provider, None
            if previous is not None and previous.descriptor.provider_id == provider_id and await previous.healthy():
                reuse = previous
            candidate = reuse or self._factory(descriptor)
            if missing := candidate.missing_requirements():
                raise VoiceConversionError(
                    VoiceConversionErrorCode.LOAD_FAILED, f"{descriptor.display_name} needs {' and '.join(missing)}."
                )
            committed = self._selection
            try:
                if reuse is None:
                    if previous is not None:
                        await previous.unload()
                    self._provider = None
                    await candidate.load()
                    if not await candidate.healthy():
                        raise VoiceConversionError(
                            VoiceConversionErrorCode.LOAD_FAILED, f"{descriptor.display_name} is not answering."
                        )
                voice = await self.profiles.prepare(profile_id, descriptor, candidate.prepare_profile)
                session = await candidate.open_session(voice=voice, sample_rate_hz=_CHECK_RATE)
                await session.close()
                self._selection = replace(committed, provider_id=provider_id, profile_id=profile_id)
                self._save_state()
                self._provider = candidate
                self.last_error = None
            except BaseException as exc:
                self._selection = committed
                if reuse is None:
                    await candidate.unload()
                    await self._restore(previous)
                if not isinstance(exc, Exception):
                    raise
                error = exc if isinstance(exc, VoiceConversionError) else VoiceConversionError(
                    VoiceConversionErrorCode.LOAD_FAILED, str(exc) or type(exc).__name__
                )
                self.last_error = error
                raise error from exc
            await self._release_if_unused()

    async def _restore(self, previous: VoiceConversionProvider | None) -> None:
        if previous is None:
            return
        try:
            await previous.load()
            self._provider = previous
        except Exception:
            # The choice stays saved. The next stream loads it again or reports why it can't.
            logger.exception("The previous voice conversion provider could not be loaded again")

    async def configure(self, **changes: bool) -> None:
        unknown = set(changes) - {"translated_outbound", "translated_inbound", "synthesized"}
        if unknown:
            raise ValueError(f"unknown voice-conversion settings: {', '.join(sorted(unknown))}")
        async with self._lock:
            if any(changes.values()) and not self.configured:
                raise VoiceConversionError(
                    VoiceConversionErrorCode.NOT_CONFIGURED, "Choose a voice conversion model and a saved voice first."
                )
            previous = self._selection
            self._selection = replace(previous, **{key: bool(value) for key, value in changes.items()})
            try:
                self._save_state()
            except OSError:
                self._selection = previous
                raise

    async def release(self) -> None:
        """Unload the model and keep the choice."""

        await self._give_up_sessions()
        async with self._lock:
            self._require_idle()
            await self._unload()

    async def close(self) -> None:
        await self._give_up_sessions()
        for stream in list(self._streams):
            await stream.close()
        async with self._lock:
            await self._unload()

    async def warm_up(self) -> None:
        """Load the model and prepare the voice, so that the next stream starts quickly."""

        session = await self.open_session(_CHECK_RATE)
        await session.close()

    async def release_if_unused(self) -> None:
        """Free the model on a PC that loads models only on demand."""

        async with self._lock:
            await self._release_if_unused()

    async def open_stream(
        self,
        *,
        sample_rate_hz: int,
        sink: AudioSink,
        on_error: ErrorSink,
        capacity_ms: int,
        idle_flush_ms: int | None = None,
    ) -> VoiceConversionStream:
        def failed(error: VoiceConversionError) -> None:
            self.last_error = error
            on_error(error)

        stream = VoiceConversionStream(
            open_session=self.open_session,
            sink=sink,
            on_error=failed,
            sample_rate_hz=sample_rate_hz,
            capacity_ms=capacity_ms,
            idle_flush_ms=idle_flush_ms,
            on_closed=self._stream_closed,
        )
        self._streams.add(stream)
        try:
            await stream.start()
        except BaseException as exc:
            self._streams.discard(stream)
            if isinstance(exc, VoiceConversionError):
                self.last_error = exc
            raise
        return stream

    async def open_session(self, sample_rate_hz: int) -> VoiceConversionSession:
        """Open one conversion session with the chosen provider and voice, loading the model if needed."""

        async with self._lock:
            if not self.configured:
                raise VoiceConversionError(
                    VoiceConversionErrorCode.NOT_CONFIGURED, "Choose a voice conversion model and a saved voice first."
                )
            try:
                descriptor = self.catalog.resolve(str(self._selection.provider_id))
            except ValueError as exc:
                raise VoiceConversionError(VoiceConversionErrorCode.NOT_CONFIGURED, str(exc)) from exc
            provider = self._provider
            if provider is None or not await provider.healthy():
                await self._unload()
                provider = self._factory(descriptor)
                await provider.load()
                self._provider = provider
            voice = await self.profiles.prepare(str(self._selection.profile_id), descriptor, provider.prepare_profile)
            session = await provider.open_session(voice=voice, sample_rate_hz=sample_rate_hz)
            self._sessions += 1
            return _CountedSession(session, self._session_closed)

    def _session_closed(self) -> None:
        self._sessions -= 1

    async def _stream_closed(self, stream: VoiceConversionStream) -> None:
        self._streams.discard(stream)
        await self.release_if_unused()

    async def _give_up_sessions(self) -> None:
        # Called without the lock, because a callback may wait for work that needs it.
        for callback in self.before_change:
            await callback()

    def _require_idle(self) -> None:
        if self._sessions or self._streams:
            raise VoiceConversionError(
                VoiceConversionErrorCode.BUSY, "Stop live voice conversion before changing its model or voice."
            )

    async def _release_if_unused(self) -> None:
        if not self._sessions and not self._streams and not self._keep_loaded():
            await self._unload()

    async def _unload(self) -> None:
        provider, self._provider = self._provider, None
        if provider is not None:
            await provider.unload()

    async def status_payload(self) -> dict[str, Any]:
        provider = self._provider
        return {
            "schema_version": 1,
            "selection": asdict(self._selection),
            "configured": self.configured,
            "loaded": provider is not None,
            "changing": self._lock.locked(),
            "open_streams": self._sessions,
            "voice_prepared": self._voice_prepared(),
            "diagnostics": await provider.diagnostics() if provider is not None and not self._lock.locked() else None,
            "error": self.last_error.to_dict() if self.last_error else None,
        }

    def _voice_prepared(self) -> bool:
        if not self.configured:
            return False
        try:
            descriptor = self.catalog.resolve(str(self._selection.provider_id))
            return self.profiles.prepared(str(self._selection.profile_id), descriptor) is not None
        except (ValueError, OSError, VoiceConversionError):
            return False

    def _load_state(self) -> VoiceConversionSelection:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if data.pop("schema_version") != STATE_SCHEMA_VERSION:
                return VoiceConversionSelection()
            return VoiceConversionSelection(**data)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return VoiceConversionSelection()

    def _save_state(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        staged = self._state_path.with_suffix(".json.tmp")
        staged.write_text(
            json.dumps({"schema_version": STATE_SCHEMA_VERSION, **asdict(self._selection)}, indent=2), encoding="utf-8"
        )
        os.replace(staged, self._state_path)


class _CountedSession(VoiceConversionSession):
    """Tells the manager when a session no longer needs the model."""

    def __init__(self, inner: VoiceConversionSession, on_closed: Callable[[], None]) -> None:
        self._inner = inner
        self._on_closed: Callable[[], None] | None = on_closed

    @property
    def info(self) -> Any:
        return self._inner.info

    async def convert(self, block: bytes) -> bytes:
        return await self._inner.convert(block)

    async def flush(self, rest: bytes = b"") -> bytes:
        return await self._inner.flush(rest)

    async def reset(self) -> None:
        await self._inner.reset()

    async def close(self) -> None:
        on_closed, self._on_closed = self._on_closed, None
        if on_closed is None:
            return
        try:
            await self._inner.close()
        finally:
            on_closed()
