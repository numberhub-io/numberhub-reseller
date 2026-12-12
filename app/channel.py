"""Posts to the shop owner's own channel (a shop owner asked for it, 2026-12-12): one
short post when a customer received a code, one when a top-up was added, so the
channel shows that the shop is alive. A rented number posts each SMS it receives.

Nothing in a post identifies a customer: a number shows its first and last digits
only, a top-up shows no name and a masked ID. Posting is an extra, never part of a
sale or of the money: it never raises, it waits its turn (one post every few seconds
per channel, the oldest dropped when too many wait) and never delays a customer's
own message. When the bot can no longer write to the channel, posting stops, the
owner is told once, and Admin → 📢 Channel shows how to fix it."""
from __future__ import annotations

import asyncio
import collections
import datetime as dt
import logging

from aiogram.utils.keyboard import InlineKeyboardBuilder

from app import clock, currency, repo
from app.i18n import t
from app.models import Order, Reseller

log = logging.getLogger(__name__)
CODES, DEPOSITS = "codes", "deposits"
GAP_SEC = 3.0            # between two posts to one channel: far inside Telegram's limit for a channel
MAX_WAITING = 40         # posts kept while the channel is busy; beyond it the oldest is dropped
CANNOT_POST = "cannot_post"
_waiting: dict[int, collections.deque] = {}
_workers: dict[int, asyncio.Task] = {}

PROBLEM = {
    "not_found": "❌ I can't find that channel. Add me to it as an administrator first, then forward one of its posts here.",
    "not_channel": "❌ That is not a channel. Posts go to a channel only (not a group, not a private chat).",
    "not_admin": "❌ I am not an administrator of that channel with the right to post messages. "
                 "Open the channel → Administrators → add me → allow <b>Post messages</b>, then send it again.",
}


def mask_phone(phone) -> str:
    """'+62831•••••113': enough to see the country and that it is a real number,
    never the whole number."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if not digits:
        return ""
    if len(digits) < 8:
        return "+" + digits[:2] + "•" * max(2, len(digits) - 3) + digits[-1:]
    return "+" + digits[:5] + "•" * (len(digits) - 8) + digits[-3:]


def mask_id(telegram_id) -> str:
    """'1234•••89' for a customer's Telegram ID."""
    s = str(telegram_id or "").lstrip("-")
    if len(s) <= 4:
        return "•" * len(s)
    return s[:max(1, min(4, len(s) - 5))] + "•••" + s[-2:]


def connected(reseller) -> bool:
    return bool(reseller is not None and getattr(reseller, "channel_id", None))


def on(reseller, what: str) -> bool:
    """Does this shop post `what` (CODES or DEPOSITS) right now?"""
    if not connected(reseller) or getattr(reseller, "channel_err", None):
        return False
    return getattr(reseller, "channel_codes" if what == CODES else "channel_deposits", None) != 0


async def post_language(reseller) -> str:
    """The channel reads the owner's own language (the one their bot speaks to them)."""
    try:
        owner = await repo.find_member(reseller.id, str(reseller.owner_id))
    except Exception:  # noqa: BLE001
        owner = None
    return (getattr(owner, "language", None) or "en") if owner is not None else "en"


def _button(reseller, lang: str):
    if not getattr(reseller, "bot_username", None):
        return None
    kb = InlineKeyboardBuilder()
    kb.button(text=t(lang, "ch_button"), url=f"https://t.me/{reseller.bot_username}")
    return kb.as_markup()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def sale_text(order: Order, lang: str) -> str:
    from app.numberhub import flag
    from app.texts import esc, money
    if getattr(order, "kind", "sms") == "email":
        lines = [t(lang, "email_st_received"), f"📧 {esc(order.service_name or order.service)}"]
    else:
        lines = [t(lang, "st_received"),
                 f"{esc(order.service_name or order.service)} · {flag(order.country_iso)} "
                 f"{esc(order.country_name or order.country)}"]
        if order.phone:
            lines.append(f"📱 <code>{mask_phone(order.phone)}</code>")
    lines += [f"💵 {money(order.member_price)}", f"🕒 {clock.full(_now())}"]
    return "\n".join(lines)


def rental_text(order: Order, lang: str) -> str:
    """An SMS arrived on a rented number. The post says that one came, for which app and
    country and on which (masked) number; never the SMS itself."""
    from app.numberhub import flag
    from app.texts import esc, rent_service_label
    lines = [t(lang, "st_received"),
             f"📅 {esc(rent_service_label(lang, order.service, order.service_name))} · {flag(order.country_iso)} "
             f"{esc(order.country_name or order.country)}"]
    if order.phone:
        lines.append(f"📱 <code>{mask_phone(order.phone)}</code>")
    lines.append(f"🕒 {clock.full(_now())}")
    return "\n".join(lines)


def deposit_text(member, amount, lang: str) -> str:
    from app.texts import money
    return "\n".join([t(lang, "ch_deposit"), f"💵 {money(amount)}",
                      f"👤 ID <code>{mask_id(getattr(member, 'telegram_id', ''))}</code>",
                      f"🕒 {clock.full(_now())}"])


async def _send(bot, chat_id: int, text: str, kb):
    """'ok', 'gone' (no right to post / channel gone), 'skip' (try no more for this
    post) or the seconds Telegram asks to wait."""
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
    try:
        await bot.send_message(chat_id, text, reply_markup=kb, disable_web_page_preview=True)
        return "ok"
    except TelegramRetryAfter as exc:
        return float(getattr(exc, "retry_after", 5) or 5)
    except (TelegramForbiddenError, TelegramBadRequest):
        return "gone"
    except Exception:  # noqa: BLE001 — network: this post is lost, the next one tries again
        log.warning("channel post failed", exc_info=True)
        return "skip"


async def _broken(reseller: Reseller, bot) -> None:
    """The bot cannot post any more: stop, and tell the owner once."""
    await repo.update_reseller(reseller.id, channel_err=CANNOT_POST)
    from app.selling import send
    from app.texts import esc
    await send(bot, reseller.owner_id,
               f"⚠️ I can no longer post to your channel <b>{esc(reseller.channel_title or '')}</b>, so channel posts "
               "are paused. Make me an administrator there with the right to post messages, then open "
               "/admin → 📢 Channel → 🔁 Try again.")


async def _drain(reseller_id: int) -> None:
    from app import runtime
    queue = _waiting.get(reseller_id)
    try:
        while queue:
            text, kb = queue.popleft()
            reseller = await repo.get_reseller(reseller_id)
            bot = runtime.bot_for(reseller_id)
            if bot is None or not connected(reseller) or reseller.channel_err:
                queue.clear()
                return
            outcome = await _send(bot, reseller.channel_id, text, kb)
            if outcome == "gone":
                queue.clear()
                await _broken(reseller, bot)
                return
            if isinstance(outcome, float):
                queue.appendleft((text, kb))
                await asyncio.sleep(min(outcome, 60.0))
                continue
            await asyncio.sleep(GAP_SEC)
    except Exception:  # noqa: BLE001 — never let a channel take anything else down
        log.warning("channel queue of reseller %s stopped", reseller_id, exc_info=True)
    finally:
        _workers.pop(reseller_id, None)


def _enqueue(reseller_id: int, text: str, kb) -> bool:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    queue = _waiting.setdefault(reseller_id, collections.deque(maxlen=MAX_WAITING))
    queue.append((text, kb))
    worker = _workers.get(reseller_id)
    if worker is None or worker.done():
        _workers[reseller_id] = loop.create_task(_drain(reseller_id))
    return True


@currency.with_shop
async def _sale(reseller: Reseller, order: Order) -> bool:
    lang = await post_language(reseller)
    return _enqueue(reseller.id, sale_text(order, lang), _button(reseller, lang))


@currency.with_shop
async def _rental(reseller: Reseller, order: Order) -> bool:
    lang = await post_language(reseller)
    return _enqueue(reseller.id, rental_text(order, lang), _button(reseller, lang))


@currency.with_shop
async def _deposit(reseller: Reseller, member, amount) -> bool:
    lang = await post_language(reseller)
    return _enqueue(reseller.id, deposit_text(member, amount, lang), _button(reseller, lang))


async def post_sale(order: Order) -> bool:
    """A customer received their code (or mail) and was charged: post it. True when a
    post was queued. Never raises."""
    try:
        if order is None or getattr(order, "kind", "sms") not in ("sms", "email"):
            return False
        reseller = await repo.get_reseller(order.reseller_id)
        if not on(reseller, CODES):
            return False
        return await _sale(reseller, order)
    except Exception:  # noqa: BLE001
        log.warning("channel post for order %s not queued", getattr(order, "id", "?"), exc_info=True)
        return False


async def post_rental_sms(order: Order) -> bool:
    """A rented number received an SMS: post that it did (the "codes" switch covers it).
    True when a post was queued. Never raises."""
    try:
        if order is None or getattr(order, "kind", "sms") != "rent":
            return False
        reseller = await repo.get_reseller(order.reseller_id)
        if not on(reseller, CODES):
            return False
        return await _rental(reseller, order)
    except Exception:  # noqa: BLE001
        log.warning("channel post for rental %s not queued", getattr(order, "id", "?"), exc_info=True)
        return False


async def post_deposit(reseller_id: int, member_id: int, amount) -> bool:
    """A top-up was added to a customer's balance: post it. True when a post was
    queued. Never raises."""
    try:
        reseller = await repo.get_reseller(reseller_id)
        if not on(reseller, DEPOSITS) or amount is None or amount <= 0:
            return False
        member = await repo.get_member(member_id)
        if member is None:
            return False
        return await _deposit(reseller, member, amount)
    except Exception:  # noqa: BLE001
        log.warning("channel post for a top-up in shop %s not queued", reseller_id, exc_info=True)
        return False


async def connect(bot, reseller: Reseller, chat_ref) -> tuple[bool, str]:
    """Point the shop at a channel (its id or @username). (True, the channel's title)
    or (False, a key of PROBLEM). The bot must be an administrator there with the right
    to post messages: asked from Telegram, never taken on the owner's word."""
    from aiogram.exceptions import TelegramAPIError
    try:
        chat = await bot.get_chat(chat_ref)
    except (TelegramAPIError, ValueError):
        return False, "not_found"
    if getattr(chat, "type", "") != "channel":
        return False, "not_channel"
    try:
        me = await bot.me()
        member = await bot.get_chat_member(chat.id, me.id)
    except TelegramAPIError:
        return False, "not_admin"
    status = str(getattr(member, "status", ""))
    may_post = status == "creator" or (status == "administrator"
                                       and getattr(member, "can_post_messages", False) is True)
    if not may_post:
        return False, "not_admin"
    title = (getattr(chat, "title", None) or getattr(chat, "username", None) or str(chat.id))[:255]
    await repo.update_reseller(reseller.id, channel_id=int(chat.id), channel_title=title, channel_err=None)
    return True, title


async def disconnect(reseller: Reseller) -> None:
    _waiting.pop(reseller.id, None)
    await repo.update_reseller(reseller.id, channel_id=None, channel_title=None, channel_err=None)


@currency.with_shop
async def test_post(reseller: Reseller, bot) -> bool:
    """A post that says the channel is connected. True = it went out (and a channel
    that was marked broken works again)."""
    if bot is None or not connected(reseller):
        return False
    from app.texts import esc
    lang = await post_language(reseller)
    name = f"@{reseller.bot_username}" if reseller.bot_username else "this bot"
    text = f"✅ {esc(name)}\n{t(lang, 'st_received')} · {t(lang, 'ch_deposit')}"
    if await _send(bot, reseller.channel_id, text, _button(reseller, lang)) != "ok":
        await repo.update_reseller(reseller.id, channel_err=CANNOT_POST)
        return False
    await repo.update_reseller(reseller.id, channel_err=None)
    return True
