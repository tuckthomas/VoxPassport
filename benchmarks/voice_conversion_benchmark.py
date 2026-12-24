"""Measure voice-conversion providers on recorded speech.

    python benchmarks/voice_conversion_benchmark.py --install --speech speech.wav --voice reference.wav

Runs the same worker and block size as live conversion. Reports the conversion
stage only: the time per 160 ms block, the delay the method itself adds, and the
sum of both. Sound devices add their own buffers. The converted speech is saved
for listening, because no number here judges pronunciation or likeness.

A provider keeps up live when ``realtime_factor_p95`` stays below 1.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from runtime.inference.voice_conversion.catalog import VoiceConversionCatalog, create_provider
from runtime.inference.voice_conversion.installer import VoiceConversionInstaller
from runtime.inference.voice_conversion.profiles import VoiceConversionProfiles


def read_speech(path: Path) -> tuple[bytes, int]:
    with wave.open(str(path), "rb") as clip:
        if clip.getnchannels() != 1 or clip.getsampwidth() != 2:
            raise SystemExit(f"{path} must be 16-bit mono PCM.")
        return clip.readframes(clip.getnframes()), clip.getframerate()


def write_speech(path: Path, data: bytes, rate: int) -> None:
    with wave.open(str(path), "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(rate)
        clip.writeframes(data)


def gpu_memory_mb() -> int | None:
    """Memory in use on the first NVIDIA GPU, by every program."""

    tool = shutil.which("nvidia-smi")
    if tool is None:
        return None
    result = subprocess.run(
        [tool, "--query-gpu=memory.used", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10
    )
    return int(result.stdout.split()[0]) if result.returncode == 0 and result.stdout.split() else None


def loudness_match(first: bytes, first_rate: int, second: bytes, second_rate: int, delay_ms: float) -> float:
    """How well the pauses and stresses survive, as a correlation of loudness over time."""

    def curve(data: bytes, rate: int, skip: int) -> np.ndarray:
        samples = np.frombuffer(data, dtype="<i2").astype(np.float64)[skip:]
        step = rate // 50
        return np.sqrt(np.square(samples[:len(samples) // step * step].reshape(-1, step)).mean(axis=1))

    best = 0.0
    for shift_ms in range(-100, 101, 20):
        a = curve(first, first_rate, 0)
        b = curve(second, second_rate, max(0, round((delay_ms + shift_ms) * second_rate / 1000)))
        count = min(len(a), len(b))
        if count > 10 and a[:count].std() and b[:count].std():
            best = max(best, float(np.corrcoef(a[:count], b[:count])[0, 1]))
    return round(best, 3)


async def measure(provider_id: str, args: argparse.Namespace, installer: VoiceConversionInstaller) -> dict[str, Any]:
    descriptor = VoiceConversionCatalog().load().resolve(provider_id)
    if args.install:
        await installer.install(descriptor)
    speech, rate = read_speech(args.speech)
    before = gpu_memory_mb()
    with tempfile.TemporaryDirectory() as folder:
        profiles = VoiceConversionProfiles(Path(folder))
        (Path(folder) / "benchmark").mkdir()
        shutil.copyfile(args.voice, Path(folder) / "benchmark" / "reference.wav")
        provider = create_provider(descriptor, project_root=PROJECT_ROOT, installer=installer, log_dir=args.output)
        try:
            started = time.perf_counter()
            await provider.load()
            loaded = time.perf_counter()
            voice = await profiles.prepare("benchmark", descriptor, provider.prepare_profile)
            session = await provider.open_session(voice=voice, sample_rate_hz=rate)
            opened = time.perf_counter()
            size = session.info.block_samples * 2
            times, parts, first_sound_block = [], [], None
            for start in range(0, len(speech) - size + 1, size):
                block_started = time.perf_counter()
                audio = await session.convert(speech[start:start + size])
                times.append((time.perf_counter() - block_started) * 1000)
                if first_sound_block is None and np.abs(np.frombuffer(audio, dtype="<i2")).max(initial=0) > 300:
                    first_sound_block = len(times)
                parts.append(audio)
            parts.append(await session.flush(speech[len(speech) // size * size:]))
            during = gpu_memory_mb()
            diagnostics = await provider.diagnostics()
            info = session.info
            await session.close()
        finally:
            await provider.unload()
    result = b"".join(parts)
    write_speech(args.output / f"{provider_id}.wav", result, info.output_sample_rate_hz)
    typical, slow = (float(np.percentile(times, share)) for share in (50, 95))
    block_ms = info.block_samples * 1000 / info.input_sample_rate_hz
    added = info.algorithmic_latency_ms - block_ms
    samples = np.frombuffer(result, dtype="<i2") / 32768
    return {
        "provider_id": provider_id,
        "execution": info.execution,
        "machine": platform.processor() or platform.machine(),
        "input_sample_rate_hz": info.input_sample_rate_hz,
        "output_sample_rate_hz": info.output_sample_rate_hz,
        "speech_seconds": round(len(speech) / 2 / rate, 2),
        "converted_seconds": round(len(result) / 2 / info.output_sample_rate_hz, 2),
        "load_seconds": round(loaded - started, 2),
        "open_seconds": round(opened - loaded, 2),
        "block_ms": block_ms,
        "process_ms_p50": round(typical, 1),
        "process_ms_p95": round(slow, 1),
        "realtime_factor_p50": round(typical / block_ms, 3),
        "realtime_factor_p95": round(slow / block_ms, 3),
        "algorithmic_latency_ms": info.algorithmic_latency_ms,
        "stage_latency_ms": round(info.algorithmic_latency_ms + typical, 1),
        "first_sound_block": first_sound_block,
        "worker_memory_mb": round(diagnostics["memory_bytes"] / 2**20) if diagnostics.get("memory_bytes") else None,
        "gpu_memory_added_mb": during - before if before is not None and during is not None else None,
        "level": round(float(np.sqrt(np.square(samples).mean())), 4),
        "loudness_match": loudness_match(speech, rate, result, info.output_sample_rate_hz, added),
    }


async def run(args: argparse.Namespace) -> int:
    args.output.mkdir(parents=True, exist_ok=True)
    installer = VoiceConversionInstaller(args.store)
    results, failed = [], False
    for provider_id in args.providers:
        try:
            item = await measure(provider_id, args, installer)
        except Exception as exc:
            item, failed = {"provider_id": provider_id, "error": str(exc) or type(exc).__name__}, True
        else:
            if args.check and (item["level"] < 0.005 or item["loudness_match"] < 0.4):
                item["error"], failed = "The result does not follow the spoken sentence.", True
        results.append(item)
        print(json.dumps(item, indent=2), flush=True)
    (args.output / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--speech", type=Path, required=True, help="16-bit mono WAV file to convert")
    parser.add_argument("--voice", type=Path, required=True, help="WAV file with the wanted voice")
    parser.add_argument("--providers", nargs="+", default=["meanvc2"])
    parser.add_argument("--store", type=Path, default=PROJECT_ROOT / "models" / "voice-conversion")
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / "benchmarks" / "voice_conversion" / "results")
    parser.add_argument("--install", action="store_true", help="download what is missing first")
    parser.add_argument("--check", action="store_true", help="fail when the result does not follow the speech")
    sys.exit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
