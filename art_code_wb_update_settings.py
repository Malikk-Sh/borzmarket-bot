#!/usr/bin/env python3
"""Собирает и устанавливает ART_CODE_WB 10.0.20 из пакета 10.0.19."""

import argparse
import ast
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

VERSION = "10.0.20"
SETTINGS = r'''"""Настройки публикации ART_CODE_WB."""

from __future__ import annotations

import html
import secrets
import sqlite3
import time
from dataclasses import dataclass

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageOriginChannel

from delivery import parse_channel


@dataclass(frozen=True)
class Channel:
    id: int
    title: str
    username: str


def init(store):
    store.conn.executescript("""
        CREATE TABLE IF NOT EXISTS publication_preferences (
            name TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS publication_channels (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            username TEXT NOT NULL,
            changed_at INTEGER NOT NULL
        );
    """)


def load(store, fallback_channel, fallback_auto):
    values = dict(store.conn.execute("SELECT name, value FROM publication_preferences"))
    return (parse_channel(values["channel"]) if "channel" in values else fallback_channel,
            values["autopost"] == "1" if "autopost" in values else fallback_auto)


def write(db, key, value):
    db.execute(
        "INSERT INTO publication_preferences(name, value) VALUES (?, ?) "
        "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def remember(db, channel):
    db.execute("""
        INSERT INTO publication_channels(id, title, username, changed_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET title=excluded.title, username=excluded.username,
                                     changed_at=excluded.changed_at
        """, (channel.id, channel.title, channel.username, int(time.time())))


def channels(store):
    rows = store.conn.execute(
        "SELECT id, title, username FROM publication_channels ORDER BY changed_at DESC, id"
    ).fetchall()
    return [Channel(*row) for row in rows]


def describe(channel):
    suffix = f"@{channel.username}" if channel.username else str(channel.id)
    return f"{html.escape(channel.title)} · <code>{html.escape(suffix)}</code>"


def lookup_text(store, value):
    if not value.startswith(("@", "https://", "http://", "t.me/")) and not value.lstrip("-").isdigit():
        folded = value.casefold()
        matches = [channel.id for channel in channels(store) if channel.title.casefold() == folded]
        if len(matches) > 1:
            raise ValueError("Есть несколько каналов с таким названием. Выберите канал кнопкой или укажите @username либо ID.")
        if matches:
            return matches[0]
    result = parse_channel(value)
    if result is None:
        raise ValueError("Укажите @username, ссылку t.me или ID канала. Для закрытого канала можно переслать пост.")
    return result


def as_channel(chat):
    return Channel(chat.id, chat.title or str(chat.id), chat.username or "")


def may_post(member):
    return member.status == "creator" or (
        member.status == "administrator" and bool(getattr(member, "can_post_messages", False))
    )


async def verify(bot, destination):
    try:
        chat = await bot.get_chat(destination, request_timeout=12)
        if chat.type != "channel":
            raise ValueError("По этому адресу найден чат. Выберите канал.")
        member = await bot.get_chat_member(chat.id, bot.id, request_timeout=12)
    except (TelegramAPIError, TimeoutError, OSError) as exc:
        raise ValueError("Telegram не подтвердил доступ. Проверьте адрес и добавьте бота в администраторы канала.") from exc
    if not may_post(member):
        raise ValueError("Дайте боту право «Публикация сообщений» в этом канале.")
    return as_channel(chat)


def switch(store, channel, previous):
    """Закрепляет подтверждённый канал по ID. Очередь остаётся разделённой по каналам."""
    with store.conn:
        remember(store.conn, channel)
        write(store.conn, "channel", str(channel.id))
        # Старая очередь могла хранить публичный адрес вместо ID. Меняем только
        # адрес только что подтверждённого канала, чтобы его записи не пропали.
        if channel.username:
            store.conn.execute(
                "UPDATE drafts SET destination=? WHERE state='queued' AND lower(destination)=?",
                (str(channel.id), f"@{channel.username.casefold()}"),
            )
        if str(previous).casefold() != str(channel.id):
            # Старое превью требует повторного открытия после смены получателя.
            store.conn.execute("UPDATE drafts SET revision=revision+1 WHERE state='draft'")


def button(title, call):
    return InlineKeyboardButton(text=title, callback_data="pub:" + call)


def markup(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def make_router(is_admin, setting_state, apply_state, clear_editor, navigation_words):
    panel = Router(name="publication-settings")
    waiting = {}
    confirmations = {}
    auto_confirmations = {}

    def admin_private(message):
        return (message and message.chat.type == "private" and message.from_user
                and is_admin(message.from_user.id))

    def can_capture(message):
        if not admin_private(message) or message.from_user.id not in waiting:
            return False
        if message.text and (message.text.startswith("/") or message.text in navigation_words):
            waiting.pop(message.from_user.id, None)
            return False
        return True

    def screen(store):
        destination, auto = setting_state()
        saved = next((item for item in channels(store) if item.id == destination or (
            item.username and str(destination).casefold() == "@" + item.username.casefold()
        )), None)
        current = describe(saved) if saved else html.escape(str(destination or "Не выбран"))
        rows = [
            [button("✏️ Ввести канал", "input"), button("🔎 Проверить доступ", "check")],
        ]
        for item in channels(store)[:8]:
            suffix = f"@{item.username}" if item.username else str(item.id)
            rows.append([button(f"{item.title[:35]} · {suffix}", f"pick:{item.id}")])
        rows.extend([
            [button("📝 Отключить автопубликацию" if auto else "⚡ Включить автопубликацию", "auto")],
            [InlineKeyboardButton(text="‹ Меню", callback_data="bm:home")],
        ])
        flag = "включена" if auto else "выключена"
        text = (f"<b>⚙️ Настройки</b>\n\nКанал: {current}\n"
                f"Автопубликация одиночных товаров: <b>{flag}</b>\n\n"
                "Очередь закреплена за каналами. Публикуется очередь выбранного канала.")
        return text, markup(rows)

    async def show(bot, chat_id, store):
        text, keyboard = screen(store)
        await bot.send_message(chat_id, text, reply_markup=keyboard)

    async def candidate(bot, store, user_id, chat_id, target):
        nonce = secrets.token_hex(6)
        confirmations[user_id] = (nonce, None, setting_state()[0], time.monotonic() + 300)
        try:
            channel = await verify(bot, target)
        except ValueError as exc:
            if confirmations.get(user_id, (None,))[0] == nonce:
                confirmations.pop(user_id, None)
                await bot.send_message(chat_id, str(exc))
            return
        record = confirmations.get(user_id)
        if not record or record[0] != nonce:
            return
        with store.conn:
            remember(store.conn, channel)
        confirmations[user_id] = (nonce, channel, record[2], record[3])
        waiting.pop(user_id, None)
        await bot.send_message(chat_id, f"Выбрать канал {describe(channel)}?",
                               reply_markup=markup([[button("✅ Сделать активным", "set:" + nonce)],
                                                    [button("‹ Настройки", "open")]]))

    @panel.message(Command("settings"), F.chat.type == "private")
    async def settings_command(message, bot, store):
        if not admin_private(message):
            return
        user_id = message.from_user.id
        waiting.pop(user_id, None)
        confirmations.pop(user_id, None)
        clear_editor(user_id, message.chat.id)
        await show(bot, message.chat.id, store)

    @panel.my_chat_member(F.chat.type == "channel")
    async def learn_membership(event, store):
        with store.conn:
            if may_post(event.new_chat_member):
                remember(store.conn, as_channel(event.chat))
            else:
                store.conn.execute("DELETE FROM publication_channels WHERE id=?", (event.chat.id,))

    @panel.message(can_capture)
    async def respond(message, bot, store):
        user_id = message.from_user.id
        origin = message.forward_origin
        try:
            if isinstance(origin, MessageOriginChannel):
                target = origin.chat.id
            else:
                target = lookup_text(store, (message.text or "").strip())
        except ValueError as exc:
            await message.answer(str(exc))
            return
        await candidate(bot, store, user_id, message.chat.id, target)

    @panel.callback_query(F.data.startswith("pub:"))
    async def settings_button(callback, bot, store):
        user_id = callback.from_user.id
        if not callback.message or callback.message.chat.type != "private" or not is_admin(user_id):
            await callback.answer("Настройка доступна администратору в личном чате.", show_alert=True)
            return
        chat_id = callback.message.chat.id
        action, _, value = callback.data.removeprefix("pub:").partition(":")
        clear_editor(user_id, chat_id)
        await callback.answer()
        if action == "open":
            waiting.pop(user_id, None)
            confirmations.pop(user_id, None)
            await show(bot, chat_id, store)
        elif action == "input":
            confirmations.pop(user_id, None)
            waiting[user_id] = True
            await bot.send_message(
                chat_id,
                "Введи название запомненного канала, @username, ссылку t.me или числовой ID. "
                "Из закрытого канала можно переслать пост.",
                reply_markup=markup([[button("‹ Настройки", "open")]]),
            )
        elif action == "pick" and value.lstrip("-").isdigit():
            await candidate(bot, store, user_id, chat_id, int(value))
        elif action == "set":
            record = confirmations.get(user_id)
            if not record or record[0] != value or record[1] is None or record[3] < time.monotonic():
                await bot.send_message(chat_id, "Выбор устарел. Открой /settings и выбери канал заново.")
                return
            try:
                channel = await verify(bot, record[1].id)
                previous, auto = setting_state()
                if confirmations.get(user_id) != record or previous != record[2]:
                    raise ValueError("Настройка изменилась. Выбери канал заново.")
                switch(store, channel, previous)
                apply_state(channel.id, auto)
            except (ValueError, sqlite3.Error) as exc:
                await bot.send_message(chat_id, str(exc) if isinstance(exc, ValueError) else "Не удалось сохранить настройки.")
                return
            confirmations.pop(user_id, None)
            await bot.send_message(chat_id, f"✅ Активный канал — {describe(channel)}.")
            await show(bot, chat_id, store)
        elif action == "check":
            destination, _ = setting_state()
            if destination is None:
                await bot.send_message(chat_id, "Сначала выбери канал в /settings.")
                return
            try:
                channel = await verify(bot, destination)
            except ValueError as exc:
                await bot.send_message(chat_id, str(exc))
                return
            with store.conn:
                remember(store.conn, channel)
            await bot.send_message(chat_id, f"✅ Есть право публиковать в {describe(channel)}.")
        elif action in {"auto", "auto-on"}:
            destination, auto = setting_state()
            if action == "auto" and not auto:
                if destination is None:
                    await bot.send_message(chat_id, "Сначала выбери канал в /settings.")
                    return
                nonce = secrets.token_hex(6)
                auto_confirmations[user_id] = (nonce, destination, time.monotonic() + 300)
                await bot.send_message(
                    chat_id, "Готовый одиночный товар сможет публиковаться автоматически в выбранный канал.",
                    reply_markup=markup([[button("✅ Включить", "auto-on:" + nonce)], [button("‹ Настройки", "open")]]),
                )
                return
            enabled = action == "auto-on"
            if enabled:
                pending = auto_confirmations.get(user_id)
                if not pending or pending[:2] != (value, destination) or pending[2] < time.monotonic():
                    await bot.send_message(chat_id, "Подтверждение устарело. Открой /settings.")
                    return
                try:
                    await verify(bot, destination)
                except ValueError as exc:
                    await bot.send_message(chat_id, str(exc))
                    return
                if auto_confirmations.get(user_id) != pending or setting_state()[0] != destination:
                    await bot.send_message(chat_id, "Канал изменился. Открой /settings.")
                    return
                auto_confirmations.pop(user_id, None)
            with store.conn:
                write(store.conn, "autopost", "1" if enabled else "0")
            apply_state(destination, enabled)
            await show(bot, chat_id, store)

    return panel
'''

PATCHER = r'''
def once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Не совпал участок версии 10.0.19: {old.splitlines()[0][:100]}")
    return text.replace(old, new, 1)


def function_region(source, name):
    matches = [node for node in ast.parse(source).body
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name]
    if len(matches) != 1:
        raise ValueError(f"Не найдена функция {name}")
    node = matches[0]
    lines = source.splitlines(keepends=True)
    return node, "".join(lines[:node.lineno - 1]), "".join(lines[node.lineno - 1:node.end_lineno]), "".join(lines[node.end_lineno:])


def stage_bot(source):
    source = once(source, "import ui\n", "import publication_settings\nimport ui\n")
    source = once(source, "def main_menu(", """def apply_publication_settings(destination, auto):
    global CHANNEL_ID, AUTO_POST
    CHANNEL_ID, AUTO_POST = destination, auto


def main_menu(""")
    node, head, menu, tail = function_region(source, "main_menu")
    menu = once(menu, "    ])", '        [InlineKeyboardButton(text="⚙️ Настройки", callback_data="pub:open")],\n    ])')
    source = head + menu + tail

    node, head, body, tail = function_region(source, "main")
    body = once(body, "    dp.include_router(router)", """    publication_settings.init(store)
    apply_publication_settings(*publication_settings.load(store, CHANNEL_ID, AUTO_POST))
    dp.include_router(publication_settings.make_router(
        is_admin, lambda: (CHANNEL_ID, AUTO_POST), apply_publication_settings,
        lambda user_id, chat_id: INPUTS.pop((user_id, chat_id), None), ui.REPLY_ACTIONS,
    ))
    dp.include_router(router)""")
    body = once(body, "run_queue(bot, store, CHANNEL_ID)", "run_queue(bot, store, lambda: CHANNEL_ID)")
    source = head + body + tail

    node, head, body, tail = function_region(source, "on_message")
    # Длительная загрузка не должна сама уйти в канал, выбранный уже после её начала.
    lines = body.splitlines(keepends=True)
    lines.insert(node.body[0].lineno - node.lineno, "    channel_at_import_start = CHANNEL_ID\n")
    body = once("".join(lines), "AUTO_POST and CHANNEL_ID", "AUTO_POST and channel_at_import_start == CHANNEL_ID and CHANNEL_ID")
    source = head + body + tail

    node, head, body, tail = function_region(source, "on_callback")
    anchor = '    if name == "post" and draft.state in ("draft", "queued") and draft.ready:\n'
    body = once(body, anchor, anchor + """        if draft.state == "queued" and str(draft.destination).casefold() != str(CHANNEL_ID).casefold():
            await cb.answer("Эта запись ждёт своего канала. Переключи канал в /settings.", show_alert=True)
            return
""")
    schedule_match = re.search(r'(?m)^    if name in \("time", "soon", "slot"\)[^\n]*:\n', body)
    if not schedule_match:
        raise ValueError("Не найдены кнопки планирования")
    start = schedule_match.end()
    end = body.index("\n    if ", start)
    body = body[:start] + once(
        body[start:end], "destination = CHANNEL_ID",
        'destination = draft.destination if draft.state == "queued" else CHANNEL_ID',
    ) + body[end:]
    source = head + body + tail

    node, head, body, tail = function_region(source, "save_schedule")
    body = once(body, "destination = CHANNEL_ID",
                'destination = draft.destination if draft.state == "queued" else CHANNEL_ID')
    source = head + body + tail
    return source.replace("Укажите CHANNEL_ID в .env.", "Выбери канал в /settings.")


def stage_delivery(source):
    node, head, body, tail = function_region(source, "run_queue")
    before = "            draft = store.next_due(now, destination) if destination is not None else None"
    body = once(body, before, """            target = destination() if callable(destination) else destination
            draft = store.next_due(now, target) if target is not None else None""")
    body = once(body, "await publish(bot, store, draft, destination)", "await publish(bot, store, draft, target)")
    return head + body + tail

'''

exec(compile(PATCHER, '<publication update patcher>', 'exec'))

EXTRA_STAGE = '''

def _settings_stage(base, stage, bundle):
    changed = _release_stage(base, stage, bundle)
    for name, patch in (("bot.py", _settings_bot), ("delivery.py", _settings_delivery)):
        target = stage / name
        result = patch(target.read_text(encoding="utf-8"))
        compile(result, name, "exec")
        target.write_text(result, encoding="utf-8")
        if target.read_bytes() != (base / name).read_bytes() and name not in changed:
            changed.append(name)
    return changed

_release_stage = stage_update
stage_update = _settings_stage
'''

OFFLINE_TEST = '''
import publication_settings as settings
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio

check_store = DraftStore(":memory:")
settings.init(check_store)
assert settings.load(check_store, "@fallback_channel", True) == ("@fallback_channel", True)
candidate = settings.Channel(-1001234567890, "Тестовая витрина", "test_gallery")
settings.switch(check_store, candidate, "@fallback_channel")
with check_store.conn:
    settings.write(check_store.conn, "autopost", "0")
assert settings.load(check_store, "@fallback_channel", True) == (candidate.id, False)
assert settings.lookup_text(check_store, "тестовая витрина") == candidate.id
assert settings.lookup_text(check_store, "@test_gallery") == "@test_gallery"
check_store.close()

async def verify_access():
    chat = SimpleNamespace(id=candidate.id, title=candidate.title, username=candidate.username, type="channel")
    api = SimpleNamespace(id=7, get_chat=AsyncMock(return_value=chat),
                          get_chat_member=AsyncMock(return_value=SimpleNamespace(status="administrator", can_post_messages=True)))
    assert await settings.verify(api, "@test_gallery") == candidate
    api.get_chat_member.return_value.can_post_messages = False
    try:
        await settings.verify(api, candidate.id)
    except ValueError:
        pass
    else:
        raise AssertionError("Проверка пропустила запрет публикации")

asyncio.run(verify_access())
assert any(button.text == "⚙️ Настройки" for row in bot.main_menu().inline_keyboard for button in row)
'''


def build(source, target):
    with ZipFile(source) as original:
        installer = original.read("__main__.py").decode("utf-8")
        report = original.read("report.py").decode("utf-8")
        version_line = 'VERSION = "10.0.19"'
        if version_line not in installer or version_line not in report or "art_code_poster.jpg" not in original.namelist():
            raise ValueError("Нужен оригинальный пакет art_code_wb_v10_0_19.pyz")
        installer = once(installer, version_line, f'VERSION = "{VERSION}"')
        report = once(report, version_line, f'VERSION = "{VERSION}"')
        installer = once(installer, 'assert report.VERSION == "10.0.19"', f'assert report.VERSION == "{VERSION}"')
        installer = once(installer, 'prefix="borzmarket-before-10.0.19-"', 'prefix="borzmarket-before-10.0.20-"')
        installer = once(installer, 'store.close()\n"""', 'store.close()\n' + OFFLINE_TEST + '"""')

        # Сохранить исходное назначение из .env до явного выбора администратора.
        _, head, _, tail = function_region(installer, "update_env")
        installer = head + "def update_env(original):\n    return original\n" + tail
        start = installer.index('        for entry in shlex.split(service_property("Environment")):')
        end = installer.index('        service("is-active")', start)
        installer = installer[:start] + installer[end:]
        start = installer.index('            print(f"Проверяю доступ к {CHANNEL}')
        end = installer.index("            if changed:", start)
        installer = installer[:start] + installer[end:]
        old_notice = 'print(f"ART_CODE_WB v{VERSION} установлен. Канал публикации {CHANNEL}.", flush=True)'
        installer = once(installer, old_notice, 'print(f"ART_CODE_WB v{VERSION} установлен. Выбор канала в /settings.", flush=True)')

        installer = once(installer, '    base = base.resolve()\n', '''    base = base.resolve()
    previous_report = base / "report.py"
    if previous_report.is_file() and f'VERSION = "{VERSION}"' in previous_report.read_text(encoding="utf-8"):
        print(f"ART_CODE_WB v{VERSION} уже установлен.")
        return
''')
        marker = '\nif __name__ == "__main__":'
        appendix = (
            "\nimport ast\n" + PATCHER + "\n"
            "_settings_bot = stage_bot\n_settings_delivery = stage_delivery\n"
            'FILES = (*FILES, "publication_settings.py")\n'
            + EXTRA_STAGE + "\n"
        )
        installer = once(installer, marker, appendix + marker)
        compile(installer, "__main__.py", "exec")
        compile(SETTINGS, "publication_settings.py", "exec")
        with ZipFile(target, "w", ZIP_DEFLATED) as package:
            for filename in original.namelist():
                value = installer.encode("utf-8") if filename == "__main__.py" else (
                    report.encode("utf-8") if filename == "report.py" else original.read(filename)
                )
                package.writestr(filename, value)
            package.writestr("publication_settings.py", SETTINGS)
    with ZipFile(target) as package:
        bad = package.testzip()
        if bad:
            raise ValueError(f"Не прошла проверка архива: {bad}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_release", type=Path, help="путь к art_code_wb_v10_0_19.pyz")
    parser.add_argument("--build-only", action="store_true", help="собрать пакет без запуска установки")
    args = parser.parse_args()
    source = args.base_release.resolve()
    destination = source.with_name("art_code_wb_v10_0_20.pyz")
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        temporary = Path(scratch) / destination.name
        build(source, temporary)
        temporary.replace(destination)
    print(f"Собран пакет {destination}", flush=True)
    if not args.build_only:
        raise SystemExit(subprocess.run([sys.executable, str(destination)]).returncode)


if __name__ == "__main__":
    main()
