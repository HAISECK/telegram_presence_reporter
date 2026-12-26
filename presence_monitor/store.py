"""SQLite storage, reports and CSV export."""

from __future__ import annotations

import csv
import io
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .config import HISTORY_RETENTION_DAYS, TARGET, log
from .timeutils import (
    display_timezone,
    duration_text,
    local_midnight_utc,
    local_time,
    normalize_clock,
    set_display_timezone,
    utc_now,
)


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        # Overwrite deleted rows so that erased history cannot be read from the file.
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS accounts ("
            "id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, user_id INTEGER, "
            "active INTEGER NOT NULL DEFAULT 1, label TEXT, paused INTEGER NOT NULL DEFAULT 0, "
            "notifications_enabled INTEGER NOT NULL DEFAULT 1)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS account_events ("
            "id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, at_utc TEXT NOT NULL, "
            "state TEXT NOT NULL, duration_seconds INTEGER)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS account_current ("
            "account_id INTEGER PRIMARY KEY, state TEXT NOT NULL, since_utc TEXT, "
            "uncertain INTEGER NOT NULL DEFAULT 0)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS connection_events ("
            "id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS scheduled_report_deliveries ("
            "marker TEXT NOT NULL, account_id INTEGER NOT NULL, sent_at TEXT NOT NULL, "
            "PRIMARY KEY(marker, account_id))"
        )
        account_columns = {
            row[1] for row in self.db.execute("PRAGMA table_info(accounts)").fetchall()
        }
        if "label" not in account_columns:
            self.db.execute("ALTER TABLE accounts ADD COLUMN label TEXT")
        if "paused" not in account_columns:
            self.db.execute(
                "ALTER TABLE accounts ADD COLUMN paused INTEGER NOT NULL DEFAULT 0"
            )
        if "notifications_enabled" not in account_columns:
            self.db.execute(
                "ALTER TABLE accounts ADD COLUMN notifications_enabled INTEGER NOT NULL DEFAULT 1"
            )
        defaults = {
            "schedule_mode": "off",
            "schedule_time": "09:00",
            "schedule_weekday": "0",
            "schedule_last_sent": "",
            "schedule_retry_after": "",
            "quiet_enabled": "0",
            "quiet_start": "22:00",
            "quiet_end": "08:00",
            "timezone": "system",
            "show_quality": "1",
        }
        self.db.executemany(
            "INSERT OR IGNORE INTO app_settings(key, value) VALUES (?, ?)",
            defaults.items(),
        )
        # Older versions could save times such as "9:00" without the leading zero.
        for key in ("schedule_time", "quiet_start", "quiet_end"):
            try:
                clock = normalize_clock(self.get_setting(key, defaults[key]))
            except ValueError:
                clock = defaults[key]
            self.db.execute("UPDATE app_settings SET value=? WHERE key=?", (clock, key))
        self.db.commit()
        set_display_timezone(self.get_setting("timezone", "system"))

        # Add TARGET_USER only once, so that an erased account does not come back.
        has_accounts = self.db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone()
        if not has_accounts and TARGET and self.get_setting("initial_target_added") != "1":
            self.add_account(TARGET)
            has_accounts = True
        if has_accounts:
            self.set_setting("initial_target_added", "1")

        self._migrate_legacy_data()
        for account_id, state in self.db.execute(
            "SELECT account_id, state FROM account_current"
        ).fetchall():
            if state == "online":
                self.db.execute(
                    "UPDATE account_current SET uncertain=1 WHERE account_id=?",
                    (account_id,),
                )
        self.db.commit()

    @staticmethod
    def normalize_username(username: str) -> str:
        value = username.strip().removeprefix("@").strip()
        if not value or any(char.isspace() for char in value):
            raise ValueError("Укажи username Telegram, например @name")
        return value

    def add_account(self, username: str, user_id: int | None = None) -> int:
        username = self.normalize_username(username)
        existing = self.db.execute(
            "SELECT id, active FROM accounts WHERE username=? COLLATE NOCASE", (username,)
        ).fetchone()
        if existing:
            account_id = int(existing[0])
            self.db.execute(
                "UPDATE accounts SET username=?, user_id=COALESCE(?, user_id), active=1 "
                "WHERE id=?",
                (username, user_id, account_id),
            )
            if not existing[1]:
                # Nothing was observed while the account was removed.
                self.db.execute("UPDATE accounts SET paused=0 WHERE id=?", (account_id,))
                self.db.execute(
                    "UPDATE account_current SET state='unknown', since_utc=NULL, uncertain=0 "
                    "WHERE account_id=?",
                    (account_id,),
                )
        else:
            cursor = self.db.execute(
                "INSERT INTO accounts(username, user_id, active) VALUES (?, ?, 1)",
                (username, user_id),
            )
            account_id = int(cursor.lastrowid)
        self.db.execute(
            "INSERT OR IGNORE INTO account_current(account_id, state, since_utc, uncertain) "
            "VALUES (?, 'unknown', NULL, 0)",
            (account_id,),
        )
        self.db.commit()
        return account_id

    def _has_legacy_tables(self) -> bool:
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        return {"events", "current_state"}.issubset(tables)

    def _migrate_legacy_data(self) -> None:
        """Move the original single-account history into the new account tables."""
        if not self._has_legacy_tables() or self.get_setting("legacy_account_id"):
            return
        account = self.db.execute(
            "SELECT id FROM accounts ORDER BY id LIMIT 1"
        ).fetchone()
        if not account:
            return
        account_id = int(account[0])
        # Remember the owner: the old tables must be erased together with the account.
        self.set_setting("legacy_account_id", str(account_id))
        if self.db.execute(
            "SELECT 1 FROM account_events WHERE account_id=? LIMIT 1", (account_id,)
        ).fetchone():
            return

        event_columns = {
            row[1] for row in self.db.execute("PRAGMA table_info(events)").fetchall()
        }
        duration_expr = "duration_seconds" if "duration_seconds" in event_columns else "NULL"
        self.db.execute(
            "INSERT INTO account_events(account_id, at_utc, state, duration_seconds) "
            f"SELECT ?, at_utc, state, {duration_expr} FROM events ORDER BY id",
            (account_id,),
        )
        current = self.db.execute(
            "SELECT state, since_utc, uncertain FROM current_state WHERE singleton=1"
        ).fetchone()
        if current:
            self.db.execute(
                "INSERT OR REPLACE INTO account_current(account_id, state, since_utc, uncertain) "
                "VALUES (?, ?, ?, ?)",
                (account_id, *current),
            )
        self.db.commit()

    def accounts(self, active_only: bool = True) -> list[tuple[int, str, int | None, str | None, int, int]]:
        condition = "WHERE active=1" if active_only else ""
        return self.db.execute(
            f"SELECT id, username, user_id, label, paused, notifications_enabled FROM accounts {condition} "
            "ORDER BY username COLLATE NOCASE"
        ).fetchall()

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO app_settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.db.commit()
        if key == "timezone":
            set_display_timezone(value)

    def scheduled_report_sent(self, marker: str, account_id: int) -> bool:
        return bool(self.db.execute(
            "SELECT 1 FROM scheduled_report_deliveries WHERE marker=? AND account_id=?",
            (marker, account_id),
        ).fetchone())

    def mark_scheduled_report_sent(self, marker: str, account_id: int) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO scheduled_report_deliveries(marker, account_id, sent_at) "
            "VALUES (?, ?, ?)",
            (marker, account_id, utc_now()),
        )
        self.db.commit()

    def cleanup_scheduled_deliveries(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat(timespec="seconds")
        self.db.execute(
            "DELETE FROM scheduled_report_deliveries WHERE sent_at<?", (cutoff,)
        )
        self.db.commit()

    def quality_enabled(self) -> bool:
        return self.get_setting("show_quality", "1") == "1"

    def quiet_hours_active(self) -> bool:
        if self.get_setting("quiet_enabled", "0") != "1":
            return False
        now = datetime.now(display_timezone()).strftime("%H:%M")
        start = self.get_setting("quiet_start", "22:00")
        end = self.get_setting("quiet_end", "08:00")
        if start == end:
            return False
        return start <= now < end if start < end else now >= start or now < end

    def notifications_allowed_now(self, account_id: int) -> bool:
        return self.notifications_enabled(account_id) and not self.quiet_hours_active()

    def search_accounts(self, query: str) -> list[tuple[int, str, int | None, str | None, int, int]]:
        term = f"%{query.strip().lstrip('@')}%"
        return self.db.execute(
            "SELECT id, username, user_id, label, paused, notifications_enabled FROM accounts "
            "WHERE active=1 AND (username LIKE ? COLLATE NOCASE OR label LIKE ? COLLATE NOCASE) "
            "ORDER BY username COLLATE NOCASE",
            (term, term),
        ).fetchall()

    def start_connection_outage(self, at: str) -> None:
        if not self.db.execute(
            "SELECT 1 FROM connection_events WHERE ended_at IS NULL LIMIT 1"
        ).fetchone():
            self.db.execute("INSERT INTO connection_events(started_at) VALUES (?)", (at,))
            self.db.commit()

    def finish_connection_outage(self, at: str) -> None:
        self.db.execute(
            "UPDATE connection_events SET ended_at=? WHERE id=("
            "SELECT id FROM connection_events WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1)",
            (at,),
        )
        self.db.commit()

    def latest_outage(self) -> tuple[str, str | None] | None:
        return self.db.execute(
            "SELECT started_at, ended_at FROM connection_events ORDER BY id DESC LIMIT 1"
        ).fetchone()

    def outage_status(self) -> str:
        outage = self.latest_outage()
        if not outage:
            return "Сбоев соединения не записано."
        started, ended = outage
        finish = ended or utc_now()
        seconds = max(
            0,
            int((datetime.fromisoformat(finish) - datetime.fromisoformat(started)).total_seconds()),
        )
        if ended:
            return f"Последний обрыв: {local_time(started)} — {local_time(ended)} ({duration_text(seconds)})."
        return f"Связь потеряна с {local_time(started)}; длится {duration_text(seconds)}."

    def set_label(self, account_id: int, label: str) -> None:
        label = label.strip()[:48]
        if not label:
            raise ValueError("Имя не должно быть пустым")
        self.db.execute("UPDATE accounts SET label=? WHERE id=? AND active=1", (label, account_id))
        self.db.commit()

    def set_paused(self, account_id: int, paused: bool) -> None:
        self.db.execute(
            "UPDATE accounts SET paused=? WHERE id=? AND active=1",
            (int(paused), account_id),
        )
        if not paused:
            # Never infer a continuous interval across a period when monitoring was paused.
            self.db.execute(
                "UPDATE account_current SET state='unknown', since_utc=NULL, uncertain=1 "
                "WHERE account_id=?",
                (account_id,),
            )
        self.db.commit()

    def is_paused(self, account_id: int) -> bool:
        row = self.db.execute(
            "SELECT paused FROM accounts WHERE id=? AND active=1", (account_id,)
        ).fetchone()
        return not row or bool(row[0])

    def set_notifications_enabled(self, account_id: int, enabled: bool) -> None:
        self.db.execute(
            "UPDATE accounts SET notifications_enabled=? WHERE id=? AND active=1",
            (int(enabled), account_id),
        )
        self.db.commit()

    def notifications_enabled(self, account_id: int) -> bool:
        row = self.db.execute(
            "SELECT notifications_enabled FROM accounts WHERE id=? AND active=1",
            (account_id,),
        ).fetchone()
        return bool(row and row[0])

    def last_event_time(self) -> str | None:
        row = self.db.execute("SELECT MAX(at_utc) FROM account_events").fetchone()
        return row[0] if row else None

    def account_statuses(self) -> list[tuple]:
        return self.db.execute(
            "SELECT a.id, a.username, a.label, a.paused, c.state, c.since_utc, c.uncertain, "
            "(SELECT MAX(e.at_utc) FROM account_events e WHERE e.account_id=a.id) "
            "FROM accounts a LEFT JOIN account_current c ON c.account_id=a.id "
            "WHERE a.active=1 ORDER BY a.username COLLATE NOCASE"
        ).fetchall()

    def cleanup_history(self, retention_days: int = HISTORY_RETENTION_DAYS) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat(
            timespec="seconds"
        )
        cursor = self.db.execute("DELETE FROM account_events WHERE at_utc < ?", (cutoff,))
        self.db.commit()
        return cursor.rowcount

    def period_summary(
        self, account_id: int, days: int | None, period_label: str | None = None,
        day: date | None = None,
    ) -> str:
        """Summarize the last `days` days, all history (None), or one calendar `day`."""
        account = self.db.execute(
            "SELECT username, label FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        if not account:
            return "Аккаунт не найден."
        if days is None and day is None:
            counts = self.db.execute(
                "SELECT COUNT(*), SUM(state='online'), SUM(state='offline'), "
                "SUM(CASE WHEN state='offline' AND duration_seconds IS NOT NULL THEN duration_seconds ELSE 0 END), "
                "SUM(CASE WHEN state='offline' AND duration_seconds IS NULL THEN 1 ELSE 0 END), "
                "MAX(CASE WHEN state='offline' THEN duration_seconds END), "
                "AVG(CASE WHEN state='offline' THEN duration_seconds END) "
                "FROM account_events WHERE account_id=?",
                (account_id,),
            ).fetchone()
            label = period_label or "За всё время (сохранённая история)"
        else:
            end = "9999"  # Sorts after every ISO timestamp.
            if day is not None:
                cutoff = local_midnight_utc(day)
                end = local_midnight_utc(day + timedelta(days=1))
            elif period_label == "за сегодня":
                local_midnight = datetime.now(display_timezone()).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                cutoff = local_midnight.astimezone(timezone.utc).isoformat(timespec="seconds")
            else:
                cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
            counts = self.db.execute(
                "SELECT COUNT(*), SUM(state='online'), SUM(state='offline'), "
                "SUM(CASE WHEN state='offline' AND duration_seconds IS NOT NULL THEN duration_seconds ELSE 0 END), "
                "SUM(CASE WHEN state='offline' AND duration_seconds IS NULL THEN 1 ELSE 0 END), "
                "MAX(CASE WHEN state='offline' THEN duration_seconds END), "
                "AVG(CASE WHEN state='offline' THEN duration_seconds END) "
                "FROM account_events WHERE account_id=? AND at_utc>=? AND at_utc<?",
                (account_id, cutoff, end),
            ).fetchone()
            label = period_label or f"За {days} дней"
        account_label = account[1] or f"@{account[0]}"
        known_seconds = int(counts[3] or 0)
        unknown = int(counts[4] or 0)
        longest = int(counts[5] or 0)
        average = int(counts[6] or 0)
        quality_line = (
            f"\nИнтервалов с неизвестной длительностью: {unknown}"
            if self.quality_enabled() else ""
        )
        return (
            f"Сводка {label} — {account_label}\n"
            f"Переходов: {int(counts[0] or 0)} "
            f"(онлайн: {int(counts[1] or 0)}, офлайн: {int(counts[2] or 0)})\n"
            f"Известное суммарное время онлайн: {duration_text(known_seconds)}\n"
            f"Самый долгий известный интервал: {duration_text(longest)}\n"
            f"Средний известный интервал: {duration_text(average)}"
            f"{quality_line}\n"
            "Статистика основана на завершённых наблюдённых интервалах; текущий онлайн-интервал не включён."
        )

    def csv_export(
        self,
        account_id: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> bytes:
        output = io.StringIO(newline="")
        writer = csv.writer(output, delimiter=";")
        writer.writerow([
            "Аккаунт", "Название", "Дата", "Время", "Статус",
            "Длительность онлайн", "Длительность (сек)",
        ])
        query = (
            "SELECT a.username, a.label, e.at_utc, e.state, e.duration_seconds "
            "FROM account_events e JOIN accounts a ON a.id=e.account_id "
        )
        conditions: list[str] = []
        params: list[object] = []
        if account_id is not None:
            conditions.append("e.account_id=?")
            params.append(account_id)
        if start_date is not None:
            start = datetime.fromisoformat(start_date).replace(tzinfo=display_timezone())
            conditions.append("e.at_utc>=?")
            params.append(start.astimezone(timezone.utc).isoformat(timespec="seconds"))
        if end_date is not None:
            end = (datetime.fromisoformat(end_date) + timedelta(days=1)).replace(
                tzinfo=display_timezone()
            )
            conditions.append("e.at_utc<?")
            params.append(end.astimezone(timezone.utc).isoformat(timespec="seconds"))
        if conditions:
            query += "WHERE " + " AND ".join(conditions) + " "
        query += "ORDER BY e.at_utc, e.id"
        for username, label, at, state, seconds in self.db.execute(query, params):
            local_dt = datetime.fromisoformat(at).astimezone(display_timezone())
            status = "Онлайн" if state == "online" else "Офлайн"
            duration = duration_text(seconds) if seconds is not None else (
                "Неизвестно" if state == "offline" else ""
            )
            # Spreadsheet programs may execute formula-like cell values on open.
            safe_username = self._safe_csv_cell(f"@{username}")
            safe_label = self._safe_csv_cell(label or "")
            writer.writerow([
                safe_username, safe_label, local_dt.strftime("%Y-%m-%d"),
                local_dt.strftime("%H:%M:%S"), status, duration,
                seconds if seconds is not None else "",
            ])
        return b"\xef\xbb\xbf" + output.getvalue().encode("utf-8")

    @staticmethod
    def _safe_csv_cell(value: str) -> str:
        if value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + value
        return value

    def deactivate_account(self, account_id: int) -> str | None:
        row = self.db.execute(
            "SELECT username FROM accounts WHERE id=? AND active=1", (account_id,)
        ).fetchone()
        if not row:
            return None
        self.db.execute("UPDATE accounts SET active=0 WHERE id=?", (account_id,))
        self.db.commit()
        return str(row[0])

    def purge_account(self, account_id: int) -> str | None:
        """Erase an account, active or removed, together with everything recorded."""
        row = self.db.execute(
            "SELECT username FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        if not row:
            return None
        with self.db:
            for table in ("account_events", "account_current", "scheduled_report_deliveries"):
                self.db.execute(f"DELETE FROM {table} WHERE account_id=?", (account_id,))
            if (
                self._has_legacy_tables()
                and self.get_setting("legacy_account_id") == str(account_id)
            ):
                self.db.execute("DELETE FROM events")
                self.db.execute("DELETE FROM current_state")
                self.db.execute(
                    "UPDATE app_settings SET value='erased' WHERE key='legacy_account_id'"
                )
            self.db.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        # Free pages and the write-ahead log may still hold old copies of the rows.
        try:
            self.db.execute("VACUUM")
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        except sqlite3.Error as exc:
            log.warning("Не удалось сжать базу после удаления (%s)", type(exc).__name__)
        return str(row[0])

    def removed_accounts(self) -> list[tuple[int, str, int | None, str | None, int, int]]:
        return self.db.execute(
            "SELECT id, username, user_id, label, paused, notifications_enabled FROM accounts "
            "WHERE active=0 ORDER BY username COLLATE NOCASE"
        ).fetchall()

    def set_user_id(self, account_id: int, user_id: int) -> None:
        self.db.execute("UPDATE accounts SET user_id=? WHERE id=?", (user_id, account_id))
        self.db.commit()

    def transition(
        self, account_id: int, new_state: str, at: str
    ) -> tuple[str | None, str | None, bool]:
        if new_state not in ("online", "offline"):
            raise ValueError("unexpected state")
        row = self.db.execute(
            "SELECT state, since_utc, uncertain FROM account_current WHERE account_id=?",
            (account_id,),
        ).fetchone()
        previous_state, previous_since, previous_uncertain = row or ("unknown", None, 0)
        previous_uncertain = bool(previous_uncertain)
        if new_state == previous_state:
            return None, None, False

        duration_seconds = None
        if new_state == "offline" and previous_state == "online" and previous_since and not previous_uncertain:
            duration_seconds = max(
                0,
                int((datetime.fromisoformat(at) - datetime.fromisoformat(previous_since)).total_seconds()),
            )
        self.db.execute(
            "INSERT INTO account_events(account_id, at_utc, state, duration_seconds) "
            "VALUES (?, ?, ?, ?)",
            (account_id, at, new_state, duration_seconds),
        )
        since = at if new_state == "online" else None
        self.db.execute(
            "INSERT INTO account_current(account_id, state, since_utc, uncertain) "
            "VALUES (?, ?, ?, 0) ON CONFLICT(account_id) DO UPDATE SET "
            "state=excluded.state, since_utc=excluded.since_utc, uncertain=0",
            (account_id, new_state, since),
        )
        self.db.commit()
        return previous_state, previous_since, previous_uncertain

    def mark_uncertain(self, account_id: int) -> None:
        self.db.execute(
            "UPDATE account_current SET uncertain=1 WHERE account_id=? AND state='online'",
            (account_id,),
        )
        self.db.commit()

    def event_report(
        self, account_id: int, days: int | None, period_label: str, page: int = 0
    ) -> tuple[str, bool, bool]:
        account = self.db.execute(
            "SELECT username, label FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        if not account:
            return "Аккаунт не найден.", False, False
        where = "WHERE account_id=?"
        params: list[object] = [account_id]
        if days is not None:
            if period_label == "сегодня":
                local_midnight = datetime.now(display_timezone()).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                cutoff = local_midnight.astimezone(timezone.utc).isoformat(timespec="seconds")
            else:
                cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
            where += " AND at_utc>=?"
            params.append(cutoff)
        total = int(self.db.execute(
            f"SELECT COUNT(*) FROM account_events {where}", params
        ).fetchone()[0])
        page_size = 50
        page_count = max(1, (total + page_size - 1) // page_size)
        page = min(max(0, page), page_count - 1)
        rows = self.db.execute(
            f"SELECT at_utc, state, duration_seconds FROM account_events {where} "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, page_size, page * page_size],
        ).fetchall()
        username, label = account
        display = label or f"@{username}"
        lines = [f"События {display} ({period_label}) — страница {page + 1}/{page_count}:"]
        if not rows:
            lines.append("За этот период переходов не зарегистрировано.")
        else:
            for at, state, seconds in reversed(rows):
                lines.append(
                    f"{local_time(at)} — {'онлайн' if state == 'online' else 'офлайн'}"
                )
                if state == "offline":
                    lines.append(
                        f"Был онлайн {duration_text(seconds)}" if seconds is not None
                        else "Длительность неизвестна"
                    )
        if self.quality_enabled():
            lines.append("История может быть неполной, если монитор был отключён или не имел связи.")
        return chr(10).join(lines), page > 0, page + 1 < page_count

    def report(self, account_id: int) -> str:
        account = self.db.execute(
            "SELECT username, label, paused FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        if not account:
            return "Аккаунт не найден."
        username = str(account[0])
        display_name = account[1] or f"@{username}"
        rows = self.db.execute(
            "SELECT at_utc, state, duration_seconds FROM account_events "
            "WHERE account_id=? ORDER BY id DESC LIMIT 20",
            (account_id,),
        ).fetchall()
        lines = [f"Отчёт по аккаунту {display_name} (@{username}):", "Последние наблюдённые переходы:"]
        if not rows:
            lines.append("Пока переходов не зарегистрировано.")
        else:
            for at, state, duration_seconds in reversed(rows):
                lines.append(
                    f"{local_time(at)} — {'в сети' if state == 'online' else 'не в сети'}"
                )
                if state == "offline":
                    lines.append(
                        f"Был онлайн {duration_text(duration_seconds)}"
                        if duration_seconds is not None
                        else "Длительность неизвестна"
                    )

        current = self.db.execute(
            "SELECT state, since_utc, uncertain FROM account_current WHERE account_id=?",
            (account_id,),
        ).fetchone()
        state, since, uncertain = current or ("unknown", None, 0)
        if account[2]:
            lines.append("\nМониторинг на паузе; текущее состояние может быть устаревшим.")
        elif state == "online" and since:
            elapsed = max(
                0,
                int((datetime.now(timezone.utc) - datetime.fromisoformat(since)).total_seconds()),
            )
            qualifier = " (длительность может быть неполной после перезапуска/обрыва)" if uncertain and self.quality_enabled() else ""
            lines.append(
                f"\nСейчас: в сети с {local_time(since)}; прошло {duration_text(elapsed)}{qualifier}."
            )
        elif state == "offline":
            lines.append("\nСейчас: последнее подтверждённое состояние — не в сети.")
        else:
            lines.append("\nСейчас: статус пока неизвестен.")
        return "\n".join(lines)
