"""Optional conversion of text-to-speech sound in the modular pipeline."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace

from runtime.inference.protocol import AudioFrame, SampleFormat, TtsAudioChunk
from runtime.inference.voice_conversion.contract import VoiceConversionSession
from runtime.inference.voice_conversion.manager import VoiceConversionManager
from runtime.inference.voice_conversion.stream import mono_s16

logger = logging.getLogger(__name__)

SpeechConverter = Callable[[AsyncIterator[TtsAudioChunk]], AsyncIterator[TtsAudioChunk]]


class SynthesizedSpeechConverter:
    """Converts one sentence at a time, only while the user has this turned on.

    Pipelines never pass it speech that text to speech already cloned.
    """

    def __init__(self, manager: VoiceConversionManager) -> None:
        self._manager = manager
        self._lock = asyncio.Lock()
        self._session: VoiceConversionSession | None = None
        manager.before_change.append(self.close)

    async def convert(self, chunks: AsyncIterator[TtsAudioChunk]) -> AsyncIterator[TtsAudioChunk]:
        if not self._manager.selection.synthesized:
            async for chunk in chunks:
                yield chunk
            return
        async with self._lock:
            finished = False
            try:
                pending, last, sequence = bytearray(), None, 0
                async for chunk in chunks:
                    if not chunk.data:
                        continue
                    if last is not None and chunk.sample_rate_hz != last.sample_rate_hz:
                        raise ValueError("text to speech changed its sample rate within a sentence")
                    last = chunk
                    session = await self._open(chunk.sample_rate_hz)
                    pending += mono_s16(AudioFrame(
                        stream_id=chunk.utterance_id, sequence=chunk.sequence, monotonic_timestamp_ns=AudioFrame.now_ns(),
                        sample_rate_hz=chunk.sample_rate_hz, channels=1, sample_format=chunk.sample_format, data=chunk.data,
                    ))
                    size = session.info.block_samples * 2
                    while len(pending) >= size:
                        block = bytes(pending[:size])
                        del pending[:size]
                        if audio := await session.convert(block):
                            yield self._chunk(last, session, sequence, audio)
                            sequence += 1
                if last is not None:
                    yield self._chunk(last, self._session, sequence, await self._session.flush(bytes(pending)), final=True)
                finished = True
            finally:
                # After a failure or an interruption, the next sentence starts with a clean session.
                if not finished:
                    await self._close_session()

    async def _open(self, sample_rate_hz: int) -> VoiceConversionSession:
        if self._session is not None and self._session.info.input_sample_rate_hz != sample_rate_hz:
            await self._close_session()
        if self._session is None:
            self._session = await self._manager.open_session(sample_rate_hz)
        return self._session

    @staticmethod
    def _chunk(
        source: TtsAudioChunk, session: VoiceConversionSession, sequence: int, audio: bytes, final: bool = False
    ) -> TtsAudioChunk:
        return replace(
            source, sequence=sequence, sample_rate_hz=session.info.output_sample_rate_hz,
            sample_format=SampleFormat.PCM_S16LE, data=audio, is_final_chunk=final,
        )

    async def close(self) -> None:
        async with self._lock:
            await self._close_session()

    async def _close_session(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            try:
                await session.close()
            except Exception:
                logger.debug("Voice conversion session did not close cleanly", exc_info=True)
