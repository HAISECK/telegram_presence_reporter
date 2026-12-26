import asyncio
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from support import FakeUser, bot, bot_api, store


class FakeClient:
    def is_connected(self):
        return True

    async def get_entity(self, username):
        if username == "@missing":
            raise ValueError(username)
        return FakeUser(77)


class BotMenuTests(unittest.TestCase):
    """Drive the real menu loop; only the HTTP call to Telegram is replaced."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = store.Store(Path(self.temp_dir.name) / "test.sqlite3")
        self.addCleanup(self.store.db.close)
        self.account_id = self.store.add_account("example_user", 5)
        self.tracked = {5: self.account_id}

    def play(self, *steps, user_id=1):
        """Send steps (">text" is a message, anything else a button) and return requests."""
        updates = []
        chat = {"id": 1, "type": "private"}
        for number, step in enumerate(steps, 1):
            if step.startswith(">"):
                body = {"message": {"text": step[1:], "chat": chat, "from": {"id": user_id}}}
            else:
                body = {"callback_query": {
                    "id": "1", "data": step, "from": {"id": user_id},
                    "message": {"message_id": 9, "chat": chat},
                }}
            updates.append({"update_id": number, **body})
        sent = []
        finished = threading.Event()

        def fake_urlopen(request, timeout=None):
            method = request.full_url.rsplit("/", 1)[1]
            result = []
            if method == "getUpdates":
                if updates:
                    result = [updates.pop(0)]
                else:
                    finished.set()
            elif method == "sendDocument":
                sent.append((method, request.data.decode()))
            elif method != "answerCallbackQuery":
                fields = parse_qs(request.data.decode())
                sent.append((method, fields["text"][0], fields.get("reply_markup", [""])[0]))
            return io.BytesIO(json.dumps({"ok": True, "result": result}).encode())

        async def run():
            task = asyncio.create_task(
                bot.bot_commands(self.store, FakeClient(), self.tracked, {})
            )
            for _ in range(1000):
                if finished.is_set() or task.done():
                    break
                await asyncio.sleep(0.005)
            if task.done():
                task.result()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.assertTrue(finished.is_set(), "the bot did not process every step")

        with patch.object(bot_api, "urlopen", fake_urlopen):
            asyncio.run(run())
        return sent

    def test_menu_opens(self):
        method, text, keyboard = self.play(">/menu")[0]
        self.assertEqual((method, text), ("sendMessage", "Меню мониторинга:"))
        self.assertIn("report_menu", keyboard)

    def test_strangers_are_ignored(self):
        self.assertEqual(self.play(">/menu", "purge:1", user_id=2), [])
        self.assertEqual(len(self.store.accounts()), 1)

    def test_schedule_time_input_is_normalized(self):
        sent = self.play("schedule_time_input", ">25:00", ">9:00")
        self.assertIn("Неверное время", sent[1][1])
        self.assertEqual(self.store.get_setting("schedule_time"), "09:00")

    def test_quiet_hours_input_is_normalized(self):
        self.play("quiet_hours_input", ">22:00-8:00")
        self.assertEqual(self.store.get_setting("quiet_start"), "22:00")
        self.assertEqual(self.store.get_setting("quiet_end"), "08:00")

    def test_account_can_be_added(self):
        sent = self.play("add_account", ">@missing", "add_account", ">@new_user")
        self.assertIn("Не удалось найти", sent[1][1])
        self.assertIn("добавлен", sent[3][1])
        self.assertEqual(
            [row[1] for row in self.store.accounts()], ["example_user", "new_user"]
        )
        self.assertIn(77, self.tracked)

    def test_removing_keeps_history_and_purging_erases_it(self):
        self.store.transition(self.account_id, "online", "2026-01-01T00:00:00+00:00")
        self.play(f"remove_ask:{self.account_id}", f"remove:{self.account_id}")
        self.assertEqual(self.tracked, {})
        self.assertIsNotNone(self.store.last_event_time())

        sent = self.play(f"purge_ask:{self.account_id}")
        self.assertIn(f"purge:{self.account_id}", sent[0][2])
        self.assertIsNotNone(self.store.last_event_time())

        self.play(f"purge:{self.account_id}")
        self.assertIsNone(self.store.last_event_time())
        self.assertEqual(self.store.accounts(active_only=False), [])

    def test_reports_and_csv_are_sent(self):
        self.store.transition(self.account_id, "online", "2026-01-01T00:00:00+00:00")
        sent = self.play(
            f"event_report:all:{self.account_id}", f"summary:all:{self.account_id}",
            "monitor_status", "csv_export:all",
        )
        self.assertIn("страница 1/1", sent[0][1])
        self.assertIn("Переходов: 1", sent[1][1])
        self.assertIn("example_user", sent[2][1])
        self.assertEqual(sent[-1][0], "sendDocument")
        self.assertIn("example_user", sent[-1][1])


if __name__ == "__main__":
    unittest.main()
