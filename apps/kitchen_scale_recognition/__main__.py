import os
import sys

from aiohttp import web

from .app import Settings, SettingsError, create_app, set_up_logging

try:
    settings = Settings.read(os.environ)
except SettingsError as error:
    sys.exit(f"kitchen_scale_recognition does not start: {error}")
os.environ.pop("KITCHEN_SCALE_KEY")  # Claude inherits the environment and has no use for it
os.makedirs(os.environ.get("HOME") or "/tmp", mode=0o700, exist_ok=True)  # the pod's scratch folder starts empty
set_up_logging()
web.run_app(create_app(settings), host=settings.host, port=settings.port, access_log=None, print=None)
