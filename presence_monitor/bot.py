"""Bot menu: handling of commands, buttons and text input."""

from __future__ import annotations

import asyncio
from datetime import datetime
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telethon import TelegramClient, types

from .bot_api import bot_call, edit_message, send_document, send_message
from .config import ALLOWED_CHAT_ID, log
from .connection import transport_alive
from .keyboards import (
    account_caption,
    accounts_keyboard,
    accounts_manage_keyboard,
    main_menu,
    settings_keyboard,
)
from .store import Store
from .timeutils import local_time, normalize_clock


def is_owner(chat: dict, sender: dict) -> bool:
    """Accept only the owner's private chat, where the chat ID equals the user ID."""
    return (
        chat.get("type") == "private"
        and chat.get("id") == ALLOWED_CHAT_ID
        and sender.get("id") == ALLOWED_CHAT_ID
    )


async def bot_commands(
    store: Store,
    client: TelegramClient,
    tracked_user_ids: dict[int, int],
    unresolved_accounts: dict[int, str],
) -> None:
    offset = 0
    pending_input: tuple[str, int | None, int] | None = None
    account_search_query = ""

    async def present(message_id: int | None, text: str, keyboard: dict | None = None) -> None:
        if message_id is None:
            await asyncio.to_thread(send_message, text, keyboard)
        else:
            await asyncio.to_thread(edit_message, message_id, text, keyboard)

    async def show_reports(message_id: int | None = None) -> None:
        accounts = store.accounts()
        if not accounts:
            await present(message_id, "Нет добавленных аккаунтов.", main_menu())
            return
        keyboard = accounts_keyboard(accounts, "report")
        keyboard["inline_keyboard"].insert(
            0, [{"text": "Все аккаунты", "callback_data": "report:all"}]
        )
        await present(message_id, "Выбери аккаунт для отчёта:", keyboard)

    async def show_event_page(
        message_id: int, account_id: int, days: int | None,
        period_label: str, page: int = 0,
    ) -> None:
        text, has_previous, has_next = store.event_report(
            account_id, days, period_label, page
        )
        row = []
        if has_previous:
            row.append({
                "text": "⬅️ Предыдущая",
                "callback_data": f"event_page:{page - 1}:{account_id}:{days if days is not None else 'all'}",
            })
        if has_next:
            row.append({
                "text": "Следующая ➡️",
                "callback_data": f"event_page:{page + 1}:{account_id}:{days if days is not None else 'all'}",
            })
        keyboard = {"inline_keyboard": ([row] if row else []) + [[
            {"text": "⬅️ К выбору периода", "callback_data": f"report:{account_id}"}
        ]]}
        await present(message_id, text, keyboard)

    while True:
        try:
            result = await asyncio.to_thread(
                bot_call,
                "getUpdates",
                {"offset": offset, "timeout": 20, "allowed_updates": '["message","callback_query"]'},
                25,
            )
            for update in result.get("result", []):
                offset = max(offset, int(update["update_id"]) + 1)
                callback = update.get("callback_query")
                if callback:
                    callback_message = callback.get("message", {})
                    chat = callback_message.get("chat", {})
                    if not is_owner(chat, callback.get("from", {})):
                        continue
                    message_id = int(callback_message.get("message_id", 0))
                    if not message_id:
                        continue
                    await asyncio.to_thread(bot_call, "answerCallbackQuery", {"callback_query_id": callback["id"]}, 10)
                    data = str(callback.get("data", ""))
                    if data == "menu":
                        await present(message_id, "Меню мониторинга:", main_menu())
                    elif data == "report_menu":
                        await show_reports(message_id)
                    elif data == "report:all":
                        reports = [store.report(account[0]) for account in store.accounts()]
                        text = "\n\n".join(reports) if reports else "Нет добавленных аккаунтов."
                        if len(text) > 4000:
                            text = text[:3950] + "\n… Остальная часть отчёта обрезана."
                        await present(message_id, text, {"inline_keyboard": [[{"text": "⬅️ Меню", "callback_data": "menu"}]]})
                    elif data.startswith("report:"):
                        try:
                            account_id = int(data.split(":", 1)[1])
                        except ValueError:
                            continue
                        keyboard = {"inline_keyboard": [
                            [{"text": "Последние 20", "callback_data": f"event_report:last20:{account_id}"}],
                            [{"text": "Сегодня", "callback_data": f"event_report:1:{account_id}"}],
                            [{"text": "Неделя", "callback_data": f"event_report:7:{account_id}"}],
                            [{"text": "Месяц", "callback_data": f"event_report:30:{account_id}"}],
                            [{"text": "Полгода", "callback_data": f"event_report:182:{account_id}"}],
                            [{"text": "Год", "callback_data": f"event_report:365:{account_id}"}],
                            [{"text": "Всё время", "callback_data": f"event_report:all:{account_id}"}],
                            [{"text": "Свой период…", "callback_data": f"event_custom:{account_id}"}],
                            [{"text": "⬅️ К выбору аккаунта", "callback_data": "report_menu"}],
                        ]}
                        await present(message_id, "Выбери период списка событий:", keyboard)
                    elif data.startswith("event_custom:"):
                        try:
                            account_id = int(data.split(":", 1)[1])
                        except ValueError:
                            continue
                        pending_input = ("history_days", account_id, message_id)
                        await present(message_id, "Введи число дней для списка событий (1–3650).", {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]})
                    elif data.startswith("event_page:"):
                        try:
                            _, page_text, account_id_text, period_text = data.split(":")
                            page = int(page_text)
                            account_id = int(account_id_text)
                            days = None if period_text == "all" else int(period_text)
                        except ValueError:
                            continue
                        if page < 0 or (days is not None and not 1 <= days <= 3650):
                            continue
                        period_label = (
                            "всё время" if days is None else
                            {1: "сегодня", 7: "неделя", 30: "месяц", 182: "полгода", 365: "год"}.get(days, f"последние {days} дней")
                        )
                        await show_event_page(message_id, account_id, days, period_label, page)
                    elif data.startswith("event_report:"):
                        try:
                            _, period, account_id_text = data.split(":")
                            account_id = int(account_id_text)
                        except ValueError:
                            continue
                        if period == "last20":
                            await present(
                                message_id, store.report(account_id),
                                {"inline_keyboard": [[{"text": "⬅️ К выбору периода", "callback_data": f"report:{account_id}"}]]},
                            )
                        elif period == "all":
                            await show_event_page(message_id, account_id, None, "всё время")
                        else:
                            try:
                                days = int(period)
                            except ValueError:
                                continue
                            period_label = {1: "сегодня", 7: "неделя", 30: "месяц", 182: "полгода", 365: "год"}.get(days)
                            if period_label is None:
                                continue
                            await show_event_page(message_id, account_id, days, period_label)
                    elif data == "monitor_status":
                        accounts = store.accounts()
                        statuses = store.account_statuses()
                        paused_count = sum(bool(account[4]) for account in accounts)
                        resolved_ids = set(tracked_user_ids.values())
                        connection = "подключён" if transport_alive(client) else "нет соединения"
                        lines = [
                            f"Связь с Telegram: {connection}",
                            f"Аккаунтов отслеживается: {len(accounts) - paused_count}",
                            f"На паузе: {paused_count}",
                            "",
                            "Последнее зарегистрированное изменение по аккаунтам:",
                        ]
                        for account_id, username, label, paused, state, since, uncertain, last_event in statuses:
                            display = label or f"@{username}"
                            if account_id in unresolved_accounts:
                                detail = "не удалось разрешить аккаунт при запуске"
                            elif account_id not in resolved_ids:
                                detail = "не подключён к наблюдению"
                            elif paused:
                                detail = "пауза"
                            else:
                                state_text = {"online": "онлайн", "offline": "офлайн"}.get(state, "неизвестно")
                                detail = f"последнее состояние: {state_text}"
                                if uncertain:
                                    detail += ", интервал может быть неполным"
                                detail += f"; переход: {local_time(last_event)}"
                            lines.append(f"• {display}: {detail}")
                        lines.append("\nОтсутствие новых переходов не обязательно означает сбой: статус мог не меняться.")
                        if store.quality_enabled():
                            lines.append(store.outage_status())
                        status_text = "\n".join(lines)
                        if len(status_text) > 3900:
                            status_text = status_text[:3850] + "\n… список сокращён; используй поиск в аккаунтах."
                        await present(
                            message_id, status_text,
                            {"inline_keyboard": [[{"text": "⬅️ Меню", "callback_data": "menu"}]]},
                        )
                    elif data == "settings_menu":
                        await present(message_id, "Настройки мониторинга:", settings_keyboard(store))
                    elif data == "schedule_menu":
                        keyboard = {"inline_keyboard": [
                            [{"text": "Не присылать автоотчёты", "callback_data": "schedule_mode:off"}],
                            [{"text": "Каждый день", "callback_data": "schedule_mode:daily"}],
                            [{"text": "Раз в неделю", "callback_data": "schedule_mode:weekly"}],
                            [{"text": "⬅️ Настройки", "callback_data": "settings_menu"}],
                        ]}
                        await present(message_id, "Выбери расписание автоотчётов:", keyboard)
                    elif data.startswith("schedule_mode:"):
                        mode = data.split(":", 1)[1]
                        if mode not in ("off", "daily", "weekly"):
                            continue
                        store.set_setting("schedule_mode", mode)
                        await present(message_id, "Расписание сохранено.", settings_keyboard(store))
                    elif data == "schedule_options":
                        weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
                        rows = [[{"text": f"День недели: {weekdays[int(store.get_setting('schedule_weekday', '0'))]}", "callback_data": "schedule_weekday_menu"}],
                                [{"text": "Изменить время", "callback_data": "schedule_time_input"}],
                                [{"text": "⬅️ Настройки", "callback_data": "settings_menu"}]]
                        await present(message_id, "Настройки автоотчётов:", {"inline_keyboard": rows})
                    elif data == "schedule_weekday_menu":
                        days = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
                        keyboard = {"inline_keyboard": [[{"text": day, "callback_data": f"schedule_weekday:{index}"}] for index, day in enumerate(days)] + [[{"text": "⬅️ Назад", "callback_data": "schedule_options"}]]}
                        await present(message_id, "Выбери день еженедельной сводки:", keyboard)
                    elif data.startswith("schedule_weekday:"):
                        try:
                            weekday = int(data.split(":", 1)[1])
                        except ValueError:
                            continue
                        if weekday not in range(7):
                            continue
                        store.set_setting("schedule_weekday", str(weekday))
                        await present(message_id, "День сохранён.", settings_keyboard(store))
                    elif data == "schedule_time_input":
                        pending_input = ("schedule_time", None, message_id)
                        await present(message_id, "Введи время автоотчёта в формате ЧЧ:ММ (например, 09:00).", {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]})
                    elif data == "quiet_toggle":
                        enabled = store.get_setting("quiet_enabled", "0") != "1"
                        store.set_setting("quiet_enabled", "1" if enabled else "0")
                        await present(message_id, "Тихие часы включены." if enabled else "Тихие часы выключены.", settings_keyboard(store))
                    elif data == "quiet_hours_input":
                        pending_input = ("quiet_hours", None, message_id)
                        await present(message_id, "Введи интервал тихих часов, например 22:00-08:00.", {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]})
                    elif data == "timezone_input":
                        pending_input = ("timezone", None, message_id)
                        await present(message_id, "Введи часовой пояс (например, Europe/Helsinki, Europe/Moscow или UTC). Для часового пояса компьютера введи system.", {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]})
                    elif data == "quality_toggle":
                        enabled = not store.quality_enabled()
                        store.set_setting("show_quality", "1" if enabled else "0")
                        await present(message_id, "Предупреждения о пропусках включены." if enabled else "Предупреждения скрыты; внутренний учёт пропусков продолжается.", settings_keyboard(store))
                    elif data == "manage_menu":
                        account_search_query = ""
                        await present(
                            message_id,
                            "Выбери аккаунт для настройки:",
                            accounts_manage_keyboard(store.accounts()),
                        )
                    elif data.startswith("manage_page:"):
                        try:
                            page = int(data.split(":", 1)[1])
                        except ValueError:
                            continue
                        matches = store.search_accounts(account_search_query) if account_search_query else store.accounts()
                        await present(
                            message_id,
                            f"Результаты поиска «{account_search_query}»:" if account_search_query else "Выбери аккаунт для настройки:",
                            accounts_manage_keyboard(matches, page),
                        )
                    elif data == "account_search":
                        pending_input = ("account_search", None, message_id)
                        await present(
                            message_id,
                            "Введи часть @username или имени аккаунта:",
                            {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]},
                        )
                    elif data.startswith("manage:"):
                        try:
                            account_id = int(data.split(":", 1)[1])
                        except ValueError:
                            continue
                        account = next((item for item in store.accounts() if item[0] == account_id), None)
                        if not account:
                            await present(message_id, "Аккаунт не найден.", accounts_manage_keyboard(store.accounts()))
                            continue
                        action_text = "▶️ Возобновить" if account[4] else "⏸ Пауза"
                        notification_text = "🔕 Выключить уведомления" if account[5] else "🔔 Включить уведомления"
                        keyboard = {"inline_keyboard": [
                            [{"text": action_text, "callback_data": f"{'resume' if account[4] else 'pause'}:{account_id}"}],
                            [{"text": notification_text, "callback_data": f"{'notifications_off' if account[5] else 'notifications_on'}:{account_id}"}],
                            [{"text": "✏️ Изменить имя", "callback_data": f"rename:{account_id}"}],
                            [{"text": "🗑 Удалить", "callback_data": f"remove_ask:{account_id}"}],
                            [{"text": "⬅️ К аккаунтам", "callback_data": "manage_menu"}],
                        ]}
                        await present(message_id, f"Настройки: {account_caption(account)}", keyboard)
                    elif data.startswith("notifications_off:") or data.startswith("notifications_on:"):
                        action, value = data.split(":", 1)
                        try:
                            account_id = int(value)
                        except ValueError:
                            continue
                        enabled = action == "notifications_on"
                        store.set_notifications_enabled(account_id, enabled)
                        status_text = (
                            "Уведомления отключены; наблюдение продолжается."
                            if not enabled
                            else "Уведомления включены."
                        )
                        await present(message_id, status_text, accounts_manage_keyboard(store.accounts()))
                    elif data.startswith("pause:") or data.startswith("resume:"):
                        action, value = data.split(":", 1)
                        try:
                            account_id = int(value)
                        except ValueError:
                            continue
                        paused = action == "pause"
                        store.set_paused(account_id, paused)
                        await present(
                            message_id,
                            "Мониторинг приостановлен. История сохранена."
                            if paused else "Мониторинг возобновлён; длительность текущего интервала начнётся заново после обновления.",
                            accounts_manage_keyboard(store.accounts()),
                        )
                    elif data.startswith("rename:"):
                        try:
                            account_id = int(data.split(":", 1)[1])
                        except ValueError:
                            continue
                        pending_input = ("rename", account_id, message_id)
                        await present(
                            message_id,
                            "Пришли новое имя для аккаунта или нажми отмену.",
                            {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]},
                        )
                    elif data == "summary_menu":
                        await present(
                            message_id,
                            "Выбери аккаунт для сводки:",
                            accounts_keyboard(store.accounts(), "summary_account"),
                        )
                    elif data.startswith("summary_account:"):
                        try:
                            account_id = int(data.split(":", 1)[1])
                        except ValueError:
                            continue
                        keyboard = {"inline_keyboard": [
                            [{"text": "За сегодня", "callback_data": f"summary:1:{account_id}"}],
                            [{"text": "За неделю", "callback_data": f"summary:7:{account_id}"}],
                            [{"text": "За месяц", "callback_data": f"summary:30:{account_id}"}],
                            [{"text": "За полгода", "callback_data": f"summary:182:{account_id}"}],
                            [{"text": "За год", "callback_data": f"summary:365:{account_id}"}],
                            [{"text": "За всё время", "callback_data": f"summary:all:{account_id}"}],
                            [{"text": "Свой период…", "callback_data": f"summary_custom:{account_id}"}],
                            [{"text": "⬅️ Меню", "callback_data": "menu"}],
                        ]}
                        await present(message_id, "Сводка — выбери период:", keyboard)
                    elif data.startswith("summary_custom:"):
                        try:
                            account_id = int(data.split(":", 1)[1])
                        except ValueError:
                            continue
                        pending_input = ("summary_days", account_id, message_id)
                        await present(
                            message_id,
                            "Введи число дней для сводки (от 1 до 3650).",
                            {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]},
                        )
                    elif data.startswith("summary:"):
                        try:
                            _, period, account_id_text = data.split(":")
                            account_id = int(account_id_text)
                        except ValueError:
                            continue
                        if period == "all":
                            days, label = None, "за всё время (сохранённая история)"
                        else:
                            try:
                                days = int(period)
                            except ValueError:
                                continue
                            labels = {1: "за сегодня", 7: "за неделю", 30: "за месяц (30 дней)", 182: "за полгода (182 дня)", 365: "за год (365 дней)"}
                            if days not in labels:
                                continue
                            label = labels[days]
                        await present(
                            message_id,
                            store.period_summary(account_id, days, label),
                            {"inline_keyboard": [[{"text": "⬅️ К выбору аккаунта", "callback_data": "summary_menu"}]]},
                        )
                    elif data == "csv_menu":
                        accounts = store.accounts()
                        keyboard = accounts_keyboard(accounts, "csv")
                        if accounts:
                            keyboard["inline_keyboard"].insert(0, [{"text": "Все аккаунты", "callback_data": "csv:all"}])
                            await present(message_id, "Выбери аккаунт для экспорта:", keyboard)
                        else:
                            await present(message_id, "Нет аккаунтов для экспорта.", main_menu())
                    elif data == "csv:all" or data.startswith("csv:"):
                        target = data.split(":", 1)[1]
                        if target != "all":
                            try:
                                int(target)
                            except ValueError:
                                continue
                        await present(message_id, "Выбери период экспорта:", {
                            "inline_keyboard": [
                                [{"text": "Вся сохранённая история", "callback_data": f"csv_export:{target}"}],
                                [{"text": "Задать даты…", "callback_data": f"csv_range:{target}"}],
                                [{"text": "⬅️ К выбору аккаунта", "callback_data": "csv_menu"}],
                            ]
                        })
                    elif data.startswith("csv_export:"):
                        target = data.split(":", 1)[1]
                        account_id = None if target == "all" else int(target)
                        content = store.csv_export(account_id)
                        filename = f"presence_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
                        await present(message_id, "CSV сформирован и отправляется файлом.", main_menu())
                        await asyncio.to_thread(send_document, content, filename, "Экспорт истории статусов")
                    elif data.startswith("csv_range:"):
                        target = data.split(":", 1)[1]
                        try:
                            account_id = None if target == "all" else int(target)
                        except ValueError:
                            continue
                        pending_input = ("csv_range", account_id, message_id)
                        await present(
                            message_id,
                            "Введи даты начала и конца включительно в формате ГГГГ-ММ-ДД ГГГГ-ММ-ДД (например, 2026-01-01 2026-01-31).",
                            {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]},
                        )
                    elif data == "add_account":
                        pending_input = ("add", None, message_id)
                        await present(
                            message_id,
                            "Пришли @username аккаунта для добавления или нажми отмену.",
                            {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]},
                        )
                    elif data == "remove_menu":
                        accounts = store.accounts()
                        if accounts:
                            await present(
                                message_id,
                                "Выбери аккаунт для удаления из мониторинга (история сохранится):",
                                accounts_keyboard(accounts, "remove"),
                            )
                        else:
                            await present(message_id, "Нет добавленных аккаунтов.", main_menu())
                    elif data == "removed_menu":
                        removed = store.removed_accounts()
                        await present(
                            message_id,
                            "Наблюдение прекращено, но история хранится. Выбери аккаунт, чтобы стереть её:"
                            if removed else "Удалённых аккаунтов с сохранённой историей нет.",
                            accounts_keyboard(removed, "purge_ask"),
                        )
                    elif data.startswith("remove_ask:"):
                        account_id = int(data.split(":", 1)[1])
                        await present(message_id, "Как удалить аккаунт?", {"inline_keyboard": [
                            [{"text": "Прекратить наблюдение, историю оставить", "callback_data": f"remove:{account_id}"}],
                            [{"text": "🗑 Удалить вместе с историей", "callback_data": f"purge_ask:{account_id}"}],
                            [{"text": "Отмена", "callback_data": "cancel_input"}],
                        ]})
                    elif data.startswith("purge_ask:"):
                        account_id = int(data.split(":", 1)[1])
                        account = next(
                            (item for item in store.accounts(active_only=False) if item[0] == account_id), None
                        )
                        if not account:
                            await present(message_id, "Аккаунт не найден.", main_menu())
                            continue
                        await present(
                            message_id,
                            f"Удалить {account_caption(account)} и всю его историю из базы? Отменить это будет нельзя.",
                            {"inline_keyboard": [
                                [{"text": "Да, удалить навсегда", "callback_data": f"purge:{account_id}"}],
                                [{"text": "Отмена", "callback_data": "cancel_input"}],
                            ]},
                        )
                    elif data.startswith("purge:"):
                        account_id = int(data.split(":", 1)[1])
                        pending_input = None
                        username = store.purge_account(account_id)
                        unresolved_accounts.pop(account_id, None)
                        for user_id, tracked_account_id in list(tracked_user_ids.items()):
                            if tracked_account_id == account_id:
                                del tracked_user_ids[user_id]
                        await present(
                            message_id,
                            f"Аккаунт @{username} и его история удалены из базы. "
                            "Сообщения и CSV в этом чате, а также записи в monitor.log остаются — при необходимости удали их вручную."
                            if username else "Аккаунт не найден.",
                            main_menu(),
                        )
                    elif data.startswith("remove:"):
                        try:
                            account_id = int(data.split(":", 1)[1])
                        except ValueError:
                            continue
                        username = store.deactivate_account(account_id)
                        unresolved_accounts.pop(account_id, None)
                        for user_id, tracked_account_id in list(tracked_user_ids.items()):
                            if tracked_account_id == account_id:
                                del tracked_user_ids[user_id]
                        message = f"Аккаунт @{username} удалён из мониторинга. История сохранена." if username else "Аккаунт не найден."
                        await present(message_id, message, main_menu())
                    elif data == "cancel_input":
                        pending_input = None
                        await present(message_id, "Действие отменено.", main_menu())
                    continue

                message = update.get("message", {})
                chat = message.get("chat", {})
                if not is_owner(chat, message.get("from", {})):
                    continue
                raw_text = (message.get("text") or "").strip()
                parts = raw_text.split()
                command = parts[0].split("@", 1)[0] if parts else ""
                if command == "/cancel" and pending_input:
                    _, _, prompt_message_id = pending_input
                    pending_input = None
                    await present(prompt_message_id, "Действие отменено.", main_menu())
                elif pending_input and raw_text and not raw_text.startswith("/"):
                    action, account_id, prompt_message_id = pending_input
                    if action == "csv_range":
                        date_parts = raw_text.split()
                        try:
                            if len(date_parts) != 2:
                                raise ValueError
                            start_date = datetime.strptime(date_parts[0], "%Y-%m-%d").date()
                            end_date = datetime.strptime(date_parts[1], "%Y-%m-%d").date()
                            if start_date.isoformat() != date_parts[0] or end_date.isoformat() != date_parts[1]:
                                raise ValueError
                            if end_date < start_date or (end_date - start_date).days > 3650:
                                raise ValueError
                        except ValueError:
                            await present(
                                prompt_message_id,
                                "Неверный диапазон. Введи две даты ГГГГ-ММ-ДД; конец должен быть не раньше начала, диапазон — не более 10 лет.",
                                {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]},
                            )
                            continue
                        pending_input = None
                        content = store.csv_export(
                            account_id, start_date.isoformat(), end_date.isoformat()
                        )
                        filename = f"presence_{start_date:%Y%m%d}_{end_date:%Y%m%d}.csv"
                        await present(prompt_message_id, "CSV за выбранный период сформирован.", main_menu())
                        await asyncio.to_thread(
                            send_document, content, filename, "Экспорт истории статусов за период"
                        )
                    elif action in ("summary_days", "history_days"):
                        try:
                            days = int(raw_text)
                            if not 1 <= days <= 3650:
                                raise ValueError
                        except ValueError:
                            await present(
                                prompt_message_id,
                                "Введи целое число дней от 1 до 3650.",
                                {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]},
                            )
                            continue
                        pending_input = None
                        assert account_id is not None
                        if action == "summary_days":
                            result_text = store.period_summary(account_id, days, f"за {days} дней")
                            back_callback = "summary_menu"
                            back_text = "⬅️ К выбору аккаунта"
                        else:
                            await show_event_page(
                                prompt_message_id, account_id, days,
                                f"последние {days} дней",
                            )
                            continue
                        await present(
                            prompt_message_id,
                            result_text,
                            {"inline_keyboard": [[{"text": back_text, "callback_data": back_callback}]]},
                        )
                    elif action == "account_search":
                        account_search_query = raw_text.strip()[:48]
                        pending_input = None
                        matches = store.search_accounts(account_search_query)
                        text = f"Результаты поиска «{account_search_query}»:" if matches else "Совпадений не найдено. Попробуй другой запрос."
                        await present(prompt_message_id, text, accounts_manage_keyboard(matches))
                    elif action in ("schedule_time", "quiet_hours", "timezone"):
                        value = raw_text.strip()
                        valid = False
                        if action == "schedule_time":
                            try:
                                store.set_setting("schedule_time", normalize_clock(value))
                                valid = True
                            except ValueError:
                                valid = False
                        elif action == "quiet_hours":
                            try:
                                quiet_start, quiet_end = map(normalize_clock, value.split("-"))
                                store.set_setting("quiet_start", quiet_start)
                                store.set_setting("quiet_end", quiet_end)
                                valid = True
                            except ValueError:
                                valid = False
                        else:
                            try:
                                if value != "system":
                                    ZoneInfo(value)
                                valid = True
                                store.set_setting("timezone", value)
                            except (ZoneInfoNotFoundError, ValueError):
                                valid = False
                        if not valid:
                            prompts = {
                                "schedule_time": "Неверное время. Введи ЧЧ:ММ, например 09:00.",
                                "quiet_hours": "Неверный интервал. Введи, например 22:00-08:00.",
                                "timezone": "Часовой пояс не найден. Введи IANA-название, например Europe/Helsinki, или system.",
                            }
                            await present(prompt_message_id, prompts[action], {"inline_keyboard": [[{"text": "Отмена", "callback_data": "cancel_input"}]]})
                            continue
                        pending_input = None
                        await present(prompt_message_id, "Настройка сохранена.", settings_keyboard(store))
                    else:
                        pending_input = None
                        if action == "add":
                            username = raw_text.split()[0]
                            try:
                                entity = await asyncio.wait_for(client.get_entity(username), 30)
                                if not isinstance(entity, types.User):
                                    raise ValueError("Это не пользовательский аккаунт Telegram")
                                new_account_id = store.add_account(username, entity.id)
                                tracked_user_ids[entity.id] = new_account_id
                                unresolved_accounts.pop(new_account_id, None)
                                response = f"Аккаунт @{store.normalize_username(username)} добавлен в мониторинг."
                                if store.is_paused(new_account_id):
                                    response += " Сейчас он на паузе — возобновить можно в меню «Аккаунты»."
                            except Exception as exc:
                                log.warning("Не удалось добавить аккаунт (%s)", type(exc).__name__)
                                response = "Не удалось найти или добавить аккаунт. Проверь @username и доступность его статуса."
                        else:
                            try:
                                assert account_id is not None
                                store.set_label(account_id, raw_text)
                                response = "Имя аккаунта сохранено."
                            except (ValueError, AssertionError):
                                response = "Не удалось сохранить имя: оно не должно быть пустым."
                        await present(prompt_message_id, response, main_menu())
                elif command == "/menu":
                    pending_input = None
                    await asyncio.to_thread(send_message, "Меню мониторинга:", main_menu())
                elif command == "/report":
                    await show_reports()
                elif command == "/start":
                    await asyncio.to_thread(send_message, "Монитор работает.", main_menu())
        except (HTTPError, URLError, TimeoutError, OSError, RuntimeError) as exc:
            log.warning("Ошибка Bot API (%s); повтор через 5 секунд", type(exc).__name__)
            await asyncio.sleep(5)
