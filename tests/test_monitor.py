import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from support import bot, connection, store, timeutils


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = store.Store(Path(self.temp_dir.name) / "test.sqlite3")
        self.account_id = self.store.add_account("example_user")

    def tearDown(self):
        self.store.db.close()
        self.temp_dir.cleanup()

    def add_event(self, date, state="online", label=None):
        at = f"{date}T12:00:00+00:00"
        self.store.db.execute(
            "INSERT INTO account_events(account_id, at_utc, state, duration_seconds) "
            "VALUES (?, ?, ?, ?)",
            (self.account_id, at, state, 3600 if state == "offline" else None),
        )
        if label is not None:
            self.store.db.execute(
                "UPDATE accounts SET label=? WHERE id=?", (label, self.account_id)
            )
        self.store.db.commit()

    def test_csv_export_filters_inclusive_local_dates(self):
        self.add_event("2026-01-01")
        self.add_event("2026-01-02")
        self.add_event("2026-01-03")

        rows = self.store.csv_export(
            self.account_id, "2026-01-02", "2026-01-02"
        ).decode("utf-8-sig")

        self.assertIn("2026-01-02", rows)
        self.assertNotIn("2026-01-01", rows)
        self.assertNotIn("2026-01-03", rows)

    def test_csv_export_neutralizes_formula_like_label(self):
        self.add_event("2026-01-01", label="=1+1")

        rows = self.store.csv_export(self.account_id).decode("utf-8-sig")

        self.assertIn("'=1+1", rows)

    def test_event_history_pages_have_navigation_flags(self):
        for index in range(55):
            at = (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=index)).isoformat()
            self.store.db.execute(
                "INSERT INTO account_events(account_id, at_utc, state, duration_seconds) "
                "VALUES (?, ?, 'online', NULL)",
                (self.account_id, at),
            )
        self.store.db.commit()

        first_text, first_previous, first_next = self.store.event_report(
            self.account_id, None, "всё время", 0
        )
        second_text, second_previous, second_next = self.store.event_report(
            self.account_id, None, "всё время", 1
        )

        self.assertIn("страница 1/2", first_text)
        self.assertFalse(first_previous)
        self.assertTrue(first_next)
        self.assertIn("страница 2/2", second_text)
        self.assertTrue(second_previous)
        self.assertFalse(second_next)

    def test_scheduled_delivery_is_idempotently_recorded(self):
        self.assertFalse(self.store.scheduled_report_sent("daily:2026-01-01", self.account_id))

        self.store.mark_scheduled_report_sent("daily:2026-01-01", self.account_id)
        self.store.mark_scheduled_report_sent("daily:2026-01-01", self.account_id)

        self.assertTrue(self.store.scheduled_report_sent("daily:2026-01-01", self.account_id))
        count = self.store.db.execute(
            "SELECT COUNT(*) FROM scheduled_report_deliveries"
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_clock_is_normalized(self):
        self.assertEqual(timeutils.normalize_clock("9:00"), "09:00")
        self.assertEqual(timeutils.normalize_clock(" 22:05 "), "22:05")
        for bad in ("24:00", "9", "9:60", "²:00", "", "9:00:00"):
            with self.assertRaises(ValueError):
                timeutils.normalize_clock(bad)

    def test_saved_times_without_leading_zero_are_repaired(self):
        self.store.set_setting("schedule_time", "9:00")
        self.store.set_setting("quiet_end", "8:00")
        self.store.db.close()

        self.store = store.Store(Path(self.temp_dir.name) / "test.sqlite3")

        self.assertEqual(self.store.get_setting("schedule_time"), "09:00")
        self.assertEqual(self.store.get_setting("quiet_end"), "08:00")

    def last_duration(self):
        return self.store.db.execute(
            "SELECT duration_seconds FROM account_events ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]

    def test_readding_account_does_not_count_unobserved_time(self):
        self.store.transition(self.account_id, "online", "2026-01-01T00:00:00+00:00")
        self.store.deactivate_account(self.account_id)
        self.assertEqual(self.store.add_account("example_user"), self.account_id)

        self.store.transition(self.account_id, "offline", "2026-01-03T00:00:00+00:00")

        self.assertIsNone(self.last_duration())

    def test_adding_active_account_again_keeps_interval(self):
        self.store.transition(self.account_id, "online", "2026-01-01T00:00:00+00:00")
        self.store.add_account("example_user")

        self.store.transition(self.account_id, "offline", "2026-01-01T00:01:00+00:00")

        self.assertEqual(self.last_duration(), 60)

    def test_outage_makes_interval_uncertain_and_is_closed(self):
        link = object()
        tracker = connection.ConnectionTracker(self.store, True, link)
        self.store.transition(self.account_id, "online", "2026-01-01T00:00:00+00:00")

        tracker.observe(False, link, "2026-01-01T00:01:00+00:00")
        self.assertIsNone(self.store.latest_outage()[1])
        tracker.observe(True, object(), "2026-01-01T00:02:00+00:00")
        self.store.transition(self.account_id, "offline", "2026-01-01T00:03:00+00:00")

        self.assertEqual(self.store.latest_outage()[1], "2026-01-01T00:02:00+00:00")
        self.assertEqual(tracker.take_notices(), ["lost", "restored"])
        self.assertEqual(tracker.take_notices(), [])
        self.assertIsNone(self.last_duration())

    def test_quick_reconnect_makes_interval_uncertain_without_notices(self):
        tracker = connection.ConnectionTracker(self.store, True, object())
        self.store.transition(self.account_id, "online", "2026-01-01T00:00:00+00:00")

        tracker.observe(True, object(), "2026-01-01T00:01:00+00:00")
        self.store.transition(self.account_id, "offline", "2026-01-01T00:02:00+00:00")

        self.assertIsNone(self.last_duration())
        self.assertEqual(tracker.take_notices(), [])

    def test_stable_connection_keeps_interval(self):
        link = object()
        tracker = connection.ConnectionTracker(self.store, True, link)
        self.store.transition(self.account_id, "online", "2026-01-01T00:00:00+00:00")
        tracker.observe(True, link, "2026-01-01T00:01:00+00:00")

        self.store.transition(self.account_id, "offline", "2026-01-01T00:02:00+00:00")

        self.assertEqual(self.last_duration(), 120)
        self.assertIsNone(self.store.latest_outage())

    def count(self, table):
        return self.store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def reopen(self):
        self.store.db.close()
        self.store = store.Store(Path(self.temp_dir.name) / "test.sqlite3")

    def test_purge_erases_only_the_chosen_account(self):
        other_id = self.store.add_account("other_user")
        self.store.transition(other_id, "online", "2026-01-01T00:00:00+00:00")
        self.add_event("2026-01-01")
        # Older versions deleted rows without overwriting them.
        self.store.db.execute("PRAGMA secure_delete=OFF")
        self.store.db.execute("CREATE TABLE old AS SELECT username FROM accounts")
        self.store.db.execute("DROP TABLE old")
        self.store.db.execute("PRAGMA secure_delete=ON")
        self.store.mark_scheduled_report_sent("daily:2026-01-01", self.account_id)
        self.store.deactivate_account(self.account_id)
        self.assertEqual([row[0] for row in self.store.removed_accounts()], [self.account_id])

        self.assertEqual(self.store.purge_account(self.account_id), "example_user")

        self.assertEqual([row[0] for row in self.store.accounts(False)], [other_id])
        self.assertEqual(self.count("account_events"), 1)
        self.assertEqual(self.count("account_current"), 1)
        self.assertEqual(self.count("scheduled_report_deliveries"), 0)
        self.assertIsNone(self.store.purge_account(self.account_id))
        for path in Path(self.temp_dir.name).iterdir():
            self.assertNotIn(b"example_user", path.read_bytes())

    def test_purged_legacy_history_does_not_return(self):
        other_id = self.store.add_account("other_user")
        self.store.db.executescript(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, at_utc TEXT, state TEXT);"
            "CREATE TABLE current_state (singleton INTEGER, state TEXT, since_utc TEXT, uncertain INTEGER);"
            "INSERT INTO events(at_utc, state) VALUES ('2026-01-01T00:00:00+00:00', 'online');"
            "INSERT INTO current_state VALUES (1, 'online', '2026-01-01T00:00:00+00:00', 0);"
        )
        self.reopen()
        self.assertEqual(self.count("account_events"), 1)

        self.store.purge_account(other_id)
        self.assertEqual(self.count("events"), 1)
        self.store.purge_account(self.account_id)
        self.store.add_account("new_user")
        self.reopen()

        self.assertEqual(self.count("events"), 0)
        self.assertEqual(self.count("account_events"), 0)

    def test_initial_target_is_not_added_again_after_purge(self):
        with patch.object(store, "TARGET", "@example_user"):
            self.reopen()
            self.store.purge_account(self.account_id)
            self.reopen()
            self.assertEqual(self.store.accounts(False), [])

    def test_initial_target_is_added_to_a_new_database(self):
        with patch.object(store, "TARGET", "@first"):
            new_store = store.Store(Path(self.temp_dir.name) / "new.sqlite3")
        self.addCleanup(new_store.db.close)
        self.assertEqual([row[1] for row in new_store.accounts()], ["first"])

    def test_readding_removed_account_clears_pause(self):
        self.store.set_paused(self.account_id, True)
        self.store.add_account("example_user")
        self.assertTrue(self.store.is_paused(self.account_id))

        self.store.deactivate_account(self.account_id)
        self.store.add_account("example_user")

        self.assertFalse(self.store.is_paused(self.account_id))

    def test_day_summary_covers_exactly_that_local_day(self):
        self.store.set_setting("timezone", "Europe/Moscow")
        self.addCleanup(setattr, timeutils, "DISPLAY_TIMEZONE", "system")
        # Moscow is UTC+3: 2 January lasts from 21:00 to 21:00 UTC.
        for at in ("2026-01-01T20:59:59", "2026-01-01T21:00:00",
                   "2026-01-02T20:59:59", "2026-01-02T21:00:00"):
            self.store.db.execute(
                "INSERT INTO account_events(account_id, at_utc, state, duration_seconds) "
                "VALUES (?, ?, 'offline', 60)", (self.account_id, at + "+00:00"),
            )

        text = self.store.period_summary(self.account_id, 1, "за вчера", date(2026, 1, 2))

        self.assertIn("Переходов: 2 ", text)

    def test_only_owner_in_private_chat_is_accepted(self):
        private = {"id": 1, "type": "private"}
        self.assertTrue(bot.is_owner(private, {"id": 1}))
        self.assertFalse(bot.is_owner(private, {"id": 2}))
        self.assertFalse(bot.is_owner(private, {}))
        self.assertFalse(bot.is_owner({"id": 1, "type": "group"}, {"id": 1}))
        self.assertFalse(bot.is_owner({"id": 2, "type": "private"}, {"id": 2}))


if __name__ == "__main__":
    unittest.main()
