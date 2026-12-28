"""The five readings over HTTP, and ``GET /healthz`` that only says the service is up."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hmac
import logging
import os
import sys
from typing import IO, Annotated, Awaitable, Mapping

from aiohttp import web
from pydantic import AfterValidator, BaseModel, StringConstraints, ValidationError

from .jpeg import NotAJpeg
from .nutrition import MAX_FOOD_NAME
from .recognise import ROUTES, Meta, Recogniser

logger = logging.getLogger("kitchen_scale_recognition")

MAX_PHOTOS = 4  # of one food, for /name and /photo
MAX_WORDS = 1000
MAX_REQUEST_BYTES = 16 * 1024 * 1024  # aiohttp's own limit of 1 MiB is less than many photos
NOT_A_JPEG = "the photo is not a JPEG"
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


class Refused(Exception):
    """The caller's mistake: an HTTP status and what to say."""

    def __init__(self, status: int, error: str, **echo: str) -> None:
        self.status, self.body = status, {**echo, "error": error}


def _printable(text: str) -> str:
    if not text.isprintable():
        raise ValueError("plain text on one line only")
    return text


class Food(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_FOOD_NAME),
                    AfterValidator(_printable)]


async def _form(request: web.Request) -> Mapping:
    try:
        return await request.post()
    except (web.HTTPException, ValueError):
        raise Refused(400, "not a readable multipart form") from None


def _jpeg(photo: web.FileField, /, **echo: str) -> IO[bytes]:
    """The upload's file, looked at but not read: aiohttp keeps a larger one on disk, and closes it after the request."""

    file = photo.file
    start, size = file.read(3), file.seek(0, os.SEEK_END)
    file.seek(max(0, size - 2))
    end = file.read()
    file.seek(0)
    if (start, end) != (b"\xff\xd8\xff", b"\xff\xd9"):
        raise Refused(415, NOT_A_JPEG, **echo)
    return file


async def _read(reading: Awaitable[dict], /, **echo: str) -> dict:
    """The answer, or 415 when the photo turns out at its turn not to be built like a JPEG. Claude never sees such a file."""

    try:
        return await reading
    except NotAJpeg:
        raise Refused(415, NOT_A_JPEG, **echo) from None


def create_app(settings: Settings) -> web.Application:
    recogniser = Recogniser(settings.route, settings.model)
    expected = f"Bearer {settings.key}".encode()

    # Each handler gives the answer's body and what the log line may say about the request.

    async def recognise(request: web.Request, arrived: float) -> tuple[dict, str]:
        form = await _form(request)
        photo, meta = form.get("photo"), form.get("meta")
        if not isinstance(photo, web.FileField) or not isinstance(meta, str):
            raise Refused(400, "the form needs a file 'photo' and a text 'meta'")
        try:
            asked = Meta.model_validate_json(meta)
        except ValidationError:
            raise Refused(400, "'meta' does not have the agreed shape") from None
        echo = {"row": asked.row, "photo": asked.photo}
        answer = await _read(recogniser.addition(_jpeg(photo, **echo), asked, arrived), **echo)
        return {**echo, **answer}, f"row={asked.row!r}"

    async def photo_only(request: web.Request) -> IO[bytes]:
        photo = (await _form(request)).get("photo")
        if not isinstance(photo, web.FileField):
            raise Refused(400, "the form needs a file 'photo'")
        return _jpeg(photo)

    async def label(request: web.Request, arrived: float) -> tuple[dict, str]:
        return await _read(recogniser.label(await photo_only(request), arrived)), "label"

    async def one_food(request: web.Request, words_alone: bool = False) -> tuple[list[IO[bytes]], str, Mapping]:
        """The photos and words of /name and /photo, and the form for what else is in it."""

        form = await _form(request)
        photos, words = form.getall("photo", []), form.get("words", "")
        if not isinstance(words, str) or len(words := words.strip()) > MAX_WORDS:
            raise Refused(400, f"'words' must be text of at most {MAX_WORDS} characters")
        fewest = 0 if words_alone and words else 1
        if not fewest <= len(photos) <= MAX_PHOTOS or not all(isinstance(photo, web.FileField) for photo in photos):
            raise Refused(400, f"the form needs 1 to {MAX_PHOTOS} files 'photo'" + (", or 'words'" if words_alone else ""))
        return [_jpeg(photo) for photo in photos], words, form

    async def name(request: web.Request, arrived: float) -> tuple[dict, str]:
        photos, words, _ = await one_food(request)
        return await _read(recogniser.name(photos, words, arrived)), "name"

    async def photo(request: web.Request, arrived: float) -> tuple[dict, str]:
        photos, words, form = await one_food(request, words_alone=True)
        if (ingredients := form.get("ingredients")) not in (None, "1"):
            raise Refused(400, "'ingredients' can only be 1")
        return await _read(recogniser.photo(photos, words, bool(ingredients), arrived)), "photo"

    async def estimate(request: web.Request, arrived: float) -> tuple[dict, str]:
        try:
            food = Food.model_validate_json(await request.read())
        except (web.HTTPException, ValueError):  # a ValidationError is a ValueError
            raise Refused(400, "the body must be JSON with a 'name' of 1 to 100 characters on one line") from None
        return await recogniser.estimate(food.name, arrived), "estimate"

    def endpoint(handler):
        async def handle(request: web.Request) -> web.Response:
            clock = asyncio.get_running_loop().time
            arrived = clock()
            if not hmac.compare_digest(request.headers.get("Authorization", "").encode(errors="replace"), expected):
                return web.json_response({"error": "wrong key"}, status=401)
            try:
                answer, about = await handler(request, arrived)
            except Refused as refused:
                return web.json_response(refused.body, status=refused.status)
            logger.info("%s state=%s reason=%s duration=%.1fs", about, answer["state"],
                        answer.get("reason", "-"), clock() - arrived)
            return web.json_response(answer)
        return handle

    async def healthz(request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    app = web.Application(client_max_size=MAX_REQUEST_BYTES)
    app.add_routes([web.post(f"/{handler.__name__}", endpoint(handler)) for handler in (recognise, label, name, photo, estimate)])
    app.add_routes([web.get("/healthz", healthz)])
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
