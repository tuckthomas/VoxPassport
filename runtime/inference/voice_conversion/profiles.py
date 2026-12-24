"""Provider-specific forms of the saved voices.

``reference.wav`` stays the only source of a voice and is never written here.
Each provider keeps what it derives under ``vc/<provider>/`` in the profile, and
rebuilds it when the reference or the provider's recipe changes.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from runtime.inference.voice_conversion.catalog import VoiceConversionDescriptor
from runtime.inference.voice_conversion.contract import (
    PreparedVoice,
    VoiceConversionError,
    VoiceConversionErrorCode,
)

ProfileBuilder = Callable[[Path, Path], Awaitable[dict[str, Any]]]


class VoiceConversionProfiles:
    def __init__(self, profiles_dir: Path) -> None:
        self.profiles_dir = Path(profiles_dir)

    def reference(self, profile_id: str) -> Path:
        name = str(profile_id or "").strip()
        if not name or name.startswith(".") or Path(name).name != name or "\\" in name or ":" in name:
            raise VoiceConversionError(VoiceConversionErrorCode.PROFILE_FAILED, "Choose a saved voice.")
        reference = self.profiles_dir / name / "reference.wav"
        if not reference.is_file():
            raise VoiceConversionError(
                VoiceConversionErrorCode.PROFILE_FAILED, f"The saved voice {name!r} has no reference recording."
            )
        return reference

    def prepared(self, profile_id: str, descriptor: VoiceConversionDescriptor) -> PreparedVoice | None:
        """The current derived voice, or None when it is missing or out of date."""

        fingerprint = self._fingerprint(self.reference(profile_id), descriptor)
        folder = self._folder(profile_id, descriptor)
        try:
            saved = json.loads((folder / "conditioning.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        path = folder / "conditioning.wav"
        if not isinstance(saved, dict) or saved.get("fingerprint") != fingerprint or not path.is_file():
            return None
        return PreparedVoice(profile_id, path, fingerprint)

    async def prepare(
        self, profile_id: str, descriptor: VoiceConversionDescriptor, build: ProfileBuilder
    ) -> PreparedVoice:
        if current := self.prepared(profile_id, descriptor):
            return current
        reference = self.reference(profile_id)
        fingerprint = self._fingerprint(reference, descriptor)
        folder = self._folder(profile_id, descriptor)
        folder.mkdir(parents=True, exist_ok=True)
        path, record = folder / "conditioning.wav", folder / "conditioning.json"
        staged = folder / "conditioning.partial.wav"
        try:
            details = await build(reference, staged)
            if self._fingerprint(reference, descriptor) != fingerprint:
                raise RuntimeError("the reference recording changed while it was being prepared")
            # Without its record the old sound counts as out of date, so a crash here only costs a rebuild.
            record.unlink(missing_ok=True)
            os.replace(staged, path)
            record.write_text(json.dumps({"fingerprint": fingerprint, **details}, indent=2), encoding="utf-8")
        except VoiceConversionError as exc:
            raise VoiceConversionError(
                exc.code if exc.code is VoiceConversionErrorCode.PROVIDER_CRASHED else VoiceConversionErrorCode.PROFILE_FAILED,
                f"The saved voice {profile_id!r} could not be prepared: {exc}",
            ) from exc
        except Exception as exc:
            raise VoiceConversionError(
                VoiceConversionErrorCode.PROFILE_FAILED, f"The saved voice {profile_id!r} could not be prepared: {exc}"
            ) from exc
        finally:
            staged.unlink(missing_ok=True)
        return PreparedVoice(profile_id, path, fingerprint)

    def _folder(self, profile_id: str, descriptor: VoiceConversionDescriptor) -> Path:
        return self.profiles_dir / profile_id / "vc" / descriptor.provider_id

    @staticmethod
    def _fingerprint(reference: Path, descriptor: VoiceConversionDescriptor) -> str:
        digest = hashlib.sha256(reference.read_bytes())
        recipe = (descriptor.voice_recipe, descriptor.voice_sample_rate_hz, descriptor.voice_seconds)
        digest.update(repr(recipe).encode("ascii"))
        return digest.hexdigest()
