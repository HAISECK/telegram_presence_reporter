"""Settings from .env, file locations and logging."""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv


# The project root: .env, the session, the database and the log live there.
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Не задана обязательная настройка {name} в .env")
    return value


API_ID = int(required("TG_API_ID"))
API_HASH = required("TG_API_HASH")
BOT_TOKEN = required("BOT_TOKEN")
ALLOWED_CHAT_ID = int(required("BOT_CHAT_ID"))
if ALLOWED_CHAT_ID <= 0:
    raise RuntimeError("BOT_CHAT_ID должен быть ID личного чата с ботом, а не группы или канала")
TARGET = os.getenv("TARGET_USER", "").strip()
try:
    HISTORY_RETENTION_DAYS = max(1, int(os.getenv("HISTORY_RETENTION_DAYS", "90")))
except ValueError as exc:
    raise RuntimeError("HISTORY_RETENTION_DAYS должен быть целым числом") from exc

DB_PATH = BASE_DIR / "presence.sqlite3"
SESSION_PATH = BASE_DIR / "observer_session"
LOG_PATH = BASE_DIR / "monitor.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        RotatingFileHandler(
            LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8", delay=True
        ),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("presence-monitor")
