"""Minimal Bot API client."""

from __future__ import annotations

import json
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .config import ALLOWED_CHAT_ID, BOT_TOKEN


def bot_call(method: str, data: dict, timeout: int = 35) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    body = urlencode(data).encode()
    request = Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urlopen(request, timeout=timeout) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError(f"Bot API вернул ошибку для метода {method}")
    return result


def send_message(text: str, keyboard: dict | None = None) -> None:
    data: dict[str, object] = {"chat_id": ALLOWED_CHAT_ID, "text": text[:4000]}
    if keyboard is not None:
        data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
    bot_call("sendMessage", data, timeout=15)


def edit_message(message_id: int, text: str, keyboard: dict | None = None) -> None:
    data: dict[str, object] = {
        "chat_id": ALLOWED_CHAT_ID,
        "message_id": message_id,
        "text": text[:4000],
    }
    data["reply_markup"] = json.dumps(
        keyboard if keyboard is not None else {"inline_keyboard": []},
        ensure_ascii=False,
    )
    bot_call("editMessageText", data, timeout=15)


def send_document(content: bytes, filename: str, caption: str = "") -> None:
    boundary = f"----presence{int(time.time() * 1000)}"
    chunks = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{ALLOWED_CHAT_ID}\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{filename}\"\r\nContent-Type: text/csv\r\n\r\n".encode(),
        content,
        f"\r\n--{boundary}--\r\n".encode(),
    ]
    request = Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
        data=b"".join(chunks),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urlopen(request, timeout=30) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError("Bot API не смог отправить CSV")
