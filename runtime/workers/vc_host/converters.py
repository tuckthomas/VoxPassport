"""Live conversion streams built from a manifest's engine settings."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

import numpy as np

from runtime.workers.vc_host.dsp import BLOCK_FRAMES, LiveWindow, clean, read_prepared
from runtime.workers.vc_host.engine import Engine, EngineError, EngineModel, EngineRequest, EngineSession

_SILENCE = 0.001


class ConverterStream(ABC):
    """Changes 160 ms blocks of mono speech into the prepared voice."""

    def __init__(self, input_rate: int, output_rate: int, algorithmic_latency_ms: float) -> None:
        self.input_rate = input_rate
        self.output_rate = output_rate
        self.block = BLOCK_FRAMES * (input_rate // 100)
        self.algorithmic_latency_ms = algorithmic_latency_ms
        self._pending_output = 0
        self._played = 0

    @abstractmethod
    def _convert(self, block: np.ndarray) -> np.ndarray: ...

    @abstractmethod
    def reset(self) -> None:
        """Forget earlier speech, so nothing from it reaches the next sound."""

    @abstractmethod
    def close(self) -> None: ...

    def convert(self, block: np.ndarray) -> np.ndarray:
        if len(block) != self.block:
            raise ValueError(f"voice conversion expects blocks of {self.block} samples")
        self._pending_output += len(block) * self.output_rate // self.input_rate
        output = self._convert(clean(block))
        self._played += len(output)
        return output

    def flush(self, rest: np.ndarray) -> np.ndarray:
        """Convert a last, shorter block, return everything still inside the model, and start afresh."""

        if len(rest) > self.block:
            raise ValueError("the last block is too long")
        if not len(rest) and not self._pending_output:
            return np.zeros(0, dtype=np.float32)
        delay = round((self.algorithmic_latency_ms / 1000 - BLOCK_FRAMES / 100) * self.output_rate)
        wanted = self._pending_output + len(rest) * self.output_rate // self.input_rate + delay - self._played
        parts, count = [], 0
        block = np.zeros(self.block, dtype=np.float32)
        block[:len(rest)] = rest
        # A model that keeps its sound back gets a little more silence, and then we stop.
        for _attempt in range(6):
            part = self._convert(clean(block))
            parts.append(part)
            count += len(part)
            if count >= wanted:
                break
            block = np.zeros(self.block, dtype=np.float32)
        self.restart()
        return np.concatenate(parts)[:max(0, wanted)]

    def restart(self) -> None:
        self._pending_output = self._played = 0
        self.reset()

    def warm_up(self) -> None:
        """The first blocks compile shaders and allocate memory. Silence would skip the model, so use a quiet buzz."""

        buzz = (np.arange(self.block) % 320 / 320 - 0.5).astype(np.float32) * 0.2
        for _block in range(4):
            self._convert(buzz)
        self.restart()


class WindowedStream(ConverterStream):
    """Runs a model that converts whole clips on a moving window of live speech."""

    def __init__(self, session: EngineSession, request: EngineRequest, settings: dict[str, Any], input_rate: int) -> None:
        guard = int(settings["guard_ms"])
        self._window = LiveWindow(input_rate, int(settings["context_blocks"]), guard)
        super().__init__(input_rate, input_rate, (self._window.block + self._window.delay) * 1000 / input_rate)
        self._session, self._request = session, request
        self._model_rate = int(settings["model_sample_rate_hz"])

    def _convert(self, block: np.ndarray) -> np.ndarray:
        if not self._window.push(block):
            return self._window.take(None, self.input_rate)
        self._request.set_audio(self._window.source(self._model_rate), self._model_rate)
        result = self._session.run(self._request)
        if result is None or not 8000 <= result[1] <= 48000:
            raise EngineError("the voice model returned an unexpected audio format")
        return self._window.take(*result)

    def reset(self) -> None:
        self._window.reset()

    def close(self) -> None:
        self._request.close()


class StreamingStream(ConverterStream):
    """Runs a model that streams by itself."""

    # The engine keeps a copy of all the sound it made, so start a new stream in a pause.
    _RENEW_AFTER_SECONDS = 300

    def __init__(self, session: EngineSession, request: EngineRequest, settings: dict[str, Any], input_rate: int) -> None:
        rate = int(settings["model_sample_rate_hz"])
        super().__init__(input_rate, rate, 160 + float(settings["model_latency_ms"]))
        self._session, self._request = session, request
        self._position: int | None = None

    def _convert(self, block: np.ndarray) -> np.ndarray:
        if self._position is None or (
            self._position > self._RENEW_AFTER_SECONDS * self.input_rate and float(np.abs(block).max()) < _SILENCE
        ):
            self._session.start(self._request)
            self._position = 0
        parts = []
        for samples, rate in self._session.push(block, self.input_rate, self._position):
            if rate != self.output_rate:
                raise EngineError("the voice model returned an unexpected audio format")
            parts.append(samples)
        self._position += len(block)
        return clean(np.concatenate(parts)) if parts else np.zeros(0, dtype=np.float32)

    def reset(self) -> None:
        self._session.start(self._request)
        self._position = 0

    def close(self) -> None:
        self._request.close()
        self._session.close()


class ModelHost:
    """One loaded model and the streams that use it."""

    def __init__(self, library: Path, model: Path, settings: dict[str, Any], backends: list[str]) -> None:
        self._settings = settings
        self._backends = backends
        self._model = EngineModel(Engine(library), model, str(settings["family"]))
        self._shared: EngineSession | None = None
        self.backend: str | None = None

    def open(self, conditioning: Path, input_rate: int) -> ConverterStream:
        reference, rate = read_prepared(conditioning)
        errors: list[str] = []
        # Once a backend works, later streams stay on it.
        for backend in [self.backend] if self.backend else self._backends:
            try:
                stream = self._open(backend, reference, rate, input_rate)
                self.backend = backend
                return stream
            except EngineError as exc:
                errors.append(f"{backend}: {exc}")
        raise EngineError("the voice model could not start. " + " ".join(errors))

    def _open(self, backend: str, reference: np.ndarray, rate: int, input_rate: int) -> ConverterStream:
        streaming = self._settings["mode"] == "streaming"
        created = self._shared is None or streaming
        session = EngineSession(
            self._model,
            mode=str(self._settings["mode"]),
            backend=backend,
            threads=int(self._settings.get("threads", 4)),
            options=self._settings.get("session_options") or {},
        ) if created else self._shared
        request: EngineRequest | None = None
        try:
            request = EngineRequest(self._model.engine, reference, rate, self._settings.get("request_options") or {})
            stream = (StreamingStream if streaming else WindowedStream)(session, request, self._settings, input_rate)
            stream.warm_up()
        except Exception:
            if request is not None:
                request.close()
            if created:
                session.close()
            raise
        if not streaming:
            self._shared = session
        return stream

    def close(self) -> None:
        if self._shared is not None:
            self._shared.close()
            self._shared = None
        self._model.close()
