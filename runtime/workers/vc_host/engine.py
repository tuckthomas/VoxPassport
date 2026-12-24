"""The part of audio.cpp's C interface (audiocpp.h, ABI 0.2) that voice conversion uses."""

from __future__ import annotations

import ctypes
from ctypes import POINTER, Structure, byref, c_char_p, c_float, c_int, c_int64, c_size_t, c_uint32, c_void_p
from pathlib import Path
from typing import Any, Iterable

import numpy as np

_NOT_AVAILABLE = 7


class EngineError(RuntimeError):
    pass


class _ModelConfig(Structure):
    _fields_ = [("family", c_char_p), ("config", c_char_p), ("weights", c_char_p), ("spec", c_char_p)]


class _BackendConfig(Structure):
    _fields_ = [("backend", c_char_p), ("device", c_int), ("threads", c_int)]


_FLOATS = POINTER(c_float)
_FUNCTIONS: dict[str, tuple[Any, list[Any]]] = {
    "abi_version": (c_uint32, []),
    "last_error": (c_char_p, []),
    "registry_create": (c_int, [c_void_p, POINTER(c_void_p)]),
    "registry_free": (None, [c_void_p]),
    "model_load": (c_int, [c_void_p, c_char_p, POINTER(_ModelConfig), c_void_p, POINTER(c_void_p)]),
    "model_free": (None, [c_void_p]),
    "options_create": (c_void_p, []),
    "options_set": (c_int, [c_void_p, c_char_p, c_char_p]),
    "options_free": (None, [c_void_p]),
    "session_create": (c_int, [c_void_p, c_char_p, c_char_p, POINTER(_BackendConfig), c_void_p, POINTER(c_void_p)]),
    "session_run": (c_int, [c_void_p, c_void_p, POINTER(c_void_p)]),
    "session_free": (None, [c_void_p]),
    "request_create": (c_void_p, []),
    "request_free": (None, [c_void_p]),
    "request_set_audio": (c_int, [c_void_p, _FLOATS, c_size_t, c_int, c_int]),
    "request_set_voice_audio": (c_int, [c_void_p, _FLOATS, c_size_t, c_int, c_int]),
    "request_set_option": (c_int, [c_void_p, c_char_p, c_char_p]),
    "result_audio": (c_int, [c_void_p, POINTER(_FLOATS), POINTER(c_size_t), POINTER(c_int), POINTER(c_int)]),
    "result_free": (None, [c_void_p]),
    "stream_start": (c_int, [c_void_p, c_void_p]),
    "stream_push": (c_int, [c_void_p, _FLOATS, c_size_t, c_int, c_int, c_int64, POINTER(c_void_p)]),
    "stream_next_event": (c_int, [c_void_p, POINTER(c_void_p)]),
    "event_as_result": (c_void_p, [c_void_p]),
    "event_free": (None, [c_void_p]),
}


class Engine:
    """One loaded audio.cpp library."""

    def __init__(self, library: Path) -> None:
        try:
            self._library = ctypes.CDLL(str(Path(library).resolve()))
            for name, (result, arguments) in _FUNCTIONS.items():
                function = getattr(self._library, f"audiocpp_{name}")
                function.restype, function.argtypes = result, arguments
        except (OSError, AttributeError) as exc:
            raise EngineError(f"the voice engine could not load: {exc}") from exc
        version = self.call("abi_version")
        if version >> 16 != 0 or (version >> 8 & 0xFF) < 2:
            raise EngineError("the voice engine version is not supported")

    def call(self, name: str, *arguments: Any) -> Any:
        return getattr(self._library, f"audiocpp_{name}")(*arguments)

    def check(self, name: str, *arguments: Any) -> None:
        if self.call(name, *arguments) != 0:
            raise EngineError((self.call("last_error") or b"the voice engine failed").decode("utf-8", "replace"))

    def audio(self, result: c_void_p) -> tuple[np.ndarray, int] | None:
        """Copy a result's audio, or return None when it has none."""

        if not result:
            return None
        samples, frames, rate, channels = _FLOATS(), c_size_t(), c_int(), c_int()
        status = self.call("result_audio", result, byref(samples), byref(frames), byref(rate), byref(channels))
        if status == _NOT_AVAILABLE or (status == 0 and frames.value == 0):
            return None
        if status != 0:
            raise EngineError((self.call("last_error") or b"the voice engine failed").decode("utf-8", "replace"))
        if channels.value != 1 or rate.value <= 0 or frames.value > rate.value * 20:
            raise EngineError("the voice engine returned an unexpected audio block")
        return np.ctypeslib.as_array(samples, shape=(frames.value,)).copy(), rate.value


class EngineModel:
    def __init__(self, engine: Engine, path: Path, family: str) -> None:
        self.engine = engine
        self._registry, self.handle = c_void_p(), c_void_p()
        try:
            engine.check("registry_create", None, byref(self._registry))
            config = _ModelConfig(family=family.encode(), spec=b"embedded")
            engine.check("model_load", self._registry, str(path).encode("utf-8"), byref(config), None, byref(self.handle))
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.handle:
            self.engine.call("model_free", self.handle)
            self.handle = c_void_p()
        if self._registry:
            self.engine.call("registry_free", self._registry)
            self._registry = c_void_p()


class EngineSession:
    def __init__(self, model: EngineModel, *, mode: str, backend: str, threads: int, options: dict[str, str]) -> None:
        self.engine = model.engine
        self.handle = c_void_p()
        settings = self.engine.call("options_create")
        try:
            for name, value in options.items():
                self.engine.check("options_set", settings, name.encode(), value.encode())
            compute = _BackendConfig(backend=backend.encode(), device=0, threads=threads)
            self.engine.check("session_create", model.handle, b"vc", mode.encode(), byref(compute), settings, byref(self.handle))
        finally:
            self.engine.call("options_free", settings)

    def run(self, request: "EngineRequest") -> tuple[np.ndarray, int] | None:
        result = c_void_p()
        self.engine.check("session_run", self.handle, request.handle, byref(result))
        try:
            return self.engine.audio(result)
        finally:
            self.engine.call("result_free", result)

    def start(self, request: "EngineRequest") -> None:
        self.engine.check("stream_start", self.handle, request.handle)

    def push(self, samples: np.ndarray, rate: int, position: int) -> Iterable[tuple[np.ndarray, int]]:
        event = c_void_p()
        self.engine.check("stream_push", self.handle, _pointer(samples), len(samples), rate, 1, position, byref(event))
        # A push can queue more audio than the event it returns.
        while event:
            try:
                audio = self.engine.audio(self.engine.call("event_as_result", event))
            finally:
                self.engine.call("event_free", event)
            if audio is not None:
                yield audio
            event = c_void_p()
            self.engine.check("stream_next_event", self.handle, byref(event))

    def close(self) -> None:
        if self.handle:
            self.engine.call("session_free", self.handle)
            self.handle = c_void_p()


class EngineRequest:
    def __init__(self, engine: Engine, reference: np.ndarray, rate: int, options: dict[str, str]) -> None:
        self.engine = engine
        self.handle = engine.call("request_create")
        if not self.handle:
            raise EngineError("the voice engine is out of memory")
        try:
            engine.check("request_set_voice_audio", self.handle, _pointer(reference), len(reference), rate, 1)
            for name, value in options.items():
                engine.check("request_set_option", self.handle, name.encode(), value.encode())
        except Exception:
            self.close()
            raise

    def set_audio(self, samples: np.ndarray, rate: int) -> None:
        self.engine.check("request_set_audio", self.handle, _pointer(samples), len(samples), rate, 1)

    def close(self) -> None:
        if self.handle:
            self.engine.call("request_free", self.handle)
            self.handle = None


def _pointer(samples: np.ndarray) -> Any:
    return np.ascontiguousarray(samples, dtype=np.float32).ctypes.data_as(_FLOATS)
