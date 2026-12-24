"""Voice-conversion provider manifests."""

from __future__ import annotations

import importlib
import inspect
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from runtime.inference.protocol import ModelCapability

if TYPE_CHECKING:
    from runtime.inference.voice_conversion.contract import VoiceConversionProvider

SCHEMA_VERSION = 1
DEFAULT_MANIFEST_DIR = Path(__file__).resolve().parents[2] / "voice_conversion_manifests"
_EXECUTION_MODES = {"local", "self_hosted"}
_EVIDENCE = {"supported", "unsupported", "unverified"}
_FIELDS = {
    "schema_version", "provider_id", "display_name", "description", "model_id", "capability", "execution_mode",
    "adapter", "runtime_profile", "lifecycle", "license", "features", "audio", "voice", "engine", "download",
}


class VoiceConversionCatalogError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class DownloadFile:
    url: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True, slots=True)
class VoiceConversionDescriptor:
    provider_id: str
    display_name: str
    description: str
    model_id: str
    execution_mode: str
    adapter_entrypoint: str
    runtime_profile: str
    lifecycle: str
    license: dict[str, Any]
    zero_shot: bool
    personalized_adaptation: bool
    cross_lingual: str
    true_streaming: bool
    devices: tuple[str, ...]
    preferred_chunk_ms: int
    lookahead_ms: int
    model_sample_rate_hz: int
    voice_sample_rate_hz: int
    voice_seconds: float
    voice_recipe: int
    engine: dict[str, Any]
    download: DownloadFile | None

    def to_dict(self) -> dict[str, Any]:
        """What the client may see. The adapter and engine settings stay internal."""

        return {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "description": self.description,
            "model_id": self.model_id,
            "capability": ModelCapability.VOICE_CONVERSION.value,
            "execution_mode": self.execution_mode,
            "lifecycle": self.lifecycle,
            "license": dict(self.license),
            "features": {
                "zero_shot": self.zero_shot,
                "personalized_adaptation": self.personalized_adaptation,
                "cross_lingual": self.cross_lingual,
                "true_streaming": self.true_streaming,
                "devices": list(self.devices),
            },
            "audio": {
                "preferred_chunk_ms": self.preferred_chunk_ms,
                "lookahead_ms": self.lookahead_ms,
                "model_sample_rate_hz": self.model_sample_rate_hz,
            },
            "download_bytes": self.download.size_bytes if self.download else None,
        }


class VoiceConversionCatalog:
    def __init__(self, manifest_dir: Path | None = None) -> None:
        self.manifest_dir = Path(manifest_dir or DEFAULT_MANIFEST_DIR)
        self._entries: dict[str, VoiceConversionDescriptor] = {}

    def load(self) -> "VoiceConversionCatalog":
        entries: dict[str, VoiceConversionDescriptor] = {}
        for path in sorted(self.manifest_dir.glob("*.json")):
            descriptor = _read_manifest(path)
            if descriptor.provider_id in entries:
                raise VoiceConversionCatalogError(f"Duplicate voice-conversion provider {descriptor.provider_id!r}")
            entries[descriptor.provider_id] = descriptor
        self._entries = entries
        return self

    def entries(self) -> list[VoiceConversionDescriptor]:
        return list(self._entries.values())

    def resolve(self, provider_id: str) -> VoiceConversionDescriptor:
        try:
            return self._entries[provider_id]
        except KeyError as exc:
            raise VoiceConversionCatalogError(f"Unknown voice-conversion provider {provider_id!r}") from exc


def create_provider(descriptor: VoiceConversionDescriptor, **dependencies: Any) -> "VoiceConversionProvider":
    """Create the adapter that a manifest names, passing only the dependencies it asks for."""

    from runtime.inference.voice_conversion.contract import VoiceConversionProvider

    module_name, symbol = descriptor.adapter_entrypoint.rsplit(":", 1)
    try:
        adapter = getattr(importlib.import_module(module_name), symbol)
    except Exception as exc:
        raise VoiceConversionCatalogError(f"Could not load adapter {descriptor.adapter_entrypoint!r}: {exc}") from exc
    if not isinstance(adapter, type) or not issubclass(adapter, VoiceConversionProvider):
        raise VoiceConversionCatalogError(f"{descriptor.adapter_entrypoint!r} is not a voice-conversion provider")
    accepted = inspect.signature(adapter).parameters
    return adapter(descriptor=descriptor, **{key: value for key, value in dependencies.items() if key in accepted})


def _read_manifest(path: Path) -> VoiceConversionDescriptor:
    def fail(reason: str) -> VoiceConversionCatalogError:
        return VoiceConversionCatalogError(f"{path.name}: {reason}")

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise fail(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise fail(f"schema_version must be {SCHEMA_VERSION}")
    if unknown := sorted(set(data) - _FIELDS):
        raise fail(f"unknown fields: {', '.join(unknown)}")
    if data.get("capability") != ModelCapability.VOICE_CONVERSION.value:
        raise fail("capability must be VOICE_CONVERSION")

    def text(key: str) -> str:
        value = str(data.get(key) or "").strip()
        if not value:
            raise fail(f"missing {key}")
        return value

    # The id becomes a folder name in every saved voice.
    provider_id = text("provider_id")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", provider_id):
        raise fail("provider_id may hold only lowercase letters, digits and hyphens")
    execution_mode = text("execution_mode")
    if execution_mode not in _EXECUTION_MODES:
        raise fail(f"execution_mode must be one of {sorted(_EXECUTION_MODES)}")
    adapter = text("adapter")
    if not re.fullmatch(r"[\w.]+:\w+", adapter):
        raise fail("adapter must use 'python.module:ClassName' format")
    features, audio, voice = (data.get(key) or {} for key in ("features", "audio", "voice"))
    cross_lingual = str(features.get("cross_lingual", "unverified"))
    if cross_lingual not in _EVIDENCE:
        raise fail(f"cross_lingual must be one of {sorted(_EVIDENCE)}")
    download = data.get("download")
    try:
        return VoiceConversionDescriptor(
            provider_id=provider_id,
            display_name=text("display_name"),
            description=str(data.get("description") or ""),
            model_id=text("model_id"),
            execution_mode=execution_mode,
            adapter_entrypoint=adapter,
            runtime_profile=str(data.get("runtime_profile") or "core"),
            lifecycle=str(data.get("lifecycle") or "preview"),
            license=dict(data["license"]),
            zero_shot=bool(features.get("zero_shot", False)),
            personalized_adaptation=bool(features.get("personalized_adaptation", False)),
            cross_lingual=cross_lingual,
            true_streaming=bool(features.get("true_streaming", False)),
            devices=tuple(str(device) for device in features["devices"]),
            preferred_chunk_ms=int(audio["preferred_chunk_ms"]),
            lookahead_ms=int(audio["lookahead_ms"]),
            model_sample_rate_hz=int(audio["model_sample_rate_hz"]),
            voice_sample_rate_hz=int(voice["sample_rate_hz"]),
            voice_seconds=float(voice["seconds"]),
            voice_recipe=int(voice["recipe"]),
            engine=dict(data.get("engine") or {}),
            download=DownloadFile(str(download["url"]), int(download["size_bytes"]), str(download["sha256"])) if download else None,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise fail(f"missing or invalid value: {exc}") from exc
