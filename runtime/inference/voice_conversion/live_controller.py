"""Standalone live voice conversion: microphone, conversion, virtual microphone."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from runtime.inference.native_audio_bridge import NativeAudioBridge, NativeAudioCapture, NativeAudioCaptureConfig
from runtime.inference.native_audio_routing import NativeAudioRoutingStore
from runtime.inference.protocol import AudioBus, AudioFrame
from runtime.inference.voice_conversion.contract import VoiceConversionError, VoiceConversionErrorCode
from runtime.inference.voice_conversion.manager import VoiceConversionManager
from runtime.inference.voice_conversion.render import NativeOutput
from runtime.inference.voice_conversion.stream import VoiceConversionStream

logger = logging.getLogger(__name__)

_CAPTURE_RATE = 48000
_CAPTURE_CHUNK_MS = 20
# About three blocks. Older speech than this is dropped, because a late voice is worse than a gap.
_LIVE_CAPACITY_MS = 480


async def _nothing() -> None:
    return None


class LiveVoiceConversionController:
    """Runs without speech recognition, translation or text to speech.

    The microphone is only ever sent out unconverted when the user asks for it
    with ``set_bypass``. When conversion fails the output goes silent and the
    session reports why; it never falls back to another voice or model.
    """

    def __init__(
        self,
        *,
        manager: VoiceConversionManager,
        audio_bridge: NativeAudioBridge,
        routing_store: NativeAudioRoutingStore,
        conflict: Callable[[], str | None] = lambda: None,
        before_start: Callable[[], Awaitable[None]] = _nothing,
        after_stop: Callable[[], Awaitable[None]] = _nothing,
    ) -> None:
        self._manager = manager
        self._bridge = audio_bridge
        self._routing = routing_store
        self._conflict = conflict
        self._before_start = before_start
        self._after_stop = after_stop
        self._lock = asyncio.Lock()
        self._state = "stopped"
        self._output: str | None = None
        self._bypass = False
        self._error: VoiceConversionError | None = None
        self._capture: NativeAudioCapture | None = None
        self._stream: VoiceConversionStream | None = None
        self._render: NativeOutput | None = None
        self._task: asyncio.Task | None = None
        self._cleanup: asyncio.Task | None = None
        self._frames = 0

    @property
    def active(self) -> bool:
        return self._state in {"opening", "running", "closing"}

    async def start(self, output: str = "virtual_microphone") -> dict[str, Any]:
        if output not in {"virtual_microphone", "monitor"}:
            raise ValueError("output must be virtual_microphone or monitor")
        async with self._lock:
            if self.active:
                raise VoiceConversionError(VoiceConversionErrorCode.BUSY, "Live voice conversion is already running.")
            if reason := self._conflict():
                raise VoiceConversionError(VoiceConversionErrorCode.BUSY, reason)
            routing = await self._routing.payload()
            endpoint = self._output_endpoint(output, routing)
            self._state, self._output, self._bypass = "opening", output, False
            self._error, self._frames = None, 0
            try:
                await self._before_start()
                self._render = NativeOutput(self._bridge, endpoint)
                self._stream = await self._manager.open_stream(
                    sample_rate_hz=_CAPTURE_RATE,
                    sink=self._play_converted,
                    on_error=self._failed,
                    capacity_ms=_LIVE_CAPACITY_MS,
                )
                self._capture = await self._bridge.open_microphone_capture(NativeAudioCaptureConfig(
                    endpoint_id=routing["microphone_endpoint_id"],
                    sample_rate_hz=_CAPTURE_RATE,
                    channels=1,
                    chunk_duration_ms=_CAPTURE_CHUNK_MS,
                    queue_capacity=8,
                ))
                self._state = "running"
                self._task = asyncio.create_task(self._capture_loop(self._capture), name="voice-conversion-capture")
            except BaseException as exc:
                await self._close_parts()
                self._state = "failed"
                await self._after_stop()
                if not isinstance(exc, Exception):
                    raise
                self._error = exc if isinstance(exc, VoiceConversionError) else VoiceConversionError(
                    VoiceConversionErrorCode.DEVICE_FAILED, str(exc) or type(exc).__name__
                )
                raise self._error from exc
        return self.status_payload()

    @staticmethod
    def _output_endpoint(output: str, routing: dict[str, Any]) -> str:
        """Check the devices, and keep the converted sound out of the microphone that feeds it."""

        def refuse(message: str) -> VoiceConversionError:
            return VoiceConversionError(VoiceConversionErrorCode.DEVICE_FAILED, message)

        selection = routing.get("selection_status") or {}
        if not selection.get("microphone"):
            raise refuse("Choose your microphone in Runtime & Audio first.")
        microphone = routing["microphone_endpoint_id"]
        if microphone == routing.get("virtual_microphone_capture_endpoint_id"):
            raise refuse("Your microphone and the virtual microphone are the same device, so the voice would loop.")
        if output == "monitor":
            if not selection.get("monitor"):
                raise refuse("Choose your headphones in Runtime & Audio first.")
            if routing["monitor_render_endpoint_id"] == routing.get("virtual_microphone_render_endpoint_id"):
                raise refuse("The monitor output is the virtual microphone. Choose your headphones instead.")
            return routing["monitor_render_endpoint_id"]
        if not routing.get("virtual_microphone_ready"):
            raise refuse("Set up and confirm the virtual microphone in Runtime & Audio first.")
        return routing["virtual_microphone_render_endpoint_id"]

    async def _capture_loop(self, capture: NativeAudioCapture) -> None:
        try:
            async for frame in capture.frames():
                if self._state != "running":
                    return
                self._frames += 1
                if self._bypass:
                    await self._play(frame)
                else:
                    self._stream.push(frame)
            if self._state == "running":
                self._failed(VoiceConversionError(VoiceConversionErrorCode.DEVICE_FAILED, "The microphone stopped."))
        except asyncio.CancelledError:
            raise
        except VoiceConversionError as exc:
            self._failed(exc)
        except Exception as exc:
            self._failed(VoiceConversionError(VoiceConversionErrorCode.DEVICE_FAILED, str(exc) or type(exc).__name__))

    async def _play_converted(self, frame: AudioFrame) -> None:
        if not self._bypass:
            await self._play(frame)

    async def _play(self, frame: AudioFrame) -> None:
        if self._state == "running" and self._render is not None:
            await self._render.write(frame)

    def set_bypass(self, bypass: bool) -> dict[str, Any]:
        """Send the user's own voice, or go back to the converted one."""

        if self._state != "running" or self._stream is None:
            raise VoiceConversionError(VoiceConversionErrorCode.NOT_CONFIGURED, "Live voice conversion isn't running.")
        if bypass != self._bypass:
            self._bypass = bypass
            self._stream.interrupt()
        return self.status_payload()

    def _failed(self, error: VoiceConversionError) -> None:
        if self._state != "running":
            return
        logger.warning("Live voice conversion stopped: %s", error)
        self._error, self._state = error, "failed"
        self._cleanup = asyncio.create_task(self._finish(), name="voice-conversion-cleanup")

    async def _finish(self) -> None:
        async with self._lock:
            if self._state == "failed":
                await self._close_parts()
                await self._after_stop()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            if self._state == "running":
                self._state = "closing"
                await self._close_parts()
                self._state = "stopped"
                await self._after_stop()
        return self.status_payload()

    async def _close_parts(self) -> None:
        # Stop the microphone first, so nothing new enters while the rest closes.
        capture, self._capture = self._capture, None
        task, self._task = self._task, None
        stream, self._stream = self._stream, None
        render, self._render = self._render, None
        if capture is not None:
            await _quietly(capture.close())
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if stream is not None:
            await _quietly(stream.close())
        if render is not None:
            await _quietly(render.close())

    def status_payload(self) -> dict[str, Any]:
        stream = self._stream.status_payload() if self._stream else None
        latency = stream["added_latency_ms"] if stream else None
        selection = self._manager.selection
        return {
            "active": self.active,
            "state": self._state,
            "output": self._output,
            "bypass": self._bypass,
            "provider_id": selection.provider_id,
            "profile_id": selection.profile_id,
            "input_bus": AudioBus.PHYSICAL_MIC.value,
            "output_bus": (AudioBus.LOCAL_MONITOR if self._output == "monitor" else AudioBus.VIRTUAL_MIC).value,
            "capture_sample_rate_hz": _CAPTURE_RATE,
            "frames_captured": self._frames,
            "stream": stream,
            # The capture chunk and the conversion. The sound devices add their own buffers.
            "estimated_latency_ms": round(latency + _CAPTURE_CHUNK_MS, 1) if latency is not None else None,
            "error": self._error.to_dict() if self._error else None,
        }


async def _quietly(work: Awaitable[Any]) -> None:
    try:
        await work
    except Exception:
        logger.debug("Voice conversion cleanup failed", exc_info=True)
