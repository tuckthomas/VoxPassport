"""Native output that follows the format of the sound it receives."""

from __future__ import annotations

from runtime.inference.native_audio_bridge import NativeAudioBridge
from runtime.inference.native_audio_output import NativeAudioRender, NativeAudioRenderConfig
from runtime.inference.protocol import AudioFrame


class NativeOutput:
    def __init__(self, bridge: NativeAudioBridge, endpoint_id: str, *, queue_capacity: int = 16) -> None:
        self._bridge = bridge
        self._endpoint_id = endpoint_id
        self._queue_capacity = queue_capacity
        self._render: NativeAudioRender | None = None
        self._format: tuple[int, int] | None = None
        self._closings = 0

    async def write(self, frame: AudioFrame) -> None:
        """Play a frame. One that ``close`` overtakes is dropped, like the rest of the queue."""

        wanted = (frame.sample_rate_hz, frame.channels)
        if self._render is None or self._format != wanted:
            await self.close()
            closings = self._closings
            render = await NativeAudioRender.open(self._bridge, NativeAudioRenderConfig(
                endpoint_id=self._endpoint_id,
                sample_rate_hz=frame.sample_rate_hz,
                channels=frame.channels,
                queue_capacity=self._queue_capacity,
            ))
            if closings != self._closings:
                await render.close()
                return
            self._render, self._format = render, wanted
        render = self._render
        try:
            await render.write_frame(frame)
        except Exception:
            if self._render is render:
                raise

    async def close(self) -> None:
        """Stop playback and drop what is still queued. The next frame opens the output again."""

        self._closings += 1
        render, self._render, self._format = self._render, None, None
        if render is not None:
            await render.close()
