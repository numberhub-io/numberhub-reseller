"""The clock a shop's customers and its owner read (a shop owner asked for the date
and time of every purchase, 2026-12-12). Times are stored in UTC; this turns one
into the shop's own time. The zone is a UTC offset the owner sets (Admin → 🕒 Time
zone). A shop that has set none reads Jakarta time (WIB) when it shows prices in
rupiah, and UTC otherwise. It is set for one update (the shop bot's Context
middleware) or for one background pass over a shop (currency.with_shop), exactly
like the shop's currency, and read by short() and full()."""
from __future__ import annotations

import contextvars
import datetime as dt
import re

_current: contextvars.ContextVar = contextvars.ContextVar("shop_tz", default=0)
MIN_OFFSET, MAX_OFFSET = -12 * 60, 14 * 60
INDONESIA = {420: "WIB", 480: "WITA", 540: "WIT"}
_NAMES = {"utc": 0, "gmt": 0, "wib": 420, "wita": 480, "wit": 540}


def offset_of(reseller) -> int:
    """Minutes east of UTC for this shop."""
    if reseller is None:
        return 0
    own = getattr(reseller, "tz_min", None)
    if own is not None:
        return int(own)
    from app import currency
    return 420 if currency.mode_of(reseller) != currency.USD else 0


def set_for(reseller):
    return _current.set(offset_of(reseller))


def reset(token) -> None:
    _current.reset(token)


def current() -> int:
    return int(_current.get() or 0)


def utc_label(minutes: int) -> str:
    """'UTC', 'UTC+7', 'UTC-3:30'."""
    m = int(minutes)
    if m == 0:
        return "UTC"
    hours, mins = divmod(abs(m), 60)
    return f"UTC{'+' if m > 0 else '-'}{hours}" + (f":{mins:02d}" if mins else "")


def label(minutes: int | None = None) -> str:
    """The zone's short name next to a time: Indonesia's three zones by name in a shop
    that shows rupiah ('WIB'), a UTC offset everywhere else ('UTC+7')."""
    m = current() if minutes is None else int(minutes)
    if m in INDONESIA:
        from app import currency
        if currency.shows_rupiah():
            return INDONESIA[m]
    return utc_label(m)


def local(v: dt.datetime | None, minutes: int | None = None) -> dt.datetime | None:
    if v is None:
        return None
    if v.tzinfo is None:
        v = v.replace(tzinfo=dt.timezone.utc)
    return v.astimezone(dt.timezone(dt.timedelta(minutes=current() if minutes is None else minutes)))


def short(v: dt.datetime | None) -> str:
    """'12/12 21:05' (day/month, 24 h); with the year when it is not this year."""
    x = local(v)
    if x is None:
        return ""
    this_year = local(dt.datetime.now(dt.timezone.utc)).year
    return x.strftime("%d/%m %H:%M") if x.year == this_year else x.strftime("%d/%m/%y %H:%M")


def full(v: dt.datetime | None) -> str:
    """'12/12/2026 21:05 WIB'."""
    x = local(v)
    return f"{x.strftime('%d/%m/%Y %H:%M')} {label()}" if x else ""


def parse_offset(raw: str | None) -> int | None:
    """'+7', '-5', '5:30', 'UTC+7', 'GMT-3', 'WIB' -> minutes east of UTC. None when
    the text is not a zone this clock can show."""
    text = (raw or "").strip().lower().replace(" ", "")
    if text in _NAMES:
        return _NAMES[text]
    m = re.fullmatch(r"(?:utc|gmt)?([+-]?)(\d{1,2})(?:[:.](\d{2}))?", text)
    if not m:
        return None
    minutes = int(m.group(2)) * 60 + int(m.group(3) or 0)
    if int(m.group(3) or 0) >= 60:
        return None
    minutes = -minutes if m.group(1) == "-" else minutes
    return minutes if MIN_OFFSET <= minutes <= MAX_OFFSET else None
