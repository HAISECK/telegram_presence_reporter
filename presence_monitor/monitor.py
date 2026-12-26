"""Presence observation, scheduled reports and application startup."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta

from telethon import TelegramClient, events, functions, types

from .bot import bot_commands
from .bot_api import send_message
from .config import API_HASH, API_ID, DB_PATH, HISTORY_RETENTION_DAYS, SESSION_PATH, log
from .connection import ConnectionTracker, connection_generation, transport_alive
from .store import Store
from .timeutils import display_timezone, duration_text, local_time, utc_now


async def main() -> None:
    store = Store(DB_PATH)
    deleted = store.cleanup_history()
    log.info("Автоочистка истории старше %s дней: удалено записей %s", HISTORY_RETENTION_DAYS, deleted)
    # Keep retrying for as long as an outage lasts instead of exiting.
    client = TelegramClient(
        str(SESSION_PATH), API_ID, API_HASH, connection_retries=None, retry_delay=5
    )
    await client.start()
    # Close an outage left open if the previous run stopped while disconnected.
    store.finish_connection_outage(utc_now())
    tracker = ConnectionTracker(store, transport_alive(client), connection_generation(client))
    tracked_user_ids: dict[int, int] = {}
    unresolved_accounts: dict[int, str] = {}
    for account_id, username, stored_user_id, _, _paused, _notifications_enabled in store.accounts():
        try:
            try:
                entity = await client.get_entity(username)
            except Exception:
                if stored_user_id is None:
                    raise
                entity = await client.get_entity(stored_user_id)
            if not isinstance(entity, types.User):
                log.warning("Пропущен аккаунт @%s: сущность не является пользователем", username)
                unresolved_accounts[account_id] = "Сущность не является пользователем"
                continue
            store.set_user_id(account_id, entity.id)
            tracked_user_ids[entity.id] = account_id
        except Exception as exc:
            log.warning("Не удалось загрузить аккаунт @%s (%s)", username, type(exc).__name__)
            unresolved_accounts[account_id] = type(exc).__name__
    resolved_count = len(set(tracked_user_ids.values()))
    active_count = len(store.accounts())
    unresolved_count = len(unresolved_accounts)
    log.info(
        "Подключено; доступно аккаунтов: %s из %s; не разрешено: %s",
        resolved_count, active_count, unresolved_count,
    )

    try:
        await client(functions.account.UpdateStatusRequest(offline=True))
    except Exception as exc:
        log.warning("Не удалось запросить offline-статус (%s)", type(exc).__name__)

    @client.on(events.Raw)
    async def on_raw(update):
        if not isinstance(update, types.UpdateUserStatus):
            return
        account_id = tracked_user_ids.get(update.user_id)
        if account_id is None or store.is_paused(account_id):
            return
        if isinstance(update.status, types.UserStatusOnline):
            state = "online"
        elif isinstance(update.status, types.UserStatusOffline):
            state = "offline"
        else:
            return

        at = utc_now()
        # Notice a quick reconnection before this update closes an interval.
        tracker.observe(transport_alive(client), connection_generation(client), at)
        previous, previous_since, was_uncertain = store.transition(account_id, state, at)
        if previous is None:
            return
        account = next((row for row in store.accounts() if row[0] == account_id), None)
        username = account[1] if account else str(update.user_id)
        display_name = (account[3] or f"@{username}") if account else username
        if state == "online":
            text = f"{display_name}: Аккаунт в сети ({local_time(at)})"
        else:
            duration = "длительность неизвестна"
            if previous == "online" and previous_since and not was_uncertain:
                seconds = max(
                    0,
                    int((datetime.fromisoformat(at) - datetime.fromisoformat(previous_since)).total_seconds()),
                )
                duration = f"был онлайн {duration_text(seconds)}"
            text = f"{display_name}: Аккаунт не в сети ({local_time(at)})\n{duration}"
        log.info("Получен переход статуса для @%s: %s", username, state)
        if store.notifications_allowed_now(account_id):
            try:
                await asyncio.to_thread(send_message, text)
            except Exception as exc:
                log.warning("Не удалось отправить уведомление (%s)", type(exc).__name__)

    async def maintain_connection_state() -> None:
        last_offline_request = time.monotonic()
        last_cleanup = last_offline_request
        while True:
            await asyncio.sleep(1)
            connected = transport_alive(client)
            tracker.observe(connected, connection_generation(client), utc_now())
            for notice in tracker.take_notices():
                if not store.quality_enabled():
                    continue
                if notice == "lost":
                    try:
                        await asyncio.to_thread(
                            send_message,
                            "⚠️ Потеряна связь с Telegram. Некоторые изменения статусов могли быть пропущены.",
                        )
                    except Exception as exc:
                        log.warning("Не удалось отправить уведомление о потере связи (%s)", type(exc).__name__)
                else:
                    try:
                        await asyncio.to_thread(
                            send_message,
                            "✅ Связь с Telegram восстановлена. Наблюдение продолжается.",
                        )
                    except Exception as exc:
                        log.warning("Не удалось отправить уведомление о восстановлении связи (%s)", type(exc).__name__)
            if time.monotonic() - last_cleanup >= 86400:
                deleted = store.cleanup_history()
                log.info("Автоочистка истории: удалено записей %s", deleted)
                last_cleanup = time.monotonic()
            if connected and time.monotonic() - last_offline_request >= 60:
                last_offline_request = time.monotonic()
                try:
                    # Without a timeout the request would wait out a whole outage.
                    await asyncio.wait_for(
                        client(functions.account.UpdateStatusRequest(offline=True)), 15
                    )
                except Exception as exc:
                    log.warning("Не удалось обновить offline-статус (%s)", type(exc).__name__)

    async def scheduled_reports_loop() -> None:
        while True:
            now = datetime.now(display_timezone())
            mode = store.get_setting("schedule_mode", "off")
            scheduled_time = store.get_setting("schedule_time", "09:00")
            scheduled_marker = None
            report_day = None
            if mode == "daily" and now.strftime("%H:%M") >= scheduled_time:
                scheduled_marker = f"daily:{now.date().isoformat()}"
                # Report the last complete day: today has only just begun.
                report_day = now.date() - timedelta(days=1)
                days, label = 1, f"за вчера ({report_day.isoformat()})"
            elif (
                mode == "weekly"
                and now.weekday() == int(store.get_setting("schedule_weekday", "0"))
                and now.strftime("%H:%M") >= scheduled_time
            ):
                iso = now.isocalendar()
                scheduled_marker = f"weekly:{iso.year}-W{iso.week:02d}"
                days, label = 7, "за неделю"

            retry_after = store.get_setting("schedule_retry_after", "")
            retry_ready = not retry_after or datetime.fromisoformat(retry_after) <= now
            if (
                scheduled_marker
                and store.get_setting("schedule_last_sent") != scheduled_marker
                and retry_ready
            ):
                failed = False
                for account in store.accounts():
                    if store.scheduled_report_sent(scheduled_marker, account[0]):
                        continue
                    try:
                        report_text = store.period_summary(account[0], days, label, report_day)
                        await asyncio.to_thread(send_message, report_text)
                        store.mark_scheduled_report_sent(scheduled_marker, account[0])
                    except Exception as exc:
                        failed = True
                        log.warning("Не удалось отправить автоотчёт (%s)", type(exc).__name__)
                        break
                if failed:
                    store.set_setting(
                        "schedule_retry_after",
                        (now + timedelta(minutes=5)).isoformat(timespec="seconds"),
                    )
                else:
                    store.set_setting("schedule_last_sent", scheduled_marker)
                    store.set_setting("schedule_retry_after", "")
                    store.cleanup_scheduled_deliveries()
            await asyncio.sleep(20)

    try:
        startup_text = f"Монитор запущен. Доступно аккаунтов: {resolved_count} из {active_count}."
        if unresolved_accounts:
            unresolved_names = [
                f"@{account[1]}" for account in store.accounts()
                if account[0] in unresolved_accounts
            ]
            startup_text += "\nНе удалось подключить: " + ", ".join(unresolved_names[:20])
            if len(unresolved_names) > 20:
                startup_text += f" и ещё {len(unresolved_names) - 20}"
            startup_text += "\nПроверь username, доступность аккаунта и приватность статуса."
        send_message(
            startup_text,
            {"inline_keyboard": [[{"text": "☰ Меню", "callback_data": "menu"}]]},
        )
    except Exception as exc:
        log.warning("Не удалось отправить стартовое уведомление (%s)", type(exc).__name__)

    await asyncio.gather(
        client.run_until_disconnected(),
        bot_commands(store, client, tracked_user_ids, unresolved_accounts),
        maintain_connection_state(),
        scheduled_reports_loop(),
    )
