"""The currency a shop's customers read prices in (a shop owner in Indonesia asked for it,
2026-11-29): dollars (the default), rupiah, or both, at the shop's QRIS rate
(payments.kasera_rate). Balances, payments and the owner's own screens stay in
dollars; only what a customer reads changes. It is set for one update (the shop
bot's Context middleware) or for one background pass over a shop (`with_shop`),
and read by texts.money()."""
from __future__ import annotations

import contextvars
import functools
from decimal import ROUND_UP, Decimal

USD, IDR, BOTH = "usd", "idr", "both"
MODES = (USD, IDR, BOTH)
_current: contextvars.ContextVar = contextvars.ContextVar("shop_currency", default=None)


def mode_of(reseller) -> str:
    mode = getattr(reseller, "price_currency", None)
    return mode if mode in MODES else USD


def for_shop(reseller) -> tuple[str, Decimal] | None:
    """(mode, rupiah for $1) when this shop shows rupiah and has a QRIS rate now;
    None = dollars (the default, or no rate to convert with)."""
    if reseller is None or mode_of(reseller) == USD:
        return None
    from app import payments
    rate = payments.kasera_rate(reseller)
    return (mode_of(reseller), Decimal(rate)) if rate else None


def current() -> tuple[str, Decimal] | None:
    return _current.get()


def shows_rupiah() -> bool:
    return current() is not None


def rupiah_only() -> bool:
    shown = current()
    return shown is not None and shown[0] == IDR


def set_for(reseller):
    return _current.set(for_shop(reseller))


def reset(token) -> None:
    _current.reset(token)


def with_shop(fn):
    """For a background function given a shop (a Reseller argument): what it draws
    for that shop's customers is in the shop's currency."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        from app.models import Reseller
        from app import clock, shoplink
        shop = kwargs.get("reseller") or next((a for a in args if isinstance(a, Reseller)), None)
        token = _current.set(for_shop(shop))
        tick = clock.set_for(shop)              # and its times in the shop's zone (app/clock.py)
        link = shoplink.set_for(shop)           # and the owner's own link on its cards (app/shoplink.py)
        try:
            return await fn(*args, **kwargs)
        finally:
            shoplink.reset(link)
            clock.reset(tick)
            _current.reset(token)
    return wrapper


def rupiah_of(amount, rate) -> str:
    """Dollars as rupiah at `rate`, rounded UP to a whole rupiah (what a QR asks for it)."""
    value = Decimal(str(amount or 0))
    n = int((abs(value) * Decimal(rate)).to_integral_value(rounding=ROUND_UP))
    return ("-" if value < 0 else "") + "Rp " + f"{n:,}".replace(",", ".")
