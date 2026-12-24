"""Client routes for voice conversion. Raw audio never passes through them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aiohttp import web

from runtime.inference.voice_conversion.contract import VoiceConversionError, VoiceConversionErrorCode
from runtime.inference.voice_conversion.installer import VoiceConversionInstaller
from runtime.inference.voice_conversion.live_controller import LiveVoiceConversionController
from runtime.inference.voice_conversion.manager import VoiceConversionManager


@dataclass(slots=True)
class VoiceConversionServices:
    manager: VoiceConversionManager
    live: LiveVoiceConversionController
    installer: VoiceConversionInstaller

    async def status_payload(self) -> dict[str, Any]:
        return {**await self.manager.status_payload(), "live": self.live.status_payload()}

    async def payload(self) -> dict[str, Any]:
        return {**await self.status_payload(), "providers": [
            {
                **descriptor.to_dict(),
                "installed": self.installer.engine_library() is not None and self.installer.model_path(descriptor) is not None,
                "installable": self.installer.can_install(descriptor),
                "install": self.installer.progress(descriptor.provider_id),
            }
            for descriptor in self.manager.catalog.entries()
        ]}


def register_voice_conversion_routes(app: web.Application, services: VoiceConversionServices) -> None:
    def route(action: Callable[[web.Request], Awaitable[None]] | None = None):
        async def handler(request: web.Request) -> web.Response:
            try:
                if action is not None:
                    await action(request)
            except VoiceConversionError as exc:
                status = 409 if exc.code is VoiceConversionErrorCode.BUSY else 400
                return web.json_response({"error": str(exc), "code": exc.code.value}, status=status)
            except (ValueError, KeyError, TypeError) as exc:
                return web.json_response({"error": str(exc) or "Invalid request."}, status=400)
            return web.json_response(await services.payload())

        return handler

    async def body(request: web.Request) -> dict[str, Any]:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError("The request must be an object.")
        return data

    async def activate(request: web.Request) -> None:
        data = await body(request)
        await services.manager.activate(str(data.get("provider_id") or ""), str(data.get("profile_id") or ""))

    async def configure(request: web.Request) -> None:
        data = await body(request)
        if not all(isinstance(value, bool) for value in data.values()):
            raise ValueError("Each setting must be true or false.")
        await services.manager.configure(**data)

    async def release(_request: web.Request) -> None:
        await services.manager.release()

    async def install(request: web.Request) -> None:
        services.installer.start(services.manager.catalog.resolve(request.match_info["provider_id"]))

    async def start(request: web.Request) -> None:
        data = await body(request)
        await services.live.start(str(data.get("output") or "virtual_microphone"))

    async def stop(_request: web.Request) -> None:
        await services.live.stop()

    async def bypass(request: web.Request) -> None:
        enabled = (await body(request)).get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be true or false.")
        services.live.set_bypass(enabled)

    prefix = "/api/voice-conversion"
    app.router.add_get(prefix, route())
    app.router.add_post(f"{prefix}/activate", route(activate))
    app.router.add_post(f"{prefix}/settings", route(configure))
    app.router.add_post(f"{prefix}/release", route(release))
    app.router.add_post(f"{prefix}/providers/{{provider_id}}/install", route(install))
    app.router.add_post(f"{prefix}/live/start", route(start))
    app.router.add_post(f"{prefix}/live/stop", route(stop))
    app.router.add_post(f"{prefix}/live/bypass", route(bypass))
