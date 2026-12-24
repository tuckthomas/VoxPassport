"""Provider adapter for models that run in a supervised local worker process."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from pathlib import Path
from typing import Any, TextIO

from runtime.inference.tts_plugins.runtime_profiles import RuntimeProfileCatalog
from runtime.inference.voice_conversion.catalog import VoiceConversionDescriptor
from runtime.inference.voice_conversion.contract import (
    PreparedVoice,
    VoiceConversionError,
    VoiceConversionErrorCode,
    VoiceConversionProvider,
    VoiceConversionSession,
    VoiceConversionStreamInfo,
)
from runtime.inference.voice_conversion.installer import VoiceConversionInstaller
from runtime.workers.vc_host.protocol import HEADER, PROTOCOL_VERSION, VcProtocolError, decode_body, encode_message, parse_header

logger = logging.getLogger(__name__)

_LOAD_TIMEOUT = 300.0
_CONVERT_TIMEOUT = 30.0


class LocalWorkerProvider(VoiceConversionProvider):
    """Owns one worker process, which holds one model."""

    def __init__(
        self,
        *,
        descriptor: VoiceConversionDescriptor,
        project_root: Path,
        installer: VoiceConversionInstaller,
        log_dir: Path,
        profile_catalog: RuntimeProfileCatalog | None = None,
        worker_module: str = "runtime.workers.vc_host.server",
    ) -> None:
        self._descriptor = descriptor
        self._project_root = Path(project_root)
        self._installer = installer
        self._log_path = Path(log_dir) / f"vc-worker-{descriptor.provider_id}.log"
        self._profiles = profile_catalog
        self._worker_module = worker_module
        self._process: asyncio.subprocess.Process | None = None
        self._log: TextIO | None = None
        self._lock = asyncio.Lock()
        self._requests: set[asyncio.Task] = set()

    @property
    def descriptor(self) -> VoiceConversionDescriptor:
        return self._descriptor

    def missing_requirements(self) -> list[str]:
        missing = []
        if self._installer.engine_library() is None:
            missing.append("the audio.cpp engine")
        if self._installer.model_path(self._descriptor) is None:
            missing.append(f"the {self._descriptor.display_name} model")
        if not self._interpreter().exists():
            missing.append(f"the {self._descriptor.runtime_profile!r} Python environment")
        return missing

    def _profile(self) -> Any:
        self._profiles = self._profiles or RuntimeProfileCatalog().load()
        return self._profiles.resolve(self._descriptor.runtime_profile)

    def _interpreter(self) -> Path:
        return self._profile().resolve_interpreter(self._project_root)

    async def load(self) -> None:
        if missing := self.missing_requirements():
            raise VoiceConversionError(
                VoiceConversionErrorCode.LOAD_FAILED, f"{self._descriptor.display_name} needs {' and '.join(missing)}."
            )
        await self.unload()
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = self._log_path.open("a", encoding="utf-8")
        environment = {**os.environ, **self._profile().resolved_environment(), "PYTHONUNBUFFERED": "1"}
        try:
            self._process = await asyncio.create_subprocess_exec(
                str(self._interpreter()), "-m", self._worker_module,
                cwd=str(self._project_root),
                env=environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=self._log,
            )
            hello, _ = await self.request({"op": "health"}, timeout=self._profile().startup_timeout_seconds)
            if hello.get("protocol") != PROTOCOL_VERSION:
                raise VcProtocolError(f"unsupported worker protocol {hello.get('protocol')!r}")
            forced = os.getenv("VOXPASSPORT_VC_BACKEND", "").strip().lower()
            await self.request({
                "op": "load",
                "library": str(self._installer.engine_library()),
                "model": str(self._installer.model_path(self._descriptor)),
                "engine": self._descriptor.engine,
                "backends": [forced] if forced else list(self._descriptor.devices),
            }, timeout=_LOAD_TIMEOUT)
        except asyncio.CancelledError:
            await self.unload()
            raise
        except Exception as exc:
            await self.unload()
            raise VoiceConversionError(
                VoiceConversionErrorCode.LOAD_FAILED, f"{self._descriptor.display_name} could not load: {exc}"
            ) from exc

    async def unload(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            if process.stdin is not None:
                process.stdin.close()
            try:
                # The worker frees the model when its pipe closes.
                await asyncio.wait_for(process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        log, self._log = self._log, None
        if log is not None:
            log.close()

    async def healthy(self) -> bool:
        try:
            reply, _ = await self.request({"op": "health"}, timeout=_CONVERT_TIMEOUT)
            return bool(reply.get("loaded"))
        except Exception:
            return False

    async def diagnostics(self) -> dict[str, Any]:
        base = {"process_id": self._process.pid if self._process else None, "log": self._log_path.name}
        try:
            reply, _ = await self.request({"op": "health"}, timeout=2.0)
        except Exception:
            return base
        return {**base, "execution": reply.get("backend"), "memory_bytes": reply.get("memory_bytes")}

    async def prepare_profile(self, reference: Path, output: Path) -> dict[str, Any]:
        reply, _ = await self.request({
            "op": "prepare",
            "reference": str(reference.resolve()),
            "output": str(output.resolve()),
            "sample_rate_hz": self._descriptor.voice_sample_rate_hz,
            "seconds": self._descriptor.voice_seconds,
        }, timeout=_LOAD_TIMEOUT)
        return {key: reply[key] for key in ("sample_rate_hz", "duration_seconds")}

    async def open_session(self, *, voice: PreparedVoice, sample_rate_hz: int) -> VoiceConversionSession:
        name = uuid.uuid4().hex
        reply, _ = await self.request({
            "op": "open", "stream": name, "conditioning": str(voice.path.resolve()), "sample_rate_hz": sample_rate_hz,
        }, timeout=_LOAD_TIMEOUT)
        return _WorkerSession(self, name, VoiceConversionStreamInfo(
            input_sample_rate_hz=sample_rate_hz,
            output_sample_rate_hz=int(reply["output_sample_rate_hz"]),
            block_samples=int(reply["block_samples"]),
            algorithmic_latency_ms=round(float(reply["algorithmic_latency_ms"]), 1),
            execution=str(reply["backend"]),
        ))

    async def request(
        self, message: dict[str, Any], payload: bytes = b"", *, timeout: float = _CONVERT_TIMEOUT
    ) -> tuple[dict[str, Any], bytes]:
        # Replies come in order, so a request that has started must finish even when its caller stops waiting.
        task = asyncio.create_task(self._exchange(message, payload, timeout))
        self._requests.add(task)
        task.add_done_callback(self._finished)
        return await asyncio.shield(task)

    def _finished(self, task: asyncio.Task) -> None:
        self._requests.discard(task)
        if not task.cancelled():
            task.exception()

    async def _exchange(self, message: dict[str, Any], payload: bytes, timeout: float) -> tuple[dict[str, Any], bytes]:
        async with self._lock:
            process = self._process
            if process is None or process.stdin is None or process.stdout is None:
                raise VoiceConversionError(VoiceConversionErrorCode.PROVIDER_CRASHED, "The voice model is not running.")
            try:
                async with asyncio.timeout(timeout):
                    process.stdin.write(encode_message(message, payload))
                    await process.stdin.drain()
                    json_bytes, payload_bytes = parse_header(await process.stdout.readexactly(HEADER.size))
                    reply = decode_body(await process.stdout.readexactly(json_bytes))
                    audio = await process.stdout.readexactly(payload_bytes)
            except (OSError, asyncio.IncompleteReadError, VcProtocolError, TimeoutError) as exc:
                # After a lost or late reply the pipe can't be trusted, so end the process.
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                reason = "took too long to answer" if isinstance(exc, TimeoutError) else "stopped unexpectedly"
                raise VoiceConversionError(
                    VoiceConversionErrorCode.PROVIDER_CRASHED,
                    f"{self._descriptor.display_name} {reason}. Details are in {self._log_path.name}.",
                ) from exc
        if not reply.get("ok"):
            raise VoiceConversionError(
                VoiceConversionErrorCode.CONVERSION_FAILED, str(reply.get("error") or "The voice model failed.")
            )
        return reply, audio


class _WorkerSession(VoiceConversionSession):
    def __init__(self, provider: LocalWorkerProvider, name: str, info: VoiceConversionStreamInfo) -> None:
        self._provider = provider
        self._name = name
        self._info = info

    @property
    def info(self) -> VoiceConversionStreamInfo:
        return self._info

    async def convert(self, block: bytes) -> bytes:
        _, audio = await self._provider.request({"op": "convert", "stream": self._name}, block)
        return audio

    async def flush(self, rest: bytes = b"") -> bytes:
        _, audio = await self._provider.request({"op": "flush", "stream": self._name}, rest)
        return audio

    async def reset(self) -> None:
        await self._provider.request({"op": "reset", "stream": self._name})

    async def close(self) -> None:
        await self._provider.request({"op": "close", "stream": self._name})
