"""Inline keyboards of the bot menu."""

from __future__ import annotations

from .store import Store


def account_caption(account: tuple[int, str, int | None, str | None, int, int]) -> str:
    _, username, _, label, paused, notifications_enabled = account
    prefix = f"{label} (@{username})" if label else f"@{username}"
    if paused:
        prefix = f"⏸ {prefix}"
    if not notifications_enabled:
        prefix = f"🔕 {prefix}"
    return prefix


def accounts_keyboard(
    accounts: list[tuple[int, str, int | None, str | None, int, int]], action: str
) -> dict:
    rows = [
        [{"text": account_caption(account)[:64], "callback_data": f"{action}:{account[0]}"}]
        for account in accounts
    ]
    rows.append([{"text": "⬅️ Меню", "callback_data": "menu"}])
    return {"inline_keyboard": rows}


def main_menu() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "📊 Отчёт", "callback_data": "report_menu"}],
            [{"text": "📈 Сводки", "callback_data": "summary_menu"}],
            [{"text": "🟢 Статус мониторинга", "callback_data": "monitor_status"}],
            [{"text": "⚙️ Аккаунты", "callback_data": "manage_menu"}],
            [{"text": "⚙️ Настройки", "callback_data": "settings_menu"}],
            [{"text": "📥 Экспорт CSV", "callback_data": "csv_menu"}],
        ]
    }


def accounts_manage_keyboard(
    accounts: list[tuple[int, str, int | None, str | None, int, int]], page: int = 0
) -> dict:
    page_size = 8
    page = max(0, page)
    pages = max(1, (len(accounts) + page_size - 1) // page_size)
    page = min(page, pages - 1)
    visible = accounts[page * page_size:(page + 1) * page_size]
    rows = [
        [{"text": account_caption(account)[:64], "callback_data": f"manage:{account[0]}"}]
        for account in visible
    ]
    navigation = []
    if page > 0:
        navigation.append({"text": "⬅️", "callback_data": f"manage_page:{page - 1}"})
    if page + 1 < pages:
        navigation.append({"text": "➡️", "callback_data": f"manage_page:{page + 1}"})
    if navigation:
        rows.append(navigation)
    rows.extend([
        [{"text": "🔎 Поиск аккаунта", "callback_data": "account_search"}],
        [{"text": "➕ Добавить аккаунт", "callback_data": "add_account"}],
        [{"text": "🗄 Удалённые аккаунты", "callback_data": "removed_menu"}],
        [{"text": "⬅️ Меню", "callback_data": "menu"}],
    ])
    return {"inline_keyboard": rows}


def settings_keyboard(store: Store) -> dict:
    mode = store.get_setting("schedule_mode", "off")
    schedule = "выкл." if mode == "off" else f"{mode}, {store.get_setting('schedule_time', '09:00')}"
    quiet = "вкл." if store.get_setting("quiet_enabled", "0") == "1" else "выкл."
    zone = store.get_setting("timezone", "system")
    quality = "показывать" if store.quality_enabled() else "скрывать"
    return {
        "inline_keyboard": [
            [{"text": f"🗓 Автоотчёты: {schedule}", "callback_data": "schedule_menu"}],
            [{"text": "🕘 Время и день автоотчётов", "callback_data": "schedule_options"}],
            [{"text": f"🌙 Тихие часы: {quiet}", "callback_data": "quiet_toggle"}],
            [{"text": "🕰 Настроить тихие часы", "callback_data": "quiet_hours_input"}],
            [{"text": f"🌍 Часовой пояс: {zone}", "callback_data": "timezone_input"}],
            [{"text": f"ℹ️ Информация о пропусках: {quality}", "callback_data": "quality_toggle"}],
            [{"text": "⬅️ Меню", "callback_data": "menu"}],
        ]
    }
