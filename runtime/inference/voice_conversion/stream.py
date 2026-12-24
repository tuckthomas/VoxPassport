"""Bounded live audio stream around one voice-conversion session."""

from __future__ import annotations

import array
import asyncio
import logging
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from runtime.inference.protocol import AudioFrame, SampleFormat
from runtime.inference.voice_conversion.contract import (
    VoiceConversionError,
    VoiceConversionErrorCode,
    VoiceConversionSession,
)

logger = logging.getLogger(__name__)

OpenSession = Callable[[int], Awaitable[VoiceConversionSession]]
AudioSink = Callable[[AudioFrame], Awaitable[None]]
ErrorSink = Callable[[VoiceConversionError], None]


def mono_s16(frame: AudioFrame) -> bytes:
    """The frame's sound as mono 16-bit PCM."""

    if frame.channels < 1 or frame.sample_format not in (SampleFormat.PCM_S16LE, SampleFormat.PCM_F32LE):
        raise VoiceConversionError(VoiceConversionErrorCode.INCOMPATIBLE_AUDIO, "Unsupported audio format.")
    is_float = frame.sample_format is SampleFormat.PCM_F32LE
    if len(frame.data) % ((4 if is_float else 2) * frame.channels):
        raise VoiceConversionError(VoiceConversionErrorCode.INCOMPATIBLE_AUDIO, "An audio block was cut short.")
    if not is_float and frame.channels == 1:
        return frame.data
    samples = array.array("f" if is_float else "h", frame.data)
    if sys.byteorder == "big":
        samples.byteswap()
    channels = frame.channels
    scale = (32767.0 if is_float else 1.0) / channels
    mixed = array.array("h", (
        max(-32768, min(32767, round(sum(samples[index:index + channels]) * scale)))
        for index in range(0, len(samples), channels)
    ))
    if sys.byteorder == "big":
        mixed.byteswap()
    return mixed.tobytes()


class VoiceConversionStream:
    """Converts pushed audio in the background and hands the result to a sink.

    The queue is bounded. When conversion falls behind, the oldest speech is
    dropped so that delay cannot grow. A provider that crashes before any sound
    came out is reopened once. After sound came out nothing is replayed: the
    stream fails and reports it.
    """

    def __init__(
        self,
        *,
        open_session: OpenSession,
        sink: AudioSink,
        on_error: ErrorSink,
        sample_rate_hz: int,
        capacity_ms: int,
        idle_flush_ms: int | None = None,
        on_closed: Callable[["VoiceConversionStream"], Awaitable[None]] | None = None,
    ) -> None:
        self._open_session = open_session
        self._sink = sink
        self._on_error = on_error
        self._on_closed = on_closed
        self.sample_rate_hz = sample_rate_hz
        self._capacity_ms = capacity_ms
        self._idle_flush = idle_flush_ms / 1000 if idle_flush_ms else None
        self._session: VoiceConversionSession | None = None
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._partial = bytearray()
        self._queue: deque[tuple[bytes, float]] = deque()
        self._epoch = 0
        self._reset_needed = False
        self._speech_open = False
        self._retried = False
        self._sequence = 0
        self._play_until = 0.0
        self._last_drop: float | None = None
        self._closed = False
        self.error: VoiceConversionError | None = None
        self.blocks_converted = self.dropped_blocks = self.underruns = self.interruptions = 0
        self._timings: deque[tuple[float, float]] = deque(maxlen=200)

    async def start(self) -> None:
        self._session = await self._open_session(self.sample_rate_hz)
        self._task = asyncio.create_task(self._run(), name="voice-conversion-stream")

    @property
    def _block_bytes(self) -> int:
        assert self._session is not None
        return self._session.info.block_samples * 2

    @property
    def _block_ms(self) -> float:
        return self._block_bytes / 2 * 1000 / self.sample_rate_hz

    def push(self, frame: AudioFrame) -> None:
        """Queue audio without waiting."""

        if self._closed or self.error or self._session is None:
            return
        if frame.sample_rate_hz != self.sample_rate_hz:
            raise VoiceConversionError(
                VoiceConversionErrorCode.INCOMPATIBLE_AUDIO,
                f"Voice conversion was opened for {self.sample_rate_hz} Hz, but received {frame.sample_rate_hz} Hz.",
            )
        self._partial += mono_s16(frame)
        size, now = self._block_bytes, time.monotonic()
        while len(self._partial) >= size:
            self._queue.append((bytes(self._partial[:size]), now))
            del self._partial[:size]
        while len(self._queue) > max(1, int(self._capacity_ms / self._block_ms)):
            self._queue.popleft()
            self.dropped_blocks += 1
            self._last_drop = now
        self._wake.set()

    def interrupt(self) -> None:
        """Drop everything that has not been played, including a block being converted now."""

        self._epoch += 1
        self.interruptions += 1
        self._partial.clear()
        self._queue.clear()
        self._reset_needed = True
        self._speech_open = False
        self._play_until = 0.0
        self._wake.set()

    async def _run(self) -> None:
        try:
            while True:
                if self._reset_needed:
                    self._reset_needed = False
                    await self._session.reset()
                if self._queue:
                    block, queued = self._queue.popleft()
                    self._speech_open = True
                    await self._convert(block, queued)
                    continue
                self._wake.clear()
                waiting = self._idle_flush if self._idle_flush and (self._speech_open or self._partial) else None
                try:
                    await asyncio.wait_for(self._wake.wait(), waiting)
                except asyncio.TimeoutError:
                    await self._flush()
        except asyncio.CancelledError:
            raise
        except VoiceConversionError as exc:
            self._fail(exc)
        except Exception as exc:
            logger.exception("Voice conversion output failed")
            self._fail(VoiceConversionError(VoiceConversionErrorCode.DEVICE_FAILED, str(exc) or type(exc).__name__))

    async def _convert(self, block: bytes, queued: float) -> None:
        epoch, started = self._epoch, time.monotonic()
        try:
            audio = await self._session.convert(block)
        except VoiceConversionError as exc:
            if exc.code is not VoiceConversionErrorCode.PROVIDER_CRASHED or self._sequence or self._retried:
                raise
            self._retried = True
            logger.warning("Voice conversion stopped before any sound; opening it once more")
            await self._close_session()
            self._session = await self._open_session(self.sample_rate_hz)
            audio = await self._session.convert(block)
        finished = time.monotonic()
        self._timings.append(((started - queued) * 1000, (finished - started) * 1000))
        self.blocks_converted += 1
        if epoch == self._epoch:
            await self._emit(audio)

    async def _flush(self) -> None:
        rest = bytes(self._partial)
        self._partial.clear()
        self._speech_open = False
        epoch = self._epoch
        audio = await self._session.flush(rest)
        if epoch == self._epoch:
            await self._emit(audio)
        # The pause that follows is not an underrun.
        self._play_until = 0.0

    async def _emit(self, audio: bytes) -> None:
        if not audio:
            return
        now, rate = time.monotonic(), self._session.info.output_sample_rate_hz
        if self._play_until and now > self._play_until:
            self.underruns += 1
        self._play_until = max(now, self._play_until) + len(audio) / 2 / rate
        frame = AudioFrame(
            stream_id="voice-conversion",
            sequence=self._sequence,
            monotonic_timestamp_ns=AudioFrame.now_ns(),
            sample_rate_hz=rate,
            channels=1,
            sample_format=SampleFormat.PCM_S16LE,
            data=audio,
        )
        self._sequence += 1
        await self._sink(frame)

    def _fail(self, error: VoiceConversionError) -> None:
        self.error = error
        self._partial.clear()
        self._queue.clear()
        self._on_error(error)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._task is not None and self._task is not asyncio.current_task():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._close_session()
        if self._on_closed is not None:
            await self._on_closed(self)

    async def _close_session(self) -> None:
        session = self._session
        if session is not None:
            try:
                await session.close()
            except Exception:
                logger.debug("Voice conversion session did not close cleanly", exc_info=True)

    def status_payload(self) -> dict[str, Any]:
        info = self._session.info if self._session else None
        queue_ms = sorted(item[0] for item in self._timings)
        process_ms = sorted(item[1] for item in self._timings)
        typical = _percentile(process_ms, 0.5)
        behind = self._last_drop is not None and time.monotonic() - self._last_drop < 5
        return {
            "state": "failed" if self.error else "closed" if self._closed else "behind" if behind else "running",
            "error": self.error.to_dict() if self.error else None,
            "audio": info.to_dict() if info else None,
            "queued_blocks": len(self._queue),
            "blocks_converted": self.blocks_converted,
            "dropped_blocks": self.dropped_blocks,
            "underruns": self.underruns,
            "interruptions": self.interruptions,
            "block_ms": self._block_ms if info else None,
            "queue_ms_p50": _percentile(queue_ms, 0.5),
            "process_ms_p50": typical,
            "process_ms_p95": _percentile(process_ms, 0.95),
            "realtime_factor": round(typical / self._block_ms, 3) if info and typical is not None else None,
            "added_latency_ms": round(info.algorithmic_latency_ms + typical + _percentile(queue_ms, 0.5), 1)
            if info and typical is not None else None,
        }


def _percentile(values: list[float], share: float) -> float | None:
    return round(values[min(len(values) - 1, int(len(values) * share))], 2) if values else None
