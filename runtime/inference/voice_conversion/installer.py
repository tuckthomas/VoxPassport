"""Verified downloads for the local voice-conversion engine and models."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from runtime.inference.voice_conversion.catalog import DEFAULT_MANIFEST_DIR, DownloadFile, VoiceConversionDescriptor
from runtime.inference.voice_conversion.contract import VoiceConversionError, VoiceConversionErrorCode

logger = logging.getLogger(__name__)
_CHUNK = 1024 * 1024


@dataclass(slots=True)
class InstallProgress:
    phase: str
    received_bytes: int = 0
    total_bytes: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        percent = 100 * self.received_bytes / self.total_bytes if self.total_bytes else 0
        return {
            "phase": self.phase, "received_bytes": self.received_bytes, "total_bytes": self.total_bytes,
            "percent": round(percent, 1), "error": self.error,
        }


class VoiceConversionInstaller:
    """Installs one provider at a time, and only files that match their pinned size and SHA-256."""

    def __init__(self, store_dir: Path, *, engine_manifest: Path | None = None, platform: str = sys.platform) -> None:
        self.store_dir = Path(store_dir)
        manifest = json.loads((engine_manifest or DEFAULT_MANIFEST_DIR / "engines" / "audiocpp.json").read_text(encoding="utf-8"))
        self._engine = manifest["platforms"].get(platform)
        self._engine_dir = self.store_dir / "engine" / str(manifest["version"])
        self._progress: dict[str, InstallProgress] = {}
        self._task: asyncio.Task | None = None

    def engine_library(self) -> Path | None:
        """The engine to use. ``VOXPASSPORT_AUDIOCPP_LIBRARY`` names a build of your own."""

        if configured := os.getenv("VOXPASSPORT_AUDIOCPP_LIBRARY", "").strip():
            path = Path(configured).expanduser()
            return path if path.is_file() else None
        if self._engine is None or not self._engine_dir.is_dir():
            return None
        return next(iter(sorted(self._engine_dir.rglob(self._engine["library"]))), None)

    def model_path(self, descriptor: VoiceConversionDescriptor) -> Path | None:
        path = self._model_file(descriptor)
        size = descriptor.download.size_bytes if descriptor.download else None
        return path if path.is_file() and size in (None, path.stat().st_size) else None

    def progress(self, provider_id: str) -> dict[str, Any] | None:
        item = self._progress.get(provider_id)
        return item.to_dict() if item else None

    def can_install(self, descriptor: VoiceConversionDescriptor) -> bool:
        return descriptor.download is not None and (self._engine is not None or self.engine_library() is not None)

    def start(self, descriptor: VoiceConversionDescriptor) -> None:
        if self._task is not None and not self._task.done():
            raise VoiceConversionError(VoiceConversionErrorCode.BUSY, "Another voice conversion model is downloading.")
        if not self.can_install(descriptor):
            raise VoiceConversionError(
                VoiceConversionErrorCode.NOT_CONFIGURED,
                "There is no packaged voice engine for this system. Set VOXPASSPORT_AUDIOCPP_LIBRARY to your own audio.cpp build.",
            )
        self._task = asyncio.create_task(self._install_in_background(descriptor), name="voice-conversion-install")

    async def _install_in_background(self, descriptor: VoiceConversionDescriptor) -> None:
        try:
            await self.install(descriptor)
        except Exception as exc:
            logger.warning("Voice conversion install failed: %s", exc)

    async def install(self, descriptor: VoiceConversionDescriptor) -> None:
        progress = self._progress[descriptor.provider_id] = InstallProgress("downloading")
        try:
            engine = None if self.engine_library() else DownloadFile(
                self._engine["url"], int(self._engine["size_bytes"]), self._engine["sha256"]
            )
            model = descriptor.download if self.model_path(descriptor) is None else None
            progress.total_bytes = sum(item.size_bytes for item in (engine, model) if item)
            if engine is not None:
                archive = self.store_dir / "engine.zip"
                try:
                    await self._download(engine, archive, progress)
                    await asyncio.to_thread(self._unpack_engine, archive)
                finally:
                    archive.unlink(missing_ok=True)
            if model is not None:
                await self._download(model, self._model_file(descriptor), progress)
            progress.phase = "installed"
        except asyncio.CancelledError:
            progress.phase, progress.error = "failed", "The download was stopped."
            raise
        except Exception as exc:
            progress.phase, progress.error = "failed", str(exc) or type(exc).__name__
            raise

    async def close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _download(self, item: DownloadFile, target: Path, progress: InstallProgress) -> None:
        import aiohttp

        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".partial")
        digest, received = hashlib.sha256(), 0
        try:
            timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=60)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
                async with session.get(item.url) as response:
                    response.raise_for_status()
                    with partial.open("wb") as file:
                        async for chunk in response.content.iter_chunked(_CHUNK):
                            received += len(chunk)
                            if received > item.size_bytes:
                                raise RuntimeError("The download is larger than expected.")
                            digest.update(chunk)
                            await asyncio.to_thread(file.write, chunk)
                            progress.received_bytes += len(chunk)
            if received != item.size_bytes or digest.hexdigest() != item.sha256:
                raise RuntimeError("The download does not match its expected SHA-256.")
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)

    def _unpack_engine(self, archive: Path) -> None:
        staged = self._engine_dir.with_name(self._engine_dir.name + ".partial")
        shutil.rmtree(staged, ignore_errors=True)
        with zipfile.ZipFile(archive) as package:
            package.extractall(staged)
        if not any(staged.rglob(self._engine["library"])):
            shutil.rmtree(staged, ignore_errors=True)
            raise RuntimeError("The voice engine package does not hold its library.")
        shutil.rmtree(self._engine_dir, ignore_errors=True)
        os.replace(staged, self._engine_dir)

    def _model_file(self, descriptor: VoiceConversionDescriptor) -> Path:
        return self.store_dir / descriptor.provider_id / "model.gguf"
