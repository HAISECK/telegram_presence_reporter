"""Import the application without its network dependencies or a real .env."""

import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class FakeUser:
    def __init__(self, user_id):
        self.id = user_id


dotenv = types.ModuleType("dotenv")
dotenv.load_dotenv = lambda *_args, **_kwargs: None
telethon = types.ModuleType("telethon")
telethon.TelegramClient = type("TelegramClient", (), {})
telethon.events = types.SimpleNamespace(Raw=object)
telethon.functions = types.SimpleNamespace()
telethon.types = types.SimpleNamespace(User=FakeUser)

with patch.dict(
    os.environ,
    {
        "TG_API_ID": "1",
        "TG_API_HASH": "test-hash",
        "BOT_TOKEN": "test-token",
        "BOT_CHAT_ID": "1",
        "TARGET_USER": "",
        "HISTORY_RETENTION_DAYS": "90",
    },
):
    sys.modules["dotenv"] = dotenv
    sys.modules["telethon"] = telethon
    from presence_monitor import (  # noqa: F401
        bot,
        bot_api,
        connection,
        monitor,
        store,
        timeutils,
    )
