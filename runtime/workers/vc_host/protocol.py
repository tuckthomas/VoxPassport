"""Message framing between the runtime and a voice-conversion worker.

The worker talks over its own stdin/stdout pipes, so no local port is opened and
the process ends when its owner does. Every message is a JSON object with an
optional PCM payload. Uses only the standard library, because both sides import it.
"""

from __future__ import annotations

import json
import struct
from typing import Any, BinaryIO

PROTOCOL_VERSION = "voxpassport.vc.v1"
MAGIC = b"VPC1"
HEADER = struct.Struct("<4sII")
MAX_JSON_BYTES = 64 * 1024
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024


class VcProtocolError(RuntimeError):
    pass


def encode_message(message: dict[str, Any], payload: bytes = b"") -> bytes:
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_JSON_BYTES or len(payload) > MAX_PAYLOAD_BYTES:
        raise VcProtocolError("voice-conversion message is too large")
    return HEADER.pack(MAGIC, len(body), len(payload)) + body + payload


def parse_header(header: bytes) -> tuple[int, int]:
    if len(header) != HEADER.size:
        raise VcProtocolError("voice-conversion message header is incomplete")
    magic, json_bytes, payload_bytes = HEADER.unpack(header)
    if magic != MAGIC:
        raise VcProtocolError("voice-conversion message has an unexpected marker")
    if json_bytes > MAX_JSON_BYTES or payload_bytes > MAX_PAYLOAD_BYTES:
        raise VcProtocolError("voice-conversion message is too large")
    return json_bytes, payload_bytes


def decode_body(body: bytes) -> dict[str, Any]:
    try:
        message = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise VcProtocolError("voice-conversion message is not valid JSON") from exc
    if not isinstance(message, dict):
        raise VcProtocolError("voice-conversion message must be an object")
    return message


def read_message(stream: BinaryIO) -> tuple[dict[str, Any], bytes] | None:
    """Read one message, or return None when the other side closed the pipe."""

    header = _read_exactly(stream, HEADER.size)
    if header is None:
        return None
    json_bytes, payload_bytes = parse_header(header)
    body = _read_exactly(stream, json_bytes)
    payload = _read_exactly(stream, payload_bytes) if payload_bytes else b""
    if body is None or payload is None:
        raise VcProtocolError("voice-conversion message was cut short")
    return decode_body(body), payload


def _read_exactly(stream: BinaryIO, count: int) -> bytes | None:
    parts: list[bytes] = []
    remaining = count
    while remaining:
        part = stream.read(remaining)
        if not part:
            if parts:
                raise VcProtocolError("voice-conversion message was cut short")
            return None
        parts.append(part)
        remaining -= len(part)
    return b"".join(parts)
