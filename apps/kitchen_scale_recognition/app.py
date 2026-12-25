"""``POST /recognise``, and ``GET /healthz`` that only says the service is up."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hmac
import logging
import sys
from typing import Mapping

from aiohttp import web
from pydantic import ValidationError

from .recognise import ROUTES, Meta, Recogniser

logger = logging.getLogger("kitchen_scale_recognition")

MAX_REQUEST_BYTES = 16 * 1024 * 1024  # aiohttp's own limit of 1 MiB is less than many photos
OTHER_WAYS_TO_PAY = {
    "claude-p": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"),
    "codex-exec": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY", "CODEX_API_KEY"),
}


class SettingsError(ValueError):
    """The service must not start."""


@dataclass(frozen=True)
class Settings:
    key: str
    route: str
    model: str | None
    host: str
    port: int

    @classmethod
    def read(cls, env: Mapping[str, str]) -> "Settings":
        route = env.get("KITCHEN_SCALE_ROUTE") or "claude-p"
        if route not in ROUTES:
            raise SettingsError(f"KITCHEN_SCALE_ROUTE must be one of {', '.join(ROUTES)}")
        paid = [name for name in OTHER_WAYS_TO_PAY[route] if name in env]
        if paid:
            raise SettingsError(f"{', '.join(paid)} is set; this service runs only on the subscription")
        key = env.get("KITCHEN_SCALE_KEY", "").strip()
        if not key:
            raise SettingsError("KITCHEN_SCALE_KEY is not set")
        return cls(
            key=key, route=route,
            model=env.get("KITCHEN_SCALE_MODEL") or ("sonnet" if route == "claude-p" else None),
            host=env.get("BIND") or "127.0.0.1", port=int(env.get("PORT") or 8080),
        )


def create_app(settings: Settings) -> web.Application:
    recogniser = Recogniser(settings.route, settings.model)
    expected = f"Bearer {settings.key}".encode()

    async def recognise(request: web.Request) -> web.Response:
        clock = asyncio.get_running_loop().time
        arrived = clock()
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(errors="replace"), expected):
            return web.json_response({"error": "wrong key"}, status=401)
        try:
            form = await request.post()
            photo, meta = form.get("photo"), form.get("meta")
            if not isinstance(photo, web.FileField) or not isinstance(meta, str):
                return web.json_response({"error": "the form needs a file 'photo' and a text 'meta'"}, status=400)
            asked = Meta.model_validate_json(meta)
        except ValidationError:
            return web.json_response({"error": "'meta' does not have the agreed shape"}, status=400)
        except (web.HTTPException, ValueError):
            return web.json_response({"error": "not a readable multipart form"}, status=400)
        with photo.file:
            data = photo.file.read()
        echo = {"row": asked.row, "photo": asked.photo}
        if not (data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")):
            return web.json_response({**echo, "error": "the photo is not a JPEG"}, status=415)
        answer = await recogniser(data, asked, arrived)
        logger.info("row=%r state=%s reason=%s duration=%.1fs", asked.row, answer["state"],
                    answer.get("reason", "-"), clock() - arrived)
        return web.json_response({**echo, **answer})

    async def healthz(request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    app = web.Application(client_max_size=MAX_REQUEST_BYTES)
    app.add_routes([web.post("/recognise", recognise), web.get("/healthz", healthz)])
    return app


def set_up_logging() -> None:
    """Only our own line per request. The engine's lines say more than the contract allows."""

    for name in ("ai_workflow_engine", "ai_workflow_tools"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
