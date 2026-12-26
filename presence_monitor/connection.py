"""Detection and recording of connection outages."""

from __future__ import annotations

from telethon import TelegramClient

from .store import Store
from .timeutils import utc_now


def transport_alive(client: TelegramClient) -> bool:
    """Whether the network link is up right now.

    client.is_connected() stays True while Telethon is reconnecting, so look at the
    transport itself. These are Telethon internals; fall back if they ever change.
    """
    if not client.is_connected():
        return False
    try:
        return bool(client._sender._transport_connected())
    except AttributeError:
        return True


def connection_generation(client: TelegramClient) -> object:
    """An object that Telethon replaces on every (re)connection."""
    return getattr(getattr(client, "_sender", None), "_recv_loop_handle", None)


class ConnectionTracker:
    """Records outages, including reconnections too short to be seen as a drop."""

    def __init__(self, store: Store, alive: bool, generation: object):
        self.store = store
        self.alive = True
        self.generation = generation
        self.notices: list[str] = []
        self.observe(alive, generation, utc_now())

    def observe(self, alive: bool, generation: object, at: str) -> None:
        if self.alive and not alive:
            self._mark_all_uncertain()
            self.store.start_connection_outage(at)
            self.notices.append("lost")
        elif not self.alive and alive:
            self.store.finish_connection_outage(at)
            self.notices.append("restored")
        elif alive and generation is not self.generation:
            # Dropped and reconnected between two checks: updates may be missing.
            self._mark_all_uncertain()
            self.store.start_connection_outage(at)
            self.store.finish_connection_outage(at)
        self.alive = alive
        if alive:
            self.generation = generation

    def _mark_all_uncertain(self) -> None:
        for account in self.store.accounts():
            self.store.mark_uncertain(account[0])

    def take_notices(self) -> list[str]:
        notices, self.notices = self.notices, []
        return notices
