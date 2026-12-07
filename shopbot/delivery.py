"""Публикация карточки и обработка очереди в работающем боте."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time
from collections.abc import Iterator
from datetime import datetime, time as local_time, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from collage import post_caption, post_photo
from drafts import Draft, DraftStore
from history import Receipt
from runtime_diagnostics import stage
from outbound import outgoing_links, reaction_keyboard

log = logging.getLogger("shopbot.delivery")
try:
    MOSCOW = ZoneInfo("Europe/Moscow")
except ZoneInfoNotFoundError:
    MOSCOW = timezone(timedelta(hours=3), "МСК")

SEND_UNKNOWN = "⚠️ Telegram не подтвердил отправку. Проверьте канал. Запись видна в /drafts."
SEND_REJECTED = (
    TelegramBadRequest, TelegramForbiddenError, TelegramNotFound,
    TelegramRetryAfter, TelegramUnauthorizedError,
)


def parse_channel(value: str) -> int | str | None:
    value = value.strip()
    if not value:
        return None
    if re.fullmatch(r"-?[0-9]{1,20}", value):
        return int(value)
    if value.startswith(("t.me/", "https://t.me/", "http://t.me/")):
        link = urlsplit(value if "://" in value else f"https://{value}")
        parts = link.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "c" and re.fullmatch(r"[0-9]{1,12}", parts[1]) and parts[2].isdigit():
            return -1_000_000_000_000 - int(parts[1])
        if parts[0] == "s":
            parts = parts[1:]
        if parts and (len(parts) == 1 or len(parts) == 2 and parts[1].isdigit()):
            value = parts[0]
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", value):
        return "@" + value.lstrip("@")
    return None


async def check_channel(bot, destination: int | str | None) -> tuple[bool, str]:
    if destination is None:
        return False, "Укажите в CHANNEL_ID публичный @username или числовой ID канала."
    try:
        chat = await bot.get_chat(destination, request_timeout=15)
        if chat.type != "channel":
            return False, f"Telegram нашёл чат {chat.id} ({chat.type}). Проверьте, что указан канал для публикации."
        member = await bot.get_chat_member(chat.id, bot.id, request_timeout=15)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound):
        return False, ("Бот не видит канал. Проверьте CHANNEL_ID и добавьте именно этого бота "
                       "в администраторы канала с правом «Публикация сообщений».")
    except TelegramUnauthorizedError:
        return False, "Telegram отклонил токен. Проверьте BOT_TOKEN."
    except (TelegramAPIError, OSError, TimeoutError):
        return False, "Не удалось проверить канал через Telegram. Повторите проверку позже."
    if member.status != "creator" and not (member.status == "administrator" and getattr(member, "can_post_messages", False)):
        return False, f"Канал найден. CHANNEL_ID={chat.id}. Включите для бота право «Публикация сообщений»."
    return True, f"Канал «{chat.title}» доступен для публикации. CHANNEL_ID={chat.id}"


def format_time(timestamp: int, short: bool = False) -> str:
    pattern = "%d.%m %H:%M" if short else "%d.%m.%Y %H:%M МСК"
    return datetime.fromtimestamp(timestamp, MOSCOW).strftime(pattern)


def parse_time(text: str) -> int:
    moment = datetime.strptime(text, "%d.%m.%Y %H:%M").replace(tzinfo=MOSCOW)
    timestamp = int(moment.timestamp())
    if timestamp <= int(time.time()):
        raise ValueError("Нужно указать будущее время")
    return timestamp


def queue_slots() -> tuple[local_time, ...]:
    raw = os.getenv("QUEUE_SLOTS", "10:00,13:00,16:00,19:00")
    slots = {datetime.strptime(part.strip(), "%H:%M").time() for part in raw.split(",") if part.strip()}
    if not slots:
        raise ValueError("QUEUE_SLOTS должен содержать хотя бы одно время по Москве.")
    return tuple(sorted(slots))


def future_slots(now: int, slots: tuple[local_time, ...]) -> Iterator[int]:
    day = datetime.fromtimestamp(now, MOSCOW).date()
    while True:
        for slot in slots:
            timestamp = int(datetime.combine(day, slot, tzinfo=MOSCOW).timestamp())
            if timestamp > now:
                yield timestamp
        day += timedelta(days=1)


def published_keyboard(post: Message) -> InlineKeyboardMarkup | None:
    url = post.get_url()
    if url:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть пост", url=url)
        ]])
    return None


async def publish(
    bot: Bot, store: DraftStore, draft: Draft, destination: int | str, *, avoid_repeat: bool = False,
) -> tuple[str, InlineKeyboardMarkup | None]:
    originals, urls, tracked = outgoing_links(draft)
    if not store.claim(
        draft, destination, int(time.time()), urls=originals, tracked=tracked, avoid_repeat=avoid_repeat,
    ):
        if avoid_repeat:
            return "Карточка сохранена для проверки повтора. Откройте /drafts.", None
        return "Запись уже обработана. Откройте /drafts или /queue.", None

    try:
        with stage("publish.collage"):
            photo = await asyncio.to_thread(post_photo, draft, show_heading=store.collage_headings_enabled())
        if not photo:
            raise ValueError("no photo")
        caption = post_caption(draft, urls, public=True)
    except asyncio.CancelledError:
        store.finish(draft, draft.state, retry_at=draft.due_at)
        raise
    except Exception:
        reason = "Не удалось подготовить фото. Замените изображение в /drafts."
        store.finish(draft, "draft", reason)
        return f"⚠️ {reason}", None

    try:
        post = await asyncio.wait_for(
            bot.send_photo(
                destination, BufferedInputFile(photo, "art_code_wb.jpg"),
                caption=caption, reply_markup=reaction_keyboard(draft.id),
            ),
            timeout=75,
        )
    except TelegramRetryAfter as error:
        if draft.state == "queued":
            when = int(time.time()) + max(1, int(error.retry_after)) + 1
            store.finish(draft, "queued", retry_at=when)
            return f"Telegram попросил подождать. Новый срок отправки {format_time(when)}.", None
        reason = f"Telegram попросил подождать {error.retry_after} с. Карточка в /drafts."
        store.finish(draft, "draft", reason)
        return f"⚠️ {html.escape(reason)}", None
    except SEND_REJECTED as error:
        description = error.message.lower()
        if isinstance(error, TelegramNotFound) or "chat not found" in description:
            reason = "Telegram не нашёл канал. Проверьте CHANNEL_ID и доступ бота командой /channel."
        elif isinstance(error, TelegramForbiddenError) or any(
            word in description for word in ("not enough rights", "chat_write_forbidden", "bot is not a member")
        ):
            reason = "Telegram запретил публикацию. Проверьте права бота в канале командой /channel."
        else:
            reason = f"Публикация отклонена. {str(error)[:170]}"
        store.finish(draft, "draft", reason)
        return f"⚠️ {html.escape(reason)} Карточка в /drafts.", None
    except asyncio.CancelledError:
        store.finish(draft, "uncertain", SEND_UNKNOWN)
        raise
    except (TelegramAPIError, asyncio.TimeoutError):
        store.finish(draft, "uncertain", SEND_UNKNOWN)
        return SEND_UNKNOWN, None
    except Exception as error:
        log.warning("Сбой во время отправки записи %s (%s)", draft.id, type(error).__name__)
        store.finish(draft, "uncertain", SEND_UNKNOWN)
        return SEND_UNKNOWN, None

    username = getattr(post.chat, "username", None)
    receipt = Receipt(
        post.chat.id, f"@{username.lower()}" if username else "",
        post.message_id, post.get_url() or "", int(post.date.timestamp()),
    )
    with stage("sqlite.confirm_publication"):
        store.finish(draft, "sent", receipt=receipt)
    return "✅ Опубликовано в канале.", published_keyboard(post)


async def run_queue(bot: Bot, store: DraftStore, destination: int | str | None) -> None:
    while True:
        try:
            now = int(time.time())
            store.recover_expired(now)
            target = destination() if callable(destination) else destination
            draft = store.next_due(now, target) if target is not None else None
            if draft is not None:
                with stage("queue.publish"):
                    text, markup = await publish(bot, store, draft, target)
                try:
                    await bot.send_message(draft.chat_id, text, reply_markup=markup)
                except TelegramAPIError:
                    log.warning("Не удалось отправить уведомление о записи %s", draft.id)
                continue
        except Exception:
            log.exception("Ошибка при обработке очереди")
        await asyncio.sleep(5)
