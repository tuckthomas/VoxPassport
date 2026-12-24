"""Resampling, overlap alignment and reference preparation for voice conversion."""

from __future__ import annotations

import math
import wave
from functools import lru_cache
from pathlib import Path

import numpy as np

# A block is 160 ms, counted in 10 ms frames.
BLOCK_FRAMES = 16
_ZERO_CROSSINGS = 16


def clean(samples: np.ndarray) -> np.ndarray:
    return np.clip(np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0), -1.0, 1.0).astype(np.float32)


def decode_s16(data: bytes) -> np.ndarray:
    return np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0


def encode_s16(samples: np.ndarray) -> bytes:
    return np.clip(np.rint(clean(samples) * 32767.0), -32768, 32767).astype("<i2").tobytes()


@lru_cache(maxsize=16)
def _filters(step: int, phases: int) -> np.ndarray:
    """One windowed sinc filter for each position between two input samples."""

    cutoff = 0.95 * min(1.0, phases / step)
    half = math.ceil(_ZERO_CROSSINGS / cutoff)
    distance = (np.arange(half * 2) - half + 1)[None, :] - np.arange(phases)[:, None] / phases
    window = np.where(np.abs(distance) < half, 0.5 + 0.5 * np.cos(np.pi * distance / half), 0.0)
    filters = np.sinc(distance * cutoff) * window
    return (filters / filters.sum(axis=1, keepdims=True)).astype(np.float32)


def resample(samples: np.ndarray, source_rate: int, target_rate: int, start: int = 0, count: int | None = None) -> np.ndarray:
    """Return ``count`` samples at the new rate, from sample ``start`` at the new rate."""

    if count is None:
        count = len(samples) * target_rate // source_rate - start
    if source_rate == target_rate:
        result = np.zeros(count, dtype=np.float32)
        part = samples[start:start + count]
        result[:len(part)] = part
        return result
    divisor = math.gcd(source_rate, target_rate)
    step, phases = source_rate // divisor, target_rate // divisor
    filters = _filters(step, phases)
    half = filters.shape[1] // 2
    position = np.arange(start, start + count, dtype=np.int64) * step
    first = position // phases - half + 1
    last = int(first[-1]) + 2 * half if count else 0
    before = max(0, -int(first[0])) if count else 0
    padded = np.pad(samples, (before, max(0, last - len(samples))))
    windows = np.lib.stride_tricks.sliding_window_view(padded, 2 * half)
    return np.einsum("ij,ij->i", windows[first + before], filters[position % phases]).astype(np.float32)


class LiveWindow:
    """Let a model that converts whole clips follow live speech.

    Each 160 ms block is converted together with the speech before it, and only
    the newest part of the result is kept. Neighbouring results are lined up and
    blended to hide the seam.
    """

    # Quieter than this is room noise, which these models turn into murmurs.
    _QUIET, _SPEAKING = 0.001, 0.003

    def __init__(self, rate: int, context_blocks: int, guard_ms: int) -> None:
        if rate < 8000 or rate % 100:
            raise ValueError("live conversion needs a sample rate that is a multiple of 100 Hz")
        if context_blocks < 1 or guard_ms < 10:
            raise ValueError("live conversion needs at least one block of context and a 10 ms guard")
        self.rate = rate
        self.frame = rate // 100
        self.block = BLOCK_FRAMES * self.frame
        self.overlap = 2 * self.frame
        self.search = self.frame
        self.segment = self.search + self.block + self.overlap
        self._input = np.zeros((context_blocks + 1) * self.block, dtype=np.float32)
        self._start = len(self._input) - guard_ms * rate // 1000 - self.segment
        if self._start < self.frame:
            raise ValueError("live conversion needs more context for this guard")
        self._tail = np.zeros(self.overlap, dtype=np.float32)
        self._gains = np.zeros(self.segment // self.frame + 1, dtype=np.float32)

    @property
    def delay(self) -> int:
        """How many samples the output runs behind the input, not counting the block itself."""
        return len(self._input) - self._start - self.block

    def reset(self) -> None:
        self._input[:] = 0
        self._tail[:] = 0

    def push(self, block: np.ndarray) -> bool:
        """Add a block. Returns False when the part to play next is silent, so the model can rest."""

        self._input[:-self.block] = self._input[self.block:].copy()
        self._input[-self.block:] = clean(block)
        first = self._start - self.frame
        frames = self._input[first:first + (len(self._gains) + 1) * self.frame].reshape(-1, self.frame)
        power = np.square(frames, dtype=np.float64).sum(axis=1)
        level = np.sqrt((power[:-1] + power[1:]) / (2 * self.frame))
        self._gains = np.clip((level - self._QUIET) / (self._SPEAKING - self._QUIET), 0, 1).astype(np.float32)
        return bool(self._gains.any())

    def source(self, model_rate: int) -> np.ndarray:
        return resample(self._input, self.rate, model_rate)

    def take(self, result: np.ndarray | None, model_rate: int) -> np.ndarray:
        """Take the next 160 ms from the model's result. Without a result, the last sound fades out."""

        following = np.zeros(self.segment, dtype=np.float32)
        offset = 0
        if result is not None:
            if len(result) * self.rate < (self._start + self.segment) * model_rate:
                raise ValueError("the voice model returned too little audio")
            following = clean(resample(result, model_rate, self.rate, self._start, self.segment))
            edges = np.arange(len(self._gains)) * self.frame
            following *= np.interp(np.arange(self.segment), edges, self._gains).astype(np.float32)
            offset = self._align(following)
        output = following[offset:offset + self.block].copy()
        mix = np.arange(1, self.overlap + 1, dtype=np.float32) / (self.overlap + 1)
        output[:self.overlap] = output[:self.overlap] * mix + self._tail * (1 - mix)
        self._tail = following[offset + self.block:offset + self.block + self.overlap].copy()
        return output

    def _align(self, following: np.ndarray) -> int:
        """Where the new result best continues the sound that was already played."""

        heard = following[:self.search + self.overlap - 1]
        match = np.correlate(heard, self._tail, mode="valid")
        power = np.convolve(np.square(heard, dtype=np.float64), np.ones(self.overlap), mode="valid") + 1e-8
        score = match / np.sqrt(power)
        best = int(np.argmax(score))
        return best if score[best] > 0 else 0


def prepare_reference(source: Path, target: Path, *, rate: int, seconds: float) -> dict[str, float | int]:
    """Write the start of a saved voice as mono 16-bit speech at the model's rate."""

    with wave.open(str(source), "rb") as clip:
        source_rate, channels, width = clip.getframerate(), clip.getnchannels(), clip.getsampwidth()
        data = clip.readframes(min(clip.getnframes(), source_rate * 120))
    if width == 2:
        samples = decode_s16(data)
    elif width == 3:
        raw = np.frombuffer(data, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        samples = ((raw[:, 0] << 8 | raw[:, 1] << 16 | raw[:, 2] << 24) / 2147483648.0).astype(np.float32)
    elif width == 4:
        samples = (np.frombuffer(data, dtype="<i4") / 2147483648.0).astype(np.float32)
    else:
        raise ValueError("the saved voice must be 16, 24 or 32-bit PCM")
    if channels > 1:
        samples = samples[:len(samples) // channels * channels].reshape(-1, channels).mean(axis=1)

    # Skip the quiet start, so that a short reference holds speech.
    frame = max(1, source_rate // 100)
    levels = np.sqrt(np.square(samples[:len(samples) // frame * frame].reshape(-1, frame)).mean(axis=1))
    loud = np.flatnonzero(levels > 0.01)
    if len(loud) < 50:
        raise ValueError("the saved voice needs at least half a second of clear speech")
    first = max(0, int(loud[0]) - 5) * frame
    samples = samples[first:first + round(source_rate * seconds)]
    if len(samples) < source_rate:
        raise ValueError("the saved voice needs at least one second of speech")
    prepared = resample(samples, source_rate, rate)

    target.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(target), "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(rate)
        clip.writeframes(encode_s16(prepared))
    return {"sample_rate_hz": rate, "duration_seconds": round(len(prepared) / rate, 3)}


def read_prepared(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as clip:
        if clip.getnchannels() != 1 or clip.getsampwidth() != 2:
            raise ValueError("the prepared voice must be 16-bit mono PCM")
        return decode_s16(clip.readframes(clip.getnframes())), clip.getframerate()
