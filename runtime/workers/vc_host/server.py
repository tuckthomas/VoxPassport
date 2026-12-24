"""Voice-conversion worker (`voxpassport.vc.v1`).

One worker owns one model. It answers messages from its owner in order and ends
when the owner closes the pipe, so no conversion process outlives the runtime.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any, BinaryIO

from runtime.workers.vc_host.converters import ConverterStream, ModelHost
from runtime.workers.vc_host.dsp import decode_s16, encode_s16, prepare_reference
from runtime.workers.vc_host.protocol import PROTOCOL_VERSION, encode_message, read_message


class VcWorker:
    def __init__(self, host_factory: Any = ModelHost) -> None:
        self._host_factory = host_factory
        self._host: Any | None = None
        self._streams: dict[str, ConverterStream] = {}

    def handle(self, message: dict[str, Any], payload: bytes) -> tuple[dict[str, Any], bytes]:
        operation = str(message.get("op") or "")
        handler = getattr(self, f"_op_{operation}", None) if operation.isalpha() else None
        if handler is None:
            raise ValueError(f"unknown voice-conversion operation {operation!r}")
        started = time.perf_counter()
        reply, audio = handler(message, payload)
        return {"ok": True, "process_ms": round((time.perf_counter() - started) * 1000, 3), **reply}, audio

    def _op_health(self, _message: dict[str, Any], _payload: bytes) -> tuple[dict[str, Any], bytes]:
        return {
            "protocol": PROTOCOL_VERSION,
            "loaded": self._host is not None,
            "backend": self._host.backend if self._host else None,
            "streams": len(self._streams),
            "memory_bytes": _memory_bytes(),
        }, b""

    def _op_prepare(self, message: dict[str, Any], _payload: bytes) -> tuple[dict[str, Any], bytes]:
        return prepare_reference(
            Path(message["reference"]),
            Path(message["output"]),
            rate=int(message["sample_rate_hz"]),
            seconds=float(message["seconds"]),
        ), b""

    def _op_load(self, message: dict[str, Any], _payload: bytes) -> tuple[dict[str, Any], bytes]:
        if self._host is not None:
            raise ValueError("a voice model is already loaded")
        self._host = self._host_factory(
            Path(message["library"]), Path(message["model"]), dict(message["engine"]), list(message["backends"])
        )
        return {}, b""

    def _op_open(self, message: dict[str, Any], _payload: bytes) -> tuple[dict[str, Any], bytes]:
        if self._host is None:
            raise ValueError("no voice model is loaded")
        name = str(message["stream"])
        if name in self._streams:
            raise ValueError("this conversion stream is already open")
        stream = self._host.open(Path(message["conditioning"]), int(message["sample_rate_hz"]))
        self._streams[name] = stream
        return {
            "block_samples": stream.block,
            "output_sample_rate_hz": stream.output_rate,
            "algorithmic_latency_ms": stream.algorithmic_latency_ms,
            "backend": self._host.backend,
        }, b""

    def _op_convert(self, message: dict[str, Any], payload: bytes) -> tuple[dict[str, Any], bytes]:
        return {}, encode_s16(self._stream(message).convert(decode_s16(payload)))

    def _op_flush(self, message: dict[str, Any], payload: bytes) -> tuple[dict[str, Any], bytes]:
        return {}, encode_s16(self._stream(message).flush(decode_s16(payload)))

    def _op_reset(self, message: dict[str, Any], _payload: bytes) -> tuple[dict[str, Any], bytes]:
        self._stream(message).restart()
        return {}, b""

    def _op_close(self, message: dict[str, Any], _payload: bytes) -> tuple[dict[str, Any], bytes]:
        stream = self._streams.pop(str(message["stream"]), None)
        if stream is not None:
            stream.close()
        return {}, b""

    def _stream(self, message: dict[str, Any]) -> ConverterStream:
        try:
            return self._streams[str(message["stream"])]
        except KeyError as exc:
            raise ValueError("this conversion stream is not open") from exc

    def shutdown(self) -> None:
        for stream in self._streams.values():
            stream.close()
        self._streams.clear()
        if self._host is not None:
            self._host.close()
            self._host = None


def serve(worker: VcWorker, source: BinaryIO, target: BinaryIO) -> None:
    try:
        while (received := read_message(source)) is not None:
            message, payload = received
            try:
                reply, audio = worker.handle(message, payload)
            except Exception as exc:
                print(f"{message.get('op')}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                reply, audio = {"ok": False, "error": str(exc) or type(exc).__name__}, b""
            target.write(encode_message(reply, audio))
            target.flush()
    finally:
        worker.shutdown()


def _memory_bytes() -> int | None:
    try:
        import psutil

        return int(psutil.Process().memory_info().rss)
    except Exception:
        return None


def main() -> None:
    # Native libraries may print to stdout. Keep the pipe for messages, and send prints to the log.
    pipe = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(pipe.fileno(), os.O_BINARY)
        msvcrt.setmode(0, os.O_BINARY)
    serve(VcWorker(), sys.stdin.buffer, pipe)


if __name__ == "__main__":
    main()
