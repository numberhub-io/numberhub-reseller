"""A link of the owner's own that stays where customers buy (a shop owner asked for it,
2026-12-12: they kept sending their channel link to every customer by broadcast).
Admin → 🔗 My link holds a button text and an address; the button shows under the
menu, under the price screen of a number and under an order's card. Like the shop's
currency and clock it is set for one update (the shop bot's Context middleware) or for
one background pass over a shop (currency.with_shop), and read by under()."""
from __future__ import annotations

import contextvars
import re
from urllib.parse import urlsplit

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

MAX_LABEL = 40
MAX_URL = 200
_current: contextvars.ContextVar = contextvars.ContextVar("shop_link", default=None)


def of(reseller) -> tuple[str, str] | None:
    """(button text, address) when this shop has a link, else None."""
    label, url = getattr(reseller, "link_label", None), getattr(reseller, "link_url", None)
    return (label, url) if label and url else None


def set_for(reseller):
    return _current.set(of(reseller))


def reset(token) -> None:
    _current.reset(token)


def current() -> tuple[str, str] | None:
    return _current.get()


def label_of(raw: str | None) -> str | None:
    """A button text: one line, 1 to MAX_LABEL characters."""
    text = " ".join((raw or "").split())
    return text if 0 < len(text) <= MAX_LABEL else None


def url_of(raw: str | None) -> str | None:
    """An address a Telegram button can open: https only. '@name' and 't.me/name' are
    completed to https://t.me/name. None for anything else (another scheme, a host with
    no dot, a login in the address, spaces)."""
    text = (raw or "").strip()
    if re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", text):
        text = "https://t.me/" + text[1:]
    elif re.match(r"(?i)^(?:t|telegram)\.me/", text):
        text = "https://" + text
    if len(text) > MAX_URL or not re.fullmatch(r"https://[^\s<>\"'`\\]+", text):
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.username or parts.password or "." not in host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        return None
    return text


def default_label(url: str) -> str:
    """The button text for a link sent with none: '📢 @name' for a Telegram link, the
    site's name for any other."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    name = parts.path.strip("/").split("/")[0]
    if host in ("t.me", "telegram.me") and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
        return f"📢 @{name}"
    return f"🔗 {host}"[:MAX_LABEL]


def parse(raw: str | None) -> tuple[str, str] | None:
    """What the owner sends: the button text and the address, on two lines or as
    'text | address' (the address may also come first), or the address alone: it then
    gets a button text of its own (default_label) that the owner can change."""
    text = (raw or "").strip()
    parts = [p.strip() for p in re.split(r"\n+|\s*\|\s*", text) if p.strip()]
    if len(parts) == 1:
        # Only a link: what an owner sends first (a shop owner did, within minutes).
        url = url_of(parts[0])
        return (default_label(url), url) if url else None
    if len(parts) != 2:
        return None
    for label_raw, url_raw in (parts, parts[::-1]):
        url, label = url_of(url_raw), label_of(label_raw)
        if url and label and not url_of(label_raw):
            return label, url
    return None


def under(markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    """The same keyboard with the shop's link as one more row at the bottom; unchanged
    when the shop has none."""
    link = current()
    if not link:
        return markup
    row = [InlineKeyboardButton(text=link[0], url=link[1])]
    if markup is None:
        return InlineKeyboardMarkup(inline_keyboard=[row])
    return InlineKeyboardMarkup(inline_keyboard=[*markup.inline_keyboard, row])
