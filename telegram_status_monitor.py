"""Observe authorized Telegram accounts' presence and report via a bot.

This records status transitions delivered by Telegram, not guaranteed server-side
presence history. See README.md for privacy and reliability limitations.
"""

import asyncio

from presence_monitor.config import log
from presence_monitor.monitor import main


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Остановка по Ctrl+C")
    except Exception as exc:
        log.error("Монитор остановлен из-за ошибки (%s)", type(exc).__name__)
        raise
