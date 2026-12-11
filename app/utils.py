"""Havola yasash va xabarni anonim uzatish."""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

from aiogram import Bot, html
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import BufferedInputFile, Message

import config
from app import database as db, emoji_pack, settings
from app.imagecard import render_card
from app.keyboards import incoming_kb
from app.locales import t

log = logging.getLogger(__name__)

#: /start havolasi uchun bot username'i — bot.py ishga tushganda to'ldiriladi
BOT_USERNAME: str = ""

#: Uzatish mumkin bo'lgan xabar turlari
ALLOWED_CONTENT = (
    "text",
    "photo",
    "video",
    "animation",
    "voice",
    "video_note",
    "audio",
    "document",
    "sticker",
    "location",
    "venue",
)

#: Sarlavhani (caption) qo'yib bo'ladigan turlar — bitta xabar bilan ketadi
CAPTION_CONTENT = ("photo", "video", "animation", "audio", "document")

#: Shu turdagi bezaklar bo'lsa xabar o'zgartirilmasdan, aynan nusxalanadi.
#: custom_emoji — premium emoji: uni bot o'zi yoza olmaydi (Fragment sharti),
#: lekin nusxalaganda asl ko'rinishida yetib boradi.
VERBATIM_ENTITIES = frozenset(
    {"custom_emoji", "blockquote", "expandable_blockquote"}
)

#: Anonimlikni buzadigan yoki nusxalanmaydigan turlar
FORBIDDEN_CONTENT = ("contact", "poll", "dice", "game", "story", "invoice", "paid_media")

#: Albom (bir nechta rasm/video birga) uchun yordamchi xotira
_albums: dict[tuple[str, int], float] = {}
_ALBUM_TTL = 60.0

#: Albomning qolgan bo'laklari qayerga ketishi: (yuboruvchi, albom) -> yo'nalish.
#: Bitta xabardan keyin suhbat yopiladi, lekin albomning qolgan rasmlari
#: baribir o'sha odamga yetib borishi kerak.
_album_routes: dict[tuple[int, str], tuple[float, int, str, Optional[int]]] = {}


def remember_album(
    message: Message, sender_id: int, receiver_id: int, kind: str, parent_id: Optional[int]
) -> None:
    group = getattr(message, "media_group_id", None)
    if not group:
        return
    now = time.monotonic()
    if len(_album_routes) > 5_000:
        for key, item in list(_album_routes.items()):
            if now - item[0] > _ALBUM_TTL:
                _album_routes.pop(key, None)
    _album_routes[(sender_id, str(group))] = (now, receiver_id, kind, parent_id)


def album_route(sender_id: int, group: str | None):
    """Albomning davomi bo'lsa — (qabul qiluvchi, tur, ota-xabar)."""
    if not group:
        return None
    item = _album_routes.get((sender_id, str(group)))
    if item is None:
        return None
    ts, receiver_id, kind, parent_id = item
    if time.monotonic() - ts > _ALBUM_TTL:
        _album_routes.pop((sender_id, str(group)), None)
        return None
    return receiver_id, kind, parent_id

#: relay_message natijalari
OK = "ok"                # yuborildi, tasdiq ko'rsatiladi
OK_SILENT = "ok_silent"  # albomning davomi — tasdiq takrorlanmaydi
FAIL = "fail"


async def custom_emoji_problem(exc: Exception) -> bool:
    """Premium emoji sabab xato bo'lsa — ularni o'chirib, True qaytaradi."""
    text = str(exc).lower()
    if "custom_emoji" in text or "custom emoji" in text or "entity" in text:
        if emoji_pack.has_custom():
            await emoji_pack.disable_custom()
            log.warning("Premium emoji ishlamadi, oddiy holatga qaytarildi: %s", exc)
            return True
    return False

CAPTION_LIMIT = 1024


def set_bot_username(username: str) -> None:
    global BOT_USERNAME
    BOT_USERNAME = username


def get_bot_username() -> str:
    return BOT_USERNAME


def user_link(code: str) -> str:
    return f"https://t.me/{BOT_USERNAME}?start={code}"


def display_name(row: Any) -> str:
    """Havola egasining ko'rinadigan nomi (u maxfiy emas)."""
    if row is None:
        return "—"
    name = (row["first_name"] or "").strip()
    if name:
        return html.quote(name)
    if row["username"]:
        return "@" + html.quote(row["username"])
    return "ID " + str(row["user_id"])


def content_kind(message: Message) -> Optional[str]:
    """Xabar turini qaytaradi, ruxsat etilmagan bo'lsa None."""
    for name in ALLOWED_CONTENT:
        if getattr(message, name, None):
            return name
    return None


def is_forbidden_content(message: Message) -> bool:
    return any(getattr(message, name, None) for name in FORBIDDEN_CONTENT)


def too_long(message: Message) -> bool:
    return len(message.text or message.caption or "") > config.MAX_TEXT_LEN


def needs_verbatim(message: Message) -> bool:
    """Premium emoji yoki sitata bor-yo'qligi — bunda xabar aynan nusxalanadi."""
    entities = list(message.entities or []) + list(message.caption_entities or [])
    return any(getattr(e, "type", None) in VERBATIM_ENTITIES for e in entities)


def rich_text(message: Message) -> str:
    """Xabar matni bezaklari (qalin, kursiv, havola, spoyler) bilan birga."""
    try:
        text = message.html_text
    except Exception:  # noqa: BLE001
        text = None
    if not text:
        text = html.quote(message.text or message.caption or "")
    return text


def _album_followup(message: Message, receiver_id: int) -> bool:
    """Albomning ikkinchi va keyingi elementlari uchun True."""
    group = getattr(message, "media_group_id", None)
    if not group:
        return False
    now = time.monotonic()
    if len(_albums) > 5_000:
        for key, ts in list(_albums.items()):
            if now - ts > _ALBUM_TTL:
                _albums.pop(key, None)
    key = (str(group), receiver_id)
    if key in _albums and now - _albums[key] < _ALBUM_TTL:
        _albums[key] = now
        return True
    _albums[key] = now
    return False


async def _send_card(bot: Bot, chat_id: int, text: str) -> Optional[int]:
    """Xabarni rasm qilib ham yuboradi (storiyaga tashlash uchun)."""
    if not config.SEND_IMAGE_CARD:
        return None
    buf = render_card(text, BOT_USERNAME)
    if buf is None:
        return None
    try:
        sent = await bot.send_photo(
            chat_id, BufferedInputFile(buf.getvalue(), filename="anon.png")
        )
        return sent.message_id
    except Exception as exc:  # noqa: BLE001
        log.debug("Rasm yuborilmadi: %s", exc)
        return None


#: Kanalda «a'zo» hisoblanadigan holatlar
MEMBER_STATUSES = ("creator", "administrator", "member", "restricted")


async def channel_member(bot: Bot, chat_id: int, user_id: int) -> bool:
    """Bot kanalga kira olmasa — foydalanuvchini aybdor qilmaymiz (True)."""
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in MEMBER_STATUSES
    except Exception as exc:  # noqa: BLE001
        log.warning("Kanal (%s) tekshirilmadi: %s", chat_id, exc)
        return True


async def missing_channels(bot: Bot, user_id: int) -> list:
    """Foydalanuvchi a'zo bo'lmagan kanallar ro'yxati."""
    rows = await db.channels()
    missing = []
    for row in rows:
        if not await channel_member(bot, int(row["chat_id"]), user_id):
            missing.append(row)
    return missing


def sender_name_plain(row: Any) -> str:
    """Ism va username — HTML'siz (alert matni uchun)."""
    if row is None:
        return "—"
    name = (row["first_name"] or "").strip()
    if row["username"]:
        tag = "@" + row["username"]
        return f"{name} ({tag})" if name else tag
    return name or ("ID " + str(row["user_id"]))


def reveal_ok(msg_row: Any, receiver: Any) -> bool:
    """Muallifni oshkor qilish mumkinmi.

    Faqat ikki shart birga bajarilganda: qabul qiluvchida Premium bor va
    xabar yozilganda muallif ismi ko'rinishini bilgan (signed = 1).
    Anonimlik va'da qilingan xabarning muallifi hech qachon ko'rsatilmaydi.
    """
    if not alias_on(receiver):
        return False
    try:
        return bool(msg_row["signed"])
    except (KeyError, IndexError, TypeError):
        return False


def open_mode_on(receiver: Any) -> bool:
    """Qabul qiluvchi Premium va muallif ismini ko'rishni yoqqanmi."""
    if not config.PREMIUM_ENABLED:
        return False
    try:
        return db.premium_active(receiver) and bool(receiver["open_mode"])
    except (KeyError, IndexError, TypeError):
        return False


def alias_on(receiver: Any) -> bool:
    """Premium egasi «Yozuvchi #N» raqamini ko'radimi."""
    if not config.PREMIUM_ENABLED:
        return False
    try:
        return db.premium_active(receiver)
    except (KeyError, IndexError, TypeError):
        return False


async def ad_suffix(user_row: Any) -> str:
    """Oddiy foydalanuvchiga reklama, Premium egasiga — bo'sh."""
    text = (settings.value("ad_text", "") or "").strip()
    if not text or db.premium_active(user_row):
        return ""
    return "\n\n" + text


async def relay_message(
    bot: Bot,
    message: Message,
    sender_id: int,
    receiver: Any,
    kind: str = "anon",
    parent_id: Optional[int] = None,
    notified: Optional[bool] = None,
    _retry: bool = True,
) -> tuple[str, Optional[int]]:
    """Xabarni anonim holda qabul qiluvchiga uzatadi.

    `copy_message` ishlatiladi — qabul qiluvchi yuboruvchining ismini,
    username'ini yoki profilini ko'rmaydi. Natija: OK, OK_SILENT yoki FAIL.
    """
    receiver_id = int(receiver["user_id"])
    rlang = receiver["lang"]
    kind_name = content_kind(message) or "text"
    followup = _album_followup(message, receiver_id)

    # `signed` — yozuvchi ismi ko'rinishini bilib yozdimi. Faqat shunday
    # xabarning muallifini «Kimligini bilish» tugmasi ko'rsatadi.
    signed = kind == "anon" and open_mode_on(receiver) and notified is not False
    aliased = kind == "anon" and alias_on(receiver)
    if aliased:
        key_text, key_media = "incoming_alias_text", "incoming_alias_media"
    else:
        key_text = "incoming_text" if kind == "anon" else "reply_text"
        key_media = "incoming_media" if kind == "anon" else "reply_media"
    alias = ""
    if aliased:
        alias = t(rlang, "alias_name", num=await db.alias_num(receiver_id, sender_id))

    mid: Optional[int] = None
    markup = None
    if not followup:
        mid = await db.add_message(
            sender_id=sender_id,
            receiver_id=receiver_id,
            parent_id=parent_id,
            kind=kind,
            content=kind_name,
            body=message.text or message.caption,
            signed=signed,
        )
        markup = incoming_kb(
            rlang, mid, can_block=(kind == "anon"), can_reveal=aliased
        )

    verbatim = needs_verbatim(message)

    try:
        dest_id: int
        dest_id2: Optional[int] = None

        if message.text and not verbatim:
            sent = await bot.send_message(
                receiver_id,
                t(rlang, key_text, text=rich_text(message), alias=alias),
                reply_markup=markup,
            )
            dest_id = sent.message_id

        elif kind_name in CAPTION_CONTENT and not followup and not verbatim:
            if message.caption:
                caption = t(rlang, key_text, text=rich_text(message), alias=alias)
            else:
                caption = t(rlang, key_media, alias=alias)
            sent = await bot.copy_message(
                chat_id=receiver_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
                caption=caption[:CAPTION_LIMIT],
                parse_mode="HTML",
                reply_markup=markup,
            )
            dest_id = sent.message_id

        else:
            # Stiker, ovozli xabar, dumaloq video, joylashuv, albom davomi va
            # premium emojili xabarlar: alohida sarlavha + aynan nusxa.
            # Nusxalashda premium emoji va stikerlar asl holida yetib boradi.
            if not followup:
                header = await bot.send_message(
                    receiver_id, t(rlang, key_media, alias=alias)
                )
                dest_id2 = header.message_id
            sent = await bot.copy_message(
                chat_id=receiver_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
                reply_markup=markup,
            )
            dest_id = sent.message_id

        remember_album(message, sender_id, receiver_id, kind, parent_id)

        if mid is not None:
            if settings.get("AUTO_IMAGE_CARD") and kind == "anon" and message.text and dest_id2 is None:
                dest_id2 = await _send_card(bot, receiver_id, message.text)
            await db.set_dest_msg_id(mid, dest_id, dest_id2)

        return (OK_SILENT if followup else OK), mid

    except TelegramForbiddenError:
        if mid is not None:
            await db.delete_message(mid)
        await db.mark_stopped(receiver_id, True)
        return FAIL, None
    except TelegramRetryAfter as exc:
        log.warning("Flood limit: %s", exc)
        if mid is not None:
            await db.delete_message(mid)
        return FAIL, None
    except TelegramBadRequest as exc:
        log.warning("Uzatib bo'lmadi (%s): %s", receiver_id, exc)
        if mid is not None:
            await db.delete_message(mid)
        if _retry and await custom_emoji_problem(exc):
            return await relay_message(
                bot, message, sender_id, receiver, kind, parent_id,
                notified=notified, _retry=False,
            )
        return FAIL, None
