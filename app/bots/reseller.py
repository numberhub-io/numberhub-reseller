"""A reseller's selling bot: what their customers see, plus the owner's admin
panel. One router per reseller (build_router), mounted on that bot's own
Dispatcher by app.runtime."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import hashlib
import re
import time
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app import clock, currency, payments, repo, selling, shoplink
from app.bots import errors
from app.bots.callbacks import (AZ, Adm, Buy, BuyOp, Car, Cty, Em, Es, Lang, Nav, Noop, Ord, OrdNow, OrdPage, Pay, Px,
                                Rn, Svc, SvcPage)
from app.catalog_ui import ANY_OTHER, LETTERS, POPULAR, by_letter, icon, letter_counts, more_popular, nice_name
from app.i18n import LANGS, resolve, t
from app.models import Member, Order, Reseller
from app.selling import SellError
from app.texts import (after_credit_kb, carrier_name, days_label, esc, esim_card, money, order_card, proxy_card,
                       rent_period, rent_service_label, usd)

log = logging.getLogger(__name__)
AZ_PAGE = 30
POPULAR_CODES = {code for code, _icon, _name in POPULAR}
CTY_PAGE = 15
# What a row of "My orders" starts with: the result, and only once there is one.
# ✅ = delivered and charged, ❌ = it ended with nothing delivered and nothing charged.
# An order still running carries no mark at all. The hourglass an expired order used
# to carry read, on a row from days ago, as "still waiting, my money is still held"
# (a shop owner's report, 2026-12-12).
STATUS_ICON = {"received": "✅", "completed": "✅", "canceled": "❌", "expired": "❌", "failed": "❌"}


def order_mark(o) -> str:
    if getattr(o, "settled", None) == Order.CHARGED:
        return "✅"
    return STATUS_ICON.get(o.status, "")


class AdminForm(StatesGroup):
    add = State()
    remove = State()
    markup = State()
    welcome = State()
    support = State()
    broadcast = State()
    block = State()
    price_app = State()        # custom price: which app (typed name)
    price_country = State()    # ...which country (typed name), app in state data
    price_value = State()      # ...the price, app + country in state data
    profit_cap = State()
    dep_info = State()         # the owner's payment details for deposits
    dep_min = State()
    pay_note = State()         # the owner's own text on the automatic top-up screen
    dep_amount = State()       # approve a deposit with another amount (deposit id in state data)
    tz = State()               # the shop's time zone, typed as a UTC offset
    lookup = State()           # one customer's purchases: their ID or @username
    channel = State()          # the owner's channel: a post forwarded from it, or its @username
    link = State()             # the owner's own link: a button text and an address
    pay_key = State()          # an OxaPay key / @CryptoBot token / KaseraPay key (provider in state data)
    kasera_rate = State()      # rupiah for one dollar in this shop
    kasera_extra = State()     # percent on top of today's rate


class DepositForm(StatesGroup):
    amount = State()           # the customer: how much they paid
    proof = State()            # ...and the transaction ID or a screenshot


class PayForm(StatesGroup):
    amount = State()           # the customer types an amount for an automatic payment link


class EmailForm(StatesGroup):
    site = State()             # email codes: the customer may type the name of a site


class EsimForm(StatesGroup):
    region = State()           # eSIM: the customer may type the name of a destination


class RentForm(StatesGroup):
    find = State()             # rentals: a typed name finds a country, or what the number is for


class Context(BaseMiddleware):
    """Loads the reseller and the member for every update; stops paused bots and
    blocked members before any handler runs."""

    def __init__(self, reseller_id: int):
        self.reseller_id = reseller_id

    async def __call__(self, handler, event, data):
        # Private chats only: an order card shown in a group would hand the
        # member's number and SMS code to everyone in it.
        chat = event.chat if isinstance(event, Message) else (event.message.chat if event.message else None)
        if chat is None or chat.type != "private":
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer()
                except Exception:  # noqa: BLE001
                    pass
            return None
        reseller = await repo.get_reseller(self.reseller_id)
        user = data.get("event_from_user")
        if reseller is None or user is None:
            return None
        is_owner = user.id == reseller.owner_id
        state = data.get("state")
        if await _leave_form(event, state):
            await _prompt_expired(event)
            return None
        await _leave_list(event, state)
        member = await repo.get_or_create_member(reseller.id, user.id, user.username, user.full_name,
                                                 resolve(user.language_code))
        lang = member.language or "en"
        # A paused shop still lets customers open and cancel the orders they
        # already have (their order card buttons); everything else says paused.
        own_order = isinstance(event, CallbackQuery) and (
            (event.data or "").startswith(("o:", "opg:")) or event.data == "n:orders")
        own_order = own_order or (isinstance(event, Message) and (event.text or "").split()[:1] == ["/orders"])
        if reseller.status != Reseller.ACTIVE and not is_owner and not own_order:
            await _reply(event, t(lang, "bot_paused"))
            return None
        if member.is_blocked and not is_owner:
            await _reply(event, t(lang, "blocked"))
            return None
        data.update(reseller=reseller, member=member, lang=lang, is_owner=is_owner)
        if not is_owner:
            await _note_steps(event, reseller.id, member.id)
        token = currency.set_for(reseller)          # prices in the shop's currency (app/currency.py)
        tick = clock.set_for(reseller)              # times in the shop's zone (app/clock.py)
        link = shoplink.set_for(reseller)           # the owner's own link under the buying screens (app/shoplink.py)
        try:
            return await handler(event, data)
        finally:
            shoplink.reset(link)
            clock.reset(tick)
            currency.reset(token)
            await _stamp_form(state)


def _step_of(event) -> str | None:
    """Which step of the way to a purchase this tap is (repo.STEPS), from the button's
    own data. None = none of them."""
    if isinstance(event, Message):
        # Plain text outside a form is a search for something to buy.
        return "browse" if event.text and not event.text.startswith("/") else None
    data = event.data or ""
    if data.startswith("c:"):
        return "price"
    if data.startswith("b:"):
        return "buy"
    if data.startswith(("e:", "px:", "rn:", "es:")):       # email codes, proxy data, rentals, eSIM
        a = data.split(":", 2)[1] if data.count(":") else ""
        return "buy" if a == "buy" else "price" if a in ("ok", "dom", "pkg") else "browse"
    if data.startswith(("s:", "sp:", "az:", "n:buy", "n:apps", "n:search")):
        return "browse"
    if data.startswith(("n:deposit", "n:balance", "p:")):
        return "topup"
    return None


async def _note_steps(event, reseller_id: int, member_id: int) -> None:
    """Count how far this customer got today. Counting must never cost them a tap."""
    try:
        await repo.note_step(reseller_id, member_id, "open")
        step = _step_of(event)
        if step:
            await repo.note_step(reseller_id, member_id, step)
    except Exception:  # noqa: BLE001
        log.warning("step not counted for member %s", member_id, exc_info=True)


def _gap_button(kb, reseller: Reseller, member: Member, lang: str, price) -> bool:
    """On a price the balance does not cover: one tap opens a payment for what is
    missing (never less than the smallest payment this shop takes). False = no such
    button was added: the shop takes no automatic payment, or the amount is more than
    one payment can be, and the caller keeps its own way to Add balance.

    Until 2026-11-25 the button there opened the balance screen: three more taps and an
    amount to work out. Of 705 customers 28 had ever opened a payment."""
    if not payments.connected(reseller):
        return False
    gap = Decimal(price) - member.available
    if gap <= 0:
        return False
    low, high = pay_limits(reseller)
    amount = max(gap, low).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    if amount > high:
        return False
    kb.button(text=t(lang, "btn_topup_gap", amount=money(amount)), callback_data=Pay(a="amt", c=int(amount * 100)))
    return True


def _buy_row(kb, reseller: Reseller | None, member: Member, lang: str, price, label: str, data) -> str:
    """The action of a price screen. With enough balance: the purchase. Without: the way
    to the missing money, and the purchase is not offered, because it cannot work.
    Returns the line that says how much is missing ("" when nothing is).

    Until 2026-11-25 "Buy" came first whatever the balance: a new customer tapped it,
    got an error, and only then met "Add balance"."""
    price = Decimal(price)
    if member.available >= price:
        kb.button(text=label, callback_data=data)
        return ""
    if reseller is None or not _gap_button(kb, reseller, member, lang, price):
        kb.button(text=t(lang, "btn_topup"), callback_data=Nav(to="balance"))
    if reseller is not None and getattr(member, "id", None) and member.telegram_id != reseller.owner_id:
        try:        # counted: this customer saw a price their balance does not cover
            asyncio.ensure_future(repo.note_step(reseller.id, member.id, "short"))
        except RuntimeError:
            pass
    return t(lang, "confirm_short", amount=money(price - member.available))


# The buttons that belong to each form. Anything else ends it.
_FORM_BUTTONS = {"AdminForm": ("a:", "d:"), "EmailForm": ("e:",), "PayForm": ("p:",), "DepositForm": (),
                 "EsimForm": ("es:",), "RentForm": ("rn:",)}


# An owner's prompt takes the next text this long. The owner's chat fills with notices
# (deposits, payments, the daily report) that push a prompt out of sight: a search typed
# hours later was saved as the welcome text, and "15" as the commission. A customer's
# form has no limit: the prompt is still the last thing on their screen.
FORM_TTL_SEC = 15 * 60
PROMPT_EXPIRED = ("⌛ <b>Not saved.</b> That prompt was open for more than 15 minutes, so this message was not "
                  "used for it. Open it again in the ⚙️ Admin panel and send it once more.")


async def _leave_form(event, state: FSMContext | None) -> bool:
    """A form (an owner's prompt, a top-up amount, a deposit's proof, an email site)
    ends as soon as its user does anything else: a command, or a button outside it.
    Otherwise a later search ("whatsapp") went out to every customer as a broadcast,
    was filed with the owner as a deposit's proof, or opened a payment for "5".

    An owner's prompt also ends by age (FORM_TTL_SEC since its last step). True = the
    message in hand was meant for a prompt that is too old: it is not handled at all,
    and the owner is told."""
    if state is None:
        return False
    current = await state.get_state()
    group = (current or "").split(":", 1)[0]
    if group not in _FORM_BUTTONS:
        return False
    if isinstance(event, Message):
        leaving = (event.text or "").startswith("/")
        if not leaving and group == "AdminForm":
            at = (await state.get_data()).get("form_at")
            if at is not None and time.monotonic() - at > FORM_TTL_SEC:
                await state.set_state(None)
                if current == "AdminForm:pay_key":
                    try:
                        await event.delete()        # a gateway key pasted into the old prompt
                    except Exception:  # noqa: BLE001
                        pass
                return True
    else:
        leaving = not (event.data or "").startswith(_FORM_BUTTONS[group])
    if leaving:
        await state.set_state(None)
    return False


async def _stamp_form(state: FSMContext | None) -> None:
    """Each step of an owner's prompt restarts its clock."""
    if state is None:
        return
    if (await state.get_state() or "").startswith("AdminForm:"):
        await state.update_data(form_at=time.monotonic())


async def _prompt_expired(event) -> None:
    kb = InlineKeyboardBuilder()
    kb.button(text="⚙️ Admin panel", callback_data=Adm(a="home"))
    try:
        await event.answer(PROMPT_EXPIRED, reply_markup=kb.as_markup())
    except Exception:  # noqa: BLE001
        pass


# The buttons of an app's country list and of what it leads to: its pages, a country
# (the price to confirm), the purchase (one that fails comes back to the list; one that
# succeeds leaves it, see `buy`), the page-number button. Anything else leaves the list.
_LIST_BUTTONS = ("s:", "c:", "b:", "bo:", "cr:", "x:")


async def _leave_list(event, state: FSMContext | None) -> None:
    """Text typed on an app's country list is searched among that app's countries.
    That ends when the customer goes anywhere else. Until 2026-11-25 the app of the
    last list they had looked at was used on every later screen: "tg" typed in the
    menu gave Togo, "tw" Taiwan."""
    if state is None:
        return
    if isinstance(event, Message):
        leaving = (event.text or "").startswith("/")
    else:
        leaving = not (event.data or "").startswith(_LIST_BUTTONS)
    if leaving and (await state.get_data()).get("svc"):
        await state.update_data(svc=None, cpage=None)


def _tok(*parts) -> str:
    """A short mark of what a button was made for. A list is kept per customer and
    its buttons name a place in it: an old button must not act on a newer list."""
    return hashlib.blake2s("|".join(str(p) for p in parts).encode(), digest_size=3).hexdigest()


async def _reply(event, text: str) -> None:
    try:
        if isinstance(event, CallbackQuery):
            await event.answer(re.sub(r"<[^>]+>", "", text), show_alert=True)
        elif isinstance(event, Message):
            await event.answer(text)
    except Exception:  # noqa: BLE001
        pass


async def _show(target, text: str, kb=None) -> None:
    """Edit the message a button belongs to; for a command, send a new one."""
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
            return
        except Exception as exc:  # noqa: BLE001
            if "not modified" in str(exc):
                return
        await target.message.answer(text, reply_markup=kb, disable_web_page_preview=True)
    else:
        await target.answer(text, reply_markup=kb, disable_web_page_preview=True)


def support_label(reseller: Reseller, lang: str) -> str:
    return esc(reseller.support_contact) if reseller.support_contact else t(lang, "support_default")


def support_url(reseller: Reseller) -> str | None:
    c = (reseller.support_contact or "").strip()
    if re.fullmatch(r"@[A-Za-z0-9_]{4,32}", c):
        return f"https://t.me/{c[1:]}"
    if re.fullmatch(r"https://\S{4,200}", c):
        return c
    return None


# ─── screens ─────────────────────────────────────────────────────────────────
async def menu_screen(reseller: Reseller, member: Member, lang: str, is_owner: bool):
    title = esc(reseller.bot_title or reseller.bot_username or "our shop")
    head = esc(reseller.welcome_text) if reseller.welcome_text else t(lang, "welcome_default", bot=title)
    text = f"{head}\n\n{t(lang, 'menu_balance', balance=money(member.available))}"
    if not member.last_service:
        # Someone who has not bought yet reads how it works before any price.
        text = f"{head}\n\n{t(lang, 'menu_promise')}\n\n{t(lang, 'menu_balance', balance=money(member.available))}"
    kb = InlineKeyboardBuilder()
    kb.button(text=t(lang, "btn_buy"), callback_data=Nav(to="buy"))
    # Search sits at the top. Typing a name always worked, but until 2026-11-25 no button
    # said so and the menu did not mention it.
    kb.button(text=t(lang, "btn_search"), callback_data=Nav(to="search"))
    sizes = [2]
    # Any website can be typed, so the button does not wait for the list of the sites most
    # asked for: when that list is empty or cannot be read, the screen still offers "Any website".
    if selling.email_on(reseller):
        kb.button(text=t(lang, "btn_email"), callback_data=Em(a="home"))
        sizes.append(1)
    if selling.proxy_on(reseller) and await selling.proxy_packages(reseller):
        kb.button(text=t(lang, "btn_proxy"), callback_data=Px(a="home"))
        sizes.append(1)
    if selling.rent_on(reseller) and await selling.rent_periods(reseller):
        kb.button(text=t(lang, "btn_rent"), callback_data=Rn(a="home"))
        sizes.append(1)
    if selling.esim_on(reseller) and await selling.esim_regions(reseller):
        kb.button(text=t(lang, "btn_esim"), callback_data=Es(a="home"))
        sizes.append(1)
    if member.last_service and member.last_country:
        from app.numberhub import flag
        name = await display_name(reseller, member.last_service)
        last = [o for o in await repo.member_orders(member.id, limit=10)
                if getattr(o, "kind", "sms") == "sms" and o.service == member.last_service]
        emoji = flag(last[0].country_iso) if last else ""
        kb.button(text=t(lang, "btn_again", service=name[:24], flag=emoji).strip(), callback_data=Nav(to="again"))
        sizes.append(1)
    kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
    kb.button(text=t(lang, "btn_balance"), callback_data=Nav(to="balance"))
    sizes.append(2)
    if payments.connected(reseller) or reseller.deposit_info:
        kb.button(text=t(lang, "btn_topup"), callback_data=Nav(to="deposit"))     # it was two taps away
        sizes.append(1)
    kb.button(text=t(lang, "btn_language"), callback_data=Nav(to="lang"))
    kb.button(text=t(lang, "btn_terms"), callback_data=Nav(to="terms"))
    sizes.append(2)
    help_url = support_url(reseller)
    if help_url:
        kb.button(text=t(lang, "btn_support"), url=help_url)
        sizes.append(1)
    if is_owner:
        kb.button(text="⚙️ Admin panel", callback_data=Adm(a="home"))
        sizes.append(1)
    kb.adjust(*sizes)
    return text, shoplink.under(kb.as_markup())


def terms_screen(lang: str):
    """The terms of use: how payment, cancelling, rentals, eSIM, proxies and the
    balance work, so the same questions need no answer by hand."""
    orders = t(lang, "btn_orders").split(" ", 1)[-1]
    kb = InlineKeyboardBuilder()
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    return t(lang, "terms_text", orders=orders), kb.as_markup()


async def display_name(reseller: Reseller, code: str) -> str:
    return nice_name(code, selling.service_name(await selling.services(reseller), code))


def _svc_label(reseller: Reseller, code: str, name: str) -> str:
    """'💬 WhatsApp · $0.24+' — the + marks the cheapest country's price."""
    low = selling.from_price(reseller.id, code)
    return f"{icon(code)} {name}" + (f" · {money(low)}+" if low is not None else "")


def _pairs(n: int) -> list[int]:
    return [2] * (n // 2) + ([1] if n % 2 else [])


async def services_screen(reseller: Reseller, lang: str):
    """Popular apps first, one tap away; then the next most popular; then A–Z.
    Typing a name works on every screen."""
    items = await selling.services(reseller)
    have = {s["code"] for s in items}
    kb = InlineKeyboardBuilder()
    # First what fits every customer: search, and "any other app". "Any other" was the
    # last of 24 buttons until 2026-11-25 (the platform's owner: "must be first").
    if ANY_OTHER in have:
        kb.button(text=t(lang, "btn_any_other"), callback_data=Svc(code=ANY_OTHER, page=0))
    kb.button(text=t(lang, "btn_search"), callback_data=Nav(to="search"))
    sizes = [2 if ANY_OTHER in have else 1]
    shown = 0
    for code, _icon, name in POPULAR:
        if code in have:
            kb.button(text=_svc_label(reseller, code, name)[:40], callback_data=Svc(code=code, page=0))
            shown += 1
    sizes += _pairs(shown)
    if more_popular(items):
        kb.button(text=t(lang, "btn_more_popular"), callback_data=AZ(l="+"))
        sizes.append(1)
    kb.button(text=t(lang, "btn_all_services", n=len(items)), callback_data=AZ())
    sizes.append(1)
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    sizes.append(1)
    kb.adjust(*sizes)
    return t(lang, "svc_title"), kb.as_markup()


def search_screen(lang: str):
    """What the Search button opens: what to type, and the two lists for someone who would rather tap."""
    kb = InlineKeyboardBuilder()
    kb.button(text=t(lang, "btn_any_other"), callback_data=Svc(code=ANY_OTHER, page=0))
    kb.button(text=t(lang, "btn_buy"), callback_data=Nav(to="buy"))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(1)
    return t(lang, "search_prompt"), kb.as_markup()


async def az_screen(reseller: Reseller, lang: str, letter: str = "", page: int = 0):
    """letter "" = the A–Z grid (also "*", the old "all services" button);
    "+" = more popular apps; "A".."Z"/"#" = that letter's apps, A to Z.
    App buttons carry no icon: 800 identical 📱 made the list a wall."""
    items = await selling.services(reseller)
    kb = InlineKeyboardBuilder()
    if letter in ("", "*"):
        counts = letter_counts(items)
        letters = [x for x in LETTERS if counts.get(x)]
        for x in letters:
            kb.button(text=x, callback_data=AZ(l=x))
        kb.button(text=t(lang, "btn_back"), callback_data=Nav(to="buy"))
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        kb.adjust(*([6] * (len(letters) // 6) + ([len(letters) % 6] if len(letters) % 6 else [])), 2)
        return t(lang, "az_title", n=len(items)), kb.as_markup()
    if letter == "+":
        for s in more_popular(items):
            kb.button(text=nice_name(s["code"], s["name"])[:32], callback_data=Svc(code=s["code"], page=0))
        kb.button(text=t(lang, "btn_all_services", n=len(items)), callback_data=AZ())
        kb.button(text=t(lang, "btn_back"), callback_data=Nav(to="buy"))
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        kb.adjust(*_pairs(len(more_popular(items))), 1, 2)
        return t(lang, "more_title"), kb.as_markup()
    rows = by_letter(items, letter)
    pages = max(1, (len(rows) + AZ_PAGE - 1) // AZ_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * AZ_PAGE:(page + 1) * AZ_PAGE]
    for name, code in chunk:
        kb.button(text=name[:32], callback_data=Svc(code=code, page=0))
    sizes = _pairs(len(chunk))
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(("⬅️", AZ(l=letter, page=page - 1)))
        nav.append((f"{page + 1}/{pages}", Noop()))
        if page < pages - 1:
            nav.append(("➡️", AZ(l=letter, page=page + 1)))
        for txt, cb in nav:
            kb.button(text=txt, callback_data=cb)
        sizes.append(len(nav))
    kb.button(text=t(lang, "btn_letters"), callback_data=AZ())
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    sizes.append(2)
    kb.adjust(*sizes)
    return t(lang, "az_letter", letter=letter, n=len(rows)), kb.as_markup()


def shown_rate(reseller: Reseller, r: dict) -> int | None:
    """The success % a shop shows for a country: how often a number for this app there
    got its code in the last 30 days. None when the owner has not switched it on, or
    when too few numbers were sold there to know."""
    if not getattr(reseller, "show_rate", None):
        return None
    rate = r.get("rate")
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= rate <= 100:
        return None
    return int(rate)


def _country_label(r: dict, rate: int | None = None) -> str:
    label = f"{r['emoji']} {r.get('name') or r['country']} · {money(r['member_price'])}"
    if rate is not None:
        label += f" · {rate}%"
    if not r.get("in_stock"):
        label += " ⏳"
    return label[:60]


def listed_countries(reseller: Reseller, rows: list[dict]) -> list[dict]:
    """The countries a shop lists for an app: those that have a number right now.
    The ones that have none are left out unless the owner lists them, because an order
    that starts with no number ends with a code about one time in fifty (and a typed
    name still finds them). When no country has a number, all are listed, so the list
    is never empty for an app that only needs a moment."""
    if getattr(reseller, "hide_empty", None) == 0:
        return rows
    return [r for r in rows if r.get("in_stock")] or rows


async def countries_screen(reseller: Reseller, lang: str, code: str, page: int = 0):
    rows = listed_countries(reseller, await selling.countries(reseller, code))
    name = await display_name(reseller, code)
    kb = InlineKeyboardBuilder()
    if not rows:
        kb.button(text=t(lang, "btn_back"), callback_data=Nav(to="apps"))
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        kb.adjust(2)
        return f"<b>{esc(name)}</b>\n\n{t(lang, 'cty_empty')}", kb.as_markup()
    pages = max(1, (len(rows) + CTY_PAGE - 1) // CTY_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * CTY_PAGE:(page + 1) * CTY_PAGE]
    for r in chunk:
        kb.button(text=_country_label(r, shown_rate(reseller, r)), callback_data=Cty(code=code, cc=str(r["country"])))
    nav = 0
    if pages > 1:
        if page > 0:
            kb.button(text="⬅️", callback_data=Svc(code=code, page=page - 1))
            nav += 1
        kb.button(text=f"{page + 1}/{pages}", callback_data=Noop())
        nav += 1
        if page < pages - 1:
            kb.button(text="➡️", callback_data=Svc(code=code, page=page + 1))
            nav += 1
    find = 0
    if pages > 1:
        kb.button(text=t(lang, "btn_search"), callback_data=Noop(k="fc"))     # tells them to type a country
        find = 1
    kb.button(text=t(lang, "btn_back"), callback_data=Nav(to="apps"))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(*([1] * len(chunk)), *([nav] if nav else []), *([1] if find else []), 2)
    text = t(lang, "cty_title", service=esc(name), n=len(rows))
    if any(shown_rate(reseller, r) is not None for r in chunk):
        text += f"\n<i>{t(lang, 'cty_rate_legend')}</i>"
    if any(not r.get("in_stock") for r in chunk):
        text += f"\n<i>{t(lang, 'cty_legend')}</i>"
    return text, kb.as_markup()


async def confirm_screen(reseller: Reseller, member: Member, lang: str, code: str, cc: str, note: str = "",
                         back_page: int = 0):
    rows = await selling.countries(reseller, code)
    row = next((r for r in rows if str(r["country"]) == str(cc)), None)
    kb = InlineKeyboardBuilder()
    if row is None:
        kb.button(text=t(lang, "btn_back"), callback_data=Svc(code=code, page=back_page))
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        kb.adjust(2)
        return t(lang, "err_sold_out"), kb.as_markup()
    name = await display_name(reseller, code)
    price = row["member_price"]
    if member.available < price:
        # Not enough for it: after a top-up one tap brings the customer back here.
        selling.remember_route(member.id, code, str(cc), name, row["emoji"])
    rate = shown_rate(reseller, row)
    text = t(lang, "confirm", service=esc(name), flag=row["emoji"], country=esc(row.get("name") or cc),
             price=money(price), rate=t(lang, "confirm_rate", rate=rate) if rate is not None else "",
             available=money(member.available))
    if not row.get("in_stock"):
        text += t(lang, "confirm_queued")
    # This app's codes rarely arrive here: say so before the purchase, and offer the
    # countries where they do (selling.weak_route).
    better = []
    if selling.weak_route(row):
        better = selling.better_countries(listed_countries(reseller, rows), row)
        text += "\n\n" + t(lang, "confirm_low" if better else "confirm_low_alone", service=esc(name),
                             country=esc(row.get("name") or cc))
    if note:
        text = f"{note}\n\n{text}"
    ops = selling.offered_carriers(reseller, row)
    mine = selling.chosen_carrier(member.id, code, str(cc)) if ops else None
    if mine and mine not in ops:
        selling.choose_carrier(member.id, code, str(cc), None)
        mine = None
    # Where a carrier is shown, the purchase button carries the one shown.
    short = _buy_row(kb, reseller, member, lang, price, t(lang, "btn_confirm", price=money(price)),
                     BuyOp(code=code, cc=str(cc), cents=int(price * 100), op=mine or "-") if ops
                     else Buy(code=code, cc=str(cc), cents=int(price * 100)))
    if short:
        text += "\n\n" + short
    sizes = [1]
    if ops:
        # The carrier this customer chose for this app here, on the button that changes it.
        kb.button(text=t(lang, "carrier_line", carrier=carrier_name(mine) if mine else t(lang, "carrier_any")),
                  callback_data=Car(code=code, cc=str(cc)))
        sizes.append(1)
    for r in better:
        kb.button(text=_country_label(r, shown_rate(reseller, r)), callback_data=Cty(code=code, cc=str(r["country"])))
        sizes.append(1)
    kb.button(text=t(lang, "btn_back"), callback_data=Svc(code=code, page=back_page))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    sizes.append(2)
    kb.adjust(*sizes)
    return text, shoplink.under(kb.as_markup())


async def carrier_screen(reseller: Reseller, member: Member, lang: str, code: str, cc: str):
    """The carriers of one country for one app. None when there is no choice to make."""
    rows = await selling.countries(reseller, code)
    row = next((r for r in rows if str(r["country"]) == str(cc)), None)
    ops = selling.offered_carriers(reseller, row)
    if not ops:
        return None
    stocked = await selling.carriers_in_stock(reseller, code, str(cc))
    mine = selling.chosen_carrier(member.id, code, str(cc))
    if mine not in ops:
        mine = None
    kb = InlineKeyboardBuilder()
    kb.button(text=("" if mine else "✅ ") + t(lang, "btn_carrier_any"), callback_data=Car(code=code, cc=str(cc), op="-"))
    waits = False
    for op in ops:
        empty = stocked is not None and op not in stocked
        waits = waits or empty
        kb.button(text=("✅ " if op == mine else "") + carrier_name(op) + (" ⏳" if empty else ""),
                  callback_data=Car(code=code, cc=str(cc), op=op))
    kb.button(text=t(lang, "btn_back"), callback_data=Cty(code=code, cc=str(cc)))
    kb.adjust(1, *([2] * (len(ops) // 2)), *([1] if len(ops) % 2 else []), 1)
    text = t(lang, "carrier_title", service=esc(await display_name(reseller, code)), flag=row["emoji"],
             country=esc(row.get("name") or cc))
    if waits:
        text += f"\n\n<i>{t(lang, 'cty_legend')}</i>"
    return text, kb.as_markup()


def _order_label(o, lang: str) -> str:
    """One row of an order list: its result (when it has one), when it was ordered in
    the shop's time, what it is and its price. The price is last: a narrow screen cuts
    the end of a button, and the time and the number are what tell two rows apart."""
    from app.numberhub import flag
    kind = getattr(o, "kind", "sms")
    price = money(o.member_price)
    number = o.phone and ("+" + o.phone.lstrip("+")) or ""
    mark = order_mark(o)
    if kind == "esim":
        body = f"🌍 {o.service_name or o.service} · {price}"
    elif kind == "rent":
        if o.status in ("waiting", "received"):
            mark = "✅"                    # a rental that is running
        body = f"📅 {rent_service_label(lang, o.service, o.service_name)} · {flag(o.country_iso)} {number} · {price}"
    elif kind == "proxy":
        body = f"🌐 {o.country} GB · {price}"
    elif kind == "email":
        body = f"📧 {o.service_name or o.service} · {price}"
    else:
        body = f"{o.service_name or o.service} · {flag(o.country_iso)} {number} · {price}"
    when = clock.short(getattr(o, "created_at", None))
    return " ".join(x for x in (mark, when, "·" if when else "", body) if x)


ORDERS_PER_PAGE = 10


async def orders_screen(member: Member, lang: str, page: int = 0):
    """My orders: what the customer is still using first (📌: an active proxy, a running
    rental, a recent eSIM: its login, number or QR must never fall off the list), then
    every other order, newest first, ORDERS_PER_PAGE a page with ◀ ▶."""
    pinned = await repo.member_in_use(member.id)
    skip = tuple(o.id for o in pinned)
    total = await repo.member_order_count(member.id, exclude=skip)
    pages = max(1, -(-total // ORDERS_PER_PAGE))
    page = max(0, min(int(page), pages - 1))
    rows = await repo.member_orders(member.id, limit=ORDERS_PER_PAGE, offset=page * ORDERS_PER_PAGE, exclude=skip)
    kb = InlineKeyboardBuilder()
    if not rows and not pinned:
        kb.button(text=t(lang, "btn_buy"), callback_data=Nav(to="buy"))
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        kb.adjust(1)
        return t(lang, "orders_empty"), kb.as_markup()
    sizes = []
    for o in (pinned if page == 0 else []):
        kb.button(text=("📌 " + _order_label(o, lang))[:64], callback_data=Ord(a="view", id=o.id))
        sizes.append(1)
    for o in rows:
        kb.button(text=_order_label(o, lang)[:64], callback_data=Ord(a="view", id=o.id))
        sizes.append(1)
    if pages > 1:
        nav = 0
        if page > 0:
            kb.button(text=f"◀️ {page}/{pages}", callback_data=OrdPage(page=page - 1)); nav += 1
        if page < pages - 1:
            kb.button(text=f"{page + 2}/{pages} ▶️", callback_data=OrdPage(page=page + 1)); nav += 1
        sizes.append(nav)
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    sizes.append(1)
    kb.adjust(*sizes)
    return t(lang, "orders_title") + "\n" + t(lang, "orders_legend", zone=clock.label()), kb.as_markup()


def balance_screen(reseller: Reseller, member: Member, lang: str):
    auto = bool(payments.connected(reseller))
    if auto:
        text = t(lang, "balance_auto", available=money(member.available), held=money(member.held),
                 id=member.telegram_id)
    else:
        text = t(lang, "balance", available=money(member.available), held=money(member.held),
                 id=member.telegram_id, support=support_label(reseller, lang))
    kb = InlineKeyboardBuilder()
    if auto or reseller.deposit_info:
        # Automatic payment links, or deposits the owner approves.
        kb.button(text=t(lang, "btn_topup"), callback_data=Nav(to="deposit"))
    url = support_url(reseller)
    if url:
        kb.button(text=t(lang, "btn_support"), url=url)
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(1)
    return text, kb.as_markup()


DEPOSIT_MAX = Decimal("10000")


def _cancel_member(lang: str):
    kb = InlineKeyboardBuilder()
    kb.button(text=t(lang, "btn_cancel"), callback_data=Nav(to="menu"))
    return kb.as_markup()


async def deposit_start(reseller: Reseller, member: Member, lang: str) -> tuple[str, object, bool]:
    """(text, keyboard, asking) for the customer's first deposit step. `asking`
    False = a refusal (one waiting already, too many today, deposits off)."""
    if not reseller.deposit_info:
        return balance_screen(reseller, member, lang) + (False,)
    waiting = await repo.pending_deposit(member.id)
    if waiting is not None:
        return t(lang, "dep_pending", n=waiting.number, amount=money(waiting.amount)), _cancel_member(lang), False
    if await repo.deposits_today(member.id) >= repo.DEPOSITS_PER_DAY:
        return t(lang, "dep_too_many"), _cancel_member(lang), False
    text = t(lang, "dep_how", info=esc(reseller.deposit_info))
    if reseller.deposit_min:
        text += "\n" + t(lang, "dep_min", min=money(reseller.deposit_min))
    return text, _cancel_member(lang), True


GATEWAY = {"ox": payments.OXAPAY, "cb": payments.CRYPTOBOT, "kq": payments.KASERA}
SHORT = {v: k for k, v in GATEWAY.items()}
# Built-in payments. Buttons made before every coin was offered carried these two
# codes; they still work. Coin and network names are the same in every language:
# they are what a wallet or an exchange shows.
NETWORK = {"nb": "usdt_bsc", "nt": "usdt_tron"}
COIN_ICON = {"USDT": "💵", "USDC": "💵", "DAI": "💵", "BTC": "₿"}


def rupiah(n) -> str:
    return "Rp " + f"{int(n):,}".replace(",", ".")


async def send_qris(target, p, lang: str) -> None:
    """A QRIS payment: the QR as a picture, the rupiah to pay and the dollars it adds."""
    d = payments.details(p)
    until = p.expires_at if p.expires_at is None or p.expires_at.tzinfo else p.expires_at.replace(tzinfo=dt.timezone.utc)
    left = int((until - dt.datetime.now(dt.timezone.utc)).total_seconds() // 60) if until else payments.INVOICE_MINUTES
    kb = InlineKeyboardBuilder()
    kb.button(text=t(lang, "btn_pay_check"), callback_data=Pay(a="chk", id=p.id))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(1)
    msg = target.message if isinstance(target, CallbackQuery) else target
    caption = t(lang, "pay_qris", idr=rupiah(d.get("idr", 0)), amount=money(p.amount), minutes=max(1, left))
    if d.get("fee_idr"):
        caption += "\n" + t(lang, "pay_qris_fee", fee=rupiah(d["fee_idr"]))
    await msg.answer_photo(BufferedInputFile(payments.qr_png(d.get("qr", "")), filename="qris.png"),
                           caption=caption + "\n\n" + t(lang, "pay_qris_phone"), reply_markup=kb.as_markup())


def address_screen(p, lang: str):
    """A built-in payment: where to send, exactly how much, on which network, until when."""
    d = payments.details(p)
    until = p.expires_at if p.expires_at is None or p.expires_at.tzinfo else p.expires_at.replace(tzinfo=dt.timezone.utc)
    left = int((until - dt.datetime.now(dt.timezone.utc)).total_seconds() // 60) if until else payments.BUILTIN_MINUTES
    kb = InlineKeyboardBuilder()
    kb.button(text=t(lang, "btn_pay_check"), callback_data=Pay(a="chk", id=p.id))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(1)
    # An exchange's withdrawal fee leaves the payment short: say so under the amount.
    return t(lang, "pay_address", amount=money(p.amount), pay_amount=esc(d.get("pay_amount", "")),
             coin=esc(d.get("pay_currency") or "USDT"),
             network=esc(d.get("network", "")), address=esc(d.get("address", "")),
             minutes=max(1, left)) + "\n\n" + t(lang, "pay_fee_note"), kb.as_markup()


def pay_limits(reseller: Reseller) -> tuple[Decimal, Decimal]:
    """The smallest and the largest automatic top-up in this shop (payments.limits)."""
    return payments.limits(reseller)


def rupiah_range(reseller: Reseller) -> tuple[int, int] | None:
    """The rupiah one QRIS payment can be in this shop: the gateway's own range,
    and never under the shop's smallest top-up. None = QRIS cannot take a top-up
    here (not connected, no rate, or the owner's minimum is above what a QR carries)."""
    lim = payments.method_limits(reseller, payments.KASERA) if payments.KASERA in payments.connected(reseller) else None
    if lim is None:
        return None
    low = max(lim[0], pay_limits(reseller)[0])
    if low > lim[1]:
        return None
    bottom = max(payments.Kasera.MIN_IDR, payments.usd_to_idr(reseller, low) or 0)
    ceiling = payments.deposit_idr_max(reseller)
    most = payments.idr_to_usd(reseller, ceiling)
    top = (ceiling if most is not None and most <= lim[1]
           else int(lim[1] * payments.kasera_rate(reseller)))
    return (bottom, top) if bottom <= top else None


def takes_rupiah(reseller: Reseller) -> bool:
    return rupiah_range(reseller) is not None


async def pay_amount_screen(reseller: Reseller, member: Member, lang: str):
    """Automatic top-up, step 1: the amount (and the link still open, if any)."""
    low, high = pay_limits(reseller)
    gates = payments.connected(reseller)
    qris = takes_rupiah(reseller)
    crypto = any(g != payments.KASERA for g in gates)
    # How this shop is paid, in its own words: a shop that only takes QRIS said
    # "You pay by crypto" until 2026-11-24.
    text = t(lang, "pay_pick_amount_qris" if qris and not crypto else "pay_pick_amount_both" if qris else "pay_pick_amount")
    # A shop that shows prices in rupiah only does not say "amounts are in dollars".
    if not currency.rupiah_only():
        text += "\n\n" + t(lang, "pay_usd_note")
        if qris:
            text += " " + t(lang, "pay_rate_note", usd=usd(Decimal("1")), idr=rupiah(payments.kasera_rate(reseller)))
    text += "\n" + t(lang, "dep_min", min=money(low))
    if getattr(reseller, "pay_note", None):
        text += "\n\n" + esc(reseller.pay_note)
    kb = InlineKeyboardBuilder()
    sizes = []
    open_ = await repo.open_payments(member.id)
    if open_ and open_[0].pay_url:
        text += "\n\n" + t(lang, "pay_open_hint", amount=money(open_[0].amount))
        kb.button(text=t(lang, "btn_pay_now", amount=money(open_[0].amount)), url=open_[0].pay_url)
        kb.button(text=t(lang, "btn_pay_check"), callback_data=Pay(a="chk", id=open_[0].id))
        sizes += [1, 1]
    elif open_ and (payments.details(open_[0]).get("address") or payments.details(open_[0]).get("qr")):
        # A built-in payment has an address instead of a link: one tap shows it again.
        qr = bool(payments.details(open_[0]).get("qr"))      # a QRIS payment has a QR, not an address
        text += "\n\n" + t(lang, "pay_open_hint_qr" if qr else "pay_open_hint_address", amount=money(open_[0].amount))
        kb.button(text=t(lang, "btn_pay_show_qr" if qr else "btn_pay_show", amount=money(open_[0].amount)),
                  callback_data=Pay(a="show", id=open_[0].id))
        kb.button(text=t(lang, "btn_pay_check"), callback_data=Pay(a="chk", id=open_[0].id))
        sizes += [1, 1]
    presets = payments.presets(reseller)
    for p in presets:
        # A shop paid only by QRIS shows what each amount is in rupiah.
        label = money(p) + (f" · {rupiah(payments.usd_to_idr(reseller, p))}" if qris and not crypto
                            and not currency.shows_rupiah()
                            and payments.takes(reseller, payments.KASERA, p) else "")
        kb.button(text=label, callback_data=Pay(a="amt", c=int(p * 100)))
    sizes += [2] * (len(presets) // 2) + ([1] if len(presets) % 2 else [])
    kb.button(text=t(lang, "btn_amount_other"), callback_data=Pay(a="other"))
    sizes.append(1)
    if reseller.deposit_info:
        kb.button(text=t(lang, "btn_pay_other_way"), callback_data=Nav(to="deposit_manual"))
        sizes.append(1)
    kb.button(text=t(lang, "btn_cancel"), callback_data=Nav(to="menu"))
    sizes.append(1)
    kb.adjust(*sizes)
    return text, kb.as_markup()


# ─── email codes ─────────────────────────────────────────────────────────────
EMAIL_SITES_SHOWN = 16
EMAIL_DOMAINS_PAGE = 10         # mailboxes on one page of a site's list
EMAIL_DOMAINS_MAX = 80          # ...and in the whole list (NumberHub offers about 47 for one site)
EMAIL_DOMAINS_FOUND = 20        # shown for a typed name
# The names everybody knows come before the rest. Until 2026-11-25 a shop showed the
# first 10 mailboxes and had no second page: for a site with little history those are
# the 10 cheapest, so gmail.com (the dearest, the most asked for and the one that
# delivers best) and icloud.com were never offered.
KNOWN_MAILBOXES = ("gmail.com", "outlook.com", "hotmail.com", "icloud.com", "yahoo.com", "gmx.com", "mail.com",
                   "email.com")
DELIVERY_MARK = {"high": "✅", "low": "⚠️"}


def email_home_screen(lang: str, sites: list[dict], note: str = ""):
    """Which site sends the code: the most asked for as buttons, or type a name."""
    kb = InlineKeyboardBuilder()
    # Any website comes first, as a button: many customers tap and never read that they can type.
    kb.button(text=t(lang, "btn_any_site"), callback_data=Em(a="ask"))
    for i, s in enumerate(sites[:EMAIL_SITES_SHOWN]):
        # A site found by name whose address is a guess shows the address too.
        label = str(s["name"])[:28] if s.get("known", True) else f'{str(s["name"])[:18]} · {s["site"]}'[:40]
        kb.button(text=label, callback_data=Em(a="site", i=i, t=_tok(s["site"])))
    n = len(sites[:EMAIL_SITES_SHOWN])
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(1, *([2] * (n // 2) + ([1] if n % 2 else []) + [1]))
    # "Or tap one that is often asked for" only when there is one to tap.
    tail = "\n" + t(lang, "email_type_any") if n else ""
    return ((note + "\n\n" if note else "") + t(lang, "email_pick_site") + tail, kb.as_markup())


def email_domains_screen(lang: str, site: dict, rows: list[dict], page: int = 0, only: list[int] | None = None):
    """Every mailbox the shop has for this site, EMAIL_DOMAINS_PAGE to a page. `only` =
    the places in `rows` that a typed name matched: those alone, and Back shows all."""
    kb = InlineKeyboardBuilder()
    places = list(range(len(rows))) if only is None else only[:EMAIL_DOMAINS_FOUND]
    pages = 1 if only is not None else max(1, -(-len(places) // EMAIL_DOMAINS_PAGE))
    page = max(0, min(page, pages - 1))
    chunk = places if only is not None else places[page * EMAIL_DOMAINS_PAGE:(page + 1) * EMAIL_DOMAINS_PAGE]
    for i in chunk:
        r = rows[i]
        mark = DELIVERY_MARK.get(r.get("delivery"), "✉️")
        kb.button(text=f"{mark} {r['domain']} · {money(Decimal(r['cents']) / 100)}"[:60],
                  callback_data=Em(a="dom", i=i, t=_tok(site["site"], r["domain"])))
    nav = _page_nav(kb, page, pages, lambda p: Em(a="doms", i=p, t=_tok(site["site"])))
    kb.button(text=t(lang, "btn_back"),
              callback_data=Em(a="home") if only is None else Em(a="doms", t=_tok(site["site"])))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(*([1] * len(chunk)), *([nav] if nav else []), 2)
    text = t(lang, "email_pick_domain", site=esc(site["name"]))
    if not any(r.get("delivery") == "high" for r in rows):
        text = text.split("✅")[0].rstrip()         # no mailbox has the mark: do not explain it
    if len(rows) > EMAIL_DOMAINS_PAGE:
        text += "\n\n" + t(lang, "email_type_domain", n=len(rows))
    if site.get("typed") or site.get("known") is False:
        # An address the customer typed, or one guessed from a name: a wrong one opens
        # a mailbox for the wrong site.
        text += "\n\n" + t(lang, "email_typed_site", site=esc(site["site"]))
    return text, kb.as_markup()


def email_confirm_screen(member: Member, lang: str, site: dict, row: dict, i: int, note: str = "",
                         reseller: Reseller | None = None):
    price = Decimal(row["cents"]) / 100
    kb = InlineKeyboardBuilder()
    short = _buy_row(kb, reseller, member, lang, price, t(lang, "btn_email_buy", price=money(price)),
                     Em(a="buy", i=i, c=int(row["cents"]), t=_tok(site["site"], row["domain"])))
    # Back to the page of the list this mailbox is on.
    kb.button(text=t(lang, "btn_back"), callback_data=Em(a="doms", i=i // EMAIL_DOMAINS_PAGE, t=_tok(site["site"])))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(1, 2)
    text = t(lang, "email_confirm", site=esc(site["name"]), domain=esc(row["domain"]), price=money(price),
             balance=money(member.available))
    return (note + "\n\n" if note else "") + text + ("\n\n" + short if short else ""), kb.as_markup()


# ─── proxy data packages ─────────────────────────────────────────────────────
PROXY_PACKAGES_SHOWN = 8


def proxy_home_screen(lang: str, rows: list[dict]):
    """The packages, smallest first, each with the shop's price."""
    kb = InlineKeyboardBuilder()
    shown = rows[:PROXY_PACKAGES_SHOWN]
    for r in shown:
        kb.button(text=f"{'⭐ ' if r['popular'] else ''}{r['gb']} GB · {money(r['member_price'])}",
                  callback_data=Px(a="pkg", g=r["gb"]))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(*([2] * (len(shown) // 2) + ([1] if len(shown) % 2 else []) + [1]))
    return t(lang, "proxy_pick", days=shown[0]["days"]), kb.as_markup()


def proxy_confirm_screen(member: Member, lang: str, row: dict, note: str = "", reseller: Reseller | None = None):
    price = row["member_price"]
    kb = InlineKeyboardBuilder()
    short = _buy_row(kb, reseller, member, lang, price, t(lang, "btn_proxy_buy", price=money(price)),
                     Px(a="buy", g=row["gb"], c=int(price * 100)))
    kb.button(text=t(lang, "btn_back"), callback_data=Px(a="home"))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(1, 2)
    text = t(lang, "proxy_confirm", gb=row["gb"], price=money(price), per_gb=money(row["per_gb"]),
             days=row["days"], balance=money(member.available))
    return (note + "\n\n" if note else "") + text + ("\n\n" + short if short else ""), kb.as_markup()


# ─── eSIM data plans ─────────────────────────────────────────────────────────
ESIM_PAGE = 16
ESIM_PLAN_PAGE = 10
ESIM_COUNTRIES_SHOWN = 14


def esim_home_screen(lang: str, rows: list[dict], page: int = 0, note: str = "", found: bool = False):
    """Where the data is for: the most asked for first, in pages, or type a name.
    `found` = `rows` are what a typed name matched (one page, with a way back to all)."""
    kb = InlineKeyboardBuilder()
    pages = 1 if found else max(1, (len(rows) + ESIM_PAGE - 1) // ESIM_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[:ESIM_PAGE] if found else rows[page * ESIM_PAGE:(page + 1) * ESIM_PAGE]
    if not found:
        kb.button(text=t(lang, "btn_search"), callback_data=Es(a="find"))
    for r in chunk:
        kb.button(text=f"{r['emoji']} {r['name']}"[:32], callback_data=Es(a="reg", r=r["code"]))
    sizes = ([] if found else [1]) + _pairs(len(chunk))
    nav = _page_nav(kb, page, pages, lambda p: Es(a="home", p=p))
    if found:
        kb.button(text=t(lang, "btn_back"), callback_data=Es(a="home"))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(*sizes, *([nav] if nav else []), 2 if found else 1)
    return (note + "\n\n" if note else "") + t(lang, "esim_pick_region"), kb.as_markup()


def _esim_plan_label(lang: str, r: dict) -> str:
    """'1GB · 7 days · $1.03'. A plan that also works in other countries shows how many
    (🌍 139): next to a local plan with the same data and days it costs more, and
    without the mark the two looked alike."""
    wide = f" · 🌍 {r['countries']}" if r["countries"] > 1 else ""
    return f"{r['data']} · {days_label(lang, r['days'])}{wide} · {money(r['member_price'])}"


def esim_plans_screen(lang: str, place: dict, rows: list[dict], page: int = 0):
    """The plans for one destination, cheapest first: data, days and the shop's price."""
    kb = InlineKeyboardBuilder()
    if not rows:
        kb.button(text=t(lang, "btn_back"), callback_data=Es(a="home"))
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        kb.adjust(2)
        return t(lang, "esim_no_plans", region=esc(place["name"])), kb.as_markup()
    pages = max(1, (len(rows) + ESIM_PLAN_PAGE - 1) // ESIM_PLAN_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * ESIM_PLAN_PAGE:(page + 1) * ESIM_PLAN_PAGE]
    for r in chunk:
        kb.button(text=_esim_plan_label(lang, r)[:60], callback_data=Es(a="ok", r=place["code"], k=r["code"]))
    nav = _page_nav(kb, page, pages, lambda p: Es(a="reg", r=place["code"], p=p))
    kb.button(text=t(lang, "btn_back"), callback_data=Es(a="home"))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(*([1] * len(chunk)), *([nav] if nav else []), 2)
    return t(lang, "esim_pick_plan", flag=place["emoji"], region=esc(place["name"])), kb.as_markup()


def esim_confirm_screen(member: Member, lang: str, place: dict, row: dict, note: str = "",
                        reseller: Reseller | None = None):
    price = row["member_price"]
    kb = InlineKeyboardBuilder()
    short = _buy_row(kb, reseller, member, lang, price, t(lang, "btn_proxy_buy", price=money(price)),   # "✅ Buy · $x"
                     Es(a="buy", r=place["code"], k=row["code"], c=int(price * 100)))
    sizes = [1]
    kb.button(text=t(lang, "btn_back"), callback_data=Es(a="reg", r=place["code"]))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(*sizes, 2)
    lines = [t(lang, "esim_confirm", plan=esc(row["name"]), flag=place["emoji"], region=esc(place["name"]),
               data=esc(row["data"]), days=days_label(lang, row["days"]))]
    if row["countries"] > 1 and row["country_names"]:
        shown = row["country_names"][:ESIM_COUNTRIES_SHOWN]
        more = max(0, max(row["countries"], len(row["country_names"])) - len(shown))
        lines.append(t(lang, "esim_covers", countries=esc(", ".join(shown)) + (f" +{more}" if more else "")))
    if row["active_type"] in (1, 2, 3):
        lines.append(t(lang, f"esim_act_{row['active_type']}"))
    lines += ["", t(lang, "esim_confirm_pay", price=money(price), balance=money(member.available)), "",
              t(lang, "esim_confirm_note")]
    if short:
        lines += ["", short]
    return (note + "\n\n" if note else "") + "\n".join(lines), kb.as_markup()


# ─── rented numbers ──────────────────────────────────────────────────────────
RENT_CTY_PAGE = 16
RENT_SVC_PAGE = 12


def _page_nav(kb, page: int, pages: int, make) -> int:
    """⬅️ 2/5 ➡️ under a list; returns how many buttons it added."""
    if pages <= 1:
        return 0
    n = 1
    if page > 0:
        kb.button(text="⬅️", callback_data=make(page - 1))
        n += 1
    kb.button(text=f"{page + 1}/{pages}", callback_data=Noop())
    if page < pages - 1:
        kb.button(text="➡️", callback_data=make(page + 1))
        n += 1
    return n


def rent_home_screen(lang: str, places: list[dict], page: int = 0, note: str = ""):
    """The first screen of a rental: which country the number should be from, the ones
    asked for most first. The words are the two texts the old order used, put together:
    what a rental is, then the question about the country."""
    kb = InlineKeyboardBuilder()
    if not places:
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        return t(lang, "rent_none"), kb.as_markup()
    pages = max(1, (len(places) + RENT_CTY_PAGE - 1) // RENT_CTY_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = places[page * RENT_CTY_PAGE:(page + 1) * RENT_CTY_PAGE]
    if pages > 1:
        kb.button(text=t(lang, "btn_search"), callback_data=Rn(a="find"))
    for r in chunk:
        kb.button(text=f"{r['emoji']} {r['name']}"[:32], callback_data=Rn(a="per", cc=r["country"]))
    sizes = ([1] if pages > 1 else []) + _pairs(len(chunk))
    nav = _page_nav(kb, page, pages, lambda p: Rn(a="home", p=p))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(*sizes, *([nav] if nav else []), 1)
    intro = "\n\n".join(t(lang, "rent_pick_period").split("\n\n")[:-1])
    question = t(lang, "rent_pick_country", period="").split("\n\n")[-1]
    return (note + "\n\n" if note else "") + intro + "\n\n" + question, kb.as_markup()


def rent_periods_screen(lang: str, place: dict, prices: dict | None = None):
    """For how long: only the periods this country has numbers for, each with the
    price of the cheapest thing to rent there ("1 day · $1.04+")."""
    kb = InlineKeyboardBuilder()
    for h in place["hours"]:
        low = (prices or {}).get(h)
        kb.button(text=rent_period(lang, h) + (f" · {money(low)}+" if low is not None else ""),
                  callback_data=Rn(a="svc", h=h, cc=place["country"]))
    kb.button(text=t(lang, "btn_back"), callback_data=Rn(a="home"))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(*([1] * len(place["hours"])), 2)
    return (f"📅 <b>{place['emoji']} {esc(place['name'])}</b>\n\n" + t(lang, "rent_pick_period").split("\n\n")[-1],
            kb.as_markup())


def rent_services_screen(lang: str, h: int, place: dict, rows: list[dict], page: int = 0, note: str = ""):
    """What the number is for, each with the shop's price for the whole period."""
    kb = InlineKeyboardBuilder()
    cc = place["country"]
    if not rows:
        kb.button(text=t(lang, "btn_back"), callback_data=Rn(a="per", cc=cc))
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        kb.adjust(2)
        return t(lang, "rent_none"), kb.as_markup()
    pages = max(1, (len(rows) + RENT_SVC_PAGE - 1) // RENT_SVC_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * RENT_SVC_PAGE:(page + 1) * RENT_SVC_PAGE]
    for r in chunk:
        kb.button(text=f"{rent_service_label(lang, r['code'], r['name'])} · {money(r['member_price'])}"[:60],
                  callback_data=Rn(a="ok", h=h, cc=cc, s=r["code"]))
    nav = _page_nav(kb, page, pages, lambda p: Rn(a="svc", h=h, cc=cc, p=p))
    find = 0
    if pages > 1:
        kb.button(text=t(lang, "btn_search"), callback_data=Rn(a="find", h=h, cc=cc))
        find = 1
    kb.button(text=t(lang, "btn_back"), callback_data=Rn(a="per", cc=cc))        # back to this country's periods
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(*([1] * len(chunk)), *([nav] if nav else []), *([1] if find else []), 2)
    return ((note + "\n\n" if note else "")
            + t(lang, "rent_pick_service", flag=place["emoji"], country=esc(place["name"]), period=rent_period(lang, h)),
            kb.as_markup())


def rent_confirm_screen(member: Member, lang: str, h: int, place: dict, row: dict, note: str = "",
                        reseller: Reseller | None = None):
    price, cc = row["member_price"], place["country"]
    kb = InlineKeyboardBuilder()
    short = _buy_row(kb, reseller, member, lang, price, t(lang, "btn_rent_buy", price=money(price)),
                     Rn(a="buy", h=h, cc=cc, s=row["code"], c=int(price * 100)))
    sizes = [1]
    kb.button(text=t(lang, "btn_back"), callback_data=Rn(a="svc", h=h, cc=cc))
    kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
    kb.adjust(*sizes, 2)
    text = t(lang, "rent_confirm", service=esc(rent_service_label(lang, row["code"], row["name"])), flag=place["emoji"],
             country=esc(place["name"]), period=rent_period(lang, h), price=money(price),
             balance=money(member.available))
    return (note + "\n\n" if note else "") + text + ("\n\n" + short if short else ""), kb.as_markup()


def _email_rows(rows: list[dict]) -> list[dict]:
    """What the session keeps of a site's mailboxes: plain values only, every one of them,
    in the order they are shown. First the ones that deliver best for this site (✅),
    then the names everybody knows, then the rest as NumberHub ranks them; the ones that
    deliver badly for this site come last."""
    def place(pair):
        n, r = pair
        known = KNOWN_MAILBOXES.index(r["domain"]) if r["domain"] in KNOWN_MAILBOXES else len(KNOWN_MAILBOXES)
        return (0 if r.get("delivery") == "high" else 2 if r.get("delivery") == "low" else 1, known, n)
    ordered = [r for _, r in sorted(enumerate(rows), key=place)]
    return [{"domain": r["domain"], "cents": int(r["member_price"] * 100), "delivery": r.get("delivery")}
            for r in ordered[:EMAIL_DOMAINS_MAX]]


def error_text(exc: SellError, reseller: Reseller, member: Member, lang: str) -> str:
    if exc.reason == "no_credit" and member.telegram_id != reseller.owner_id:
        # Counted: this customer wanted to buy and was short of balance.
        try:
            asyncio.ensure_future(repo.note_step(reseller.id, member.id, "short"))
        except RuntimeError:            # no running loop (a screen drawn outside the bot)
            pass
    if exc.reason == "no_credit" and payments.connected(reseller):
        return t(lang, "err_no_credit_auto", price=money(exc.price), available=money(member.available))
    if exc.reason == "no_credit":
        return t(lang, "err_no_credit", price=money(exc.price), available=money(member.available),
                 id=member.telegram_id, support=support_label(reseller, lang))
    key = {"paused": "err_paused", "sold_out": "err_sold_out", "too_many_open": "err_too_many",
           "busy": "err_busy", "processing": "err_processing", "blocked": "blocked",
           "email_limit": "err_email_limit", "number_limit": "err_number_limit",
           "carrier_gone": "err_carrier"}.get(exc.reason, "err_failed")
    if exc.reason == "rent_limit":
        return t(lang, "err_rent_limit", n=selling.RENT_MAX_ACTIVE)
    if exc.reason == "esim_limit":
        return t(lang, "err_esim_limit", n=selling.ESIM_MAX_WAITING)
    return t(lang, key)


# ─── router ──────────────────────────────────────────────────────────────────
def build_router(reseller_id: int) -> Router:
    r = Router(name=f"reseller-{reseller_id}")
    ctx = Context(reseller_id)
    r.message.outer_middleware(ctx)
    r.callback_query.outer_middleware(ctx)
    errors.install(r)

    # ── navigation ──
    @r.message(CommandStart())
    @r.message(Command("menu"))
    @r.message(Command("help"))         # the menu carries Support when the shop has a contact
    async def start(m: Message, reseller: Reseller, member: Member, lang: str, is_owner: bool, state: FSMContext):
        await state.clear()
        await _show(m, *await menu_screen(reseller, member, lang, is_owner))

    @r.callback_query(Nav.filter())
    async def nav(c: CallbackQuery, callback_data: Nav, reseller: Reseller, member: Member, lang: str,
                  is_owner: bool, state: FSMContext):
        data = await state.get_data()
        await state.clear()
        to = callback_data.to
        if to == "apps" and data.get("az"):
            # Back from a country list: to the A–Z page the app was picked on.
            letter, page = data["az"]
            await state.update_data(az=[letter, page])
            await _show(c, *await az_screen(reseller, lang, letter, page))
        elif to in ("buy", "apps"):
            await _show(c, *await services_screen(reseller, lang))
        elif to == "search":
            await _show(c, *search_screen(lang))
        elif to == "orders":
            await _show(c, *await orders_screen(member, lang))
        elif to == "terms":
            await _show(c, *terms_screen(lang))
        elif to in ("balance", "support"):   # support lives on the balance screen now
            await _show(c, *balance_screen(reseller, member, lang))
        elif to == "deposit" and payments.connected(reseller):
            await _show(c, *await pay_amount_screen(reseller, member, lang))
        elif to in ("deposit", "deposit_manual"):
            text, kb, asking = await deposit_start(reseller, member, lang)
            if asking:
                await state.set_state(DepositForm.amount)
            await _show(c, text, kb)
        elif to == "lang":
            kb = InlineKeyboardBuilder()
            for code, label in LANGS.items():
                kb.button(text=("✅ " if code == lang else "") + label, callback_data=Lang(code=code))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(2)
            await _show(c, t(lang, "lang_title"), kb.as_markup())
        elif to == "again" and member.last_service and member.last_country:
            try:
                await _show(c, *await confirm_screen(reseller, member, lang, member.last_service,
                                                     member.last_country))
            except SellError:
                await c.answer(t(lang, "err_busy"), show_alert=True)
                return
        else:
            await _show(c, *await menu_screen(reseller, member, lang, is_owner))
        await c.answer()

    @r.message(Command("buy"))
    async def cmd_buy(m: Message, reseller: Reseller, lang: str):
        await _show(m, *await services_screen(reseller, lang))

    @r.message(Command("orders"))
    async def cmd_orders(m: Message, member: Member, lang: str):
        await _show(m, *await orders_screen(member, lang))

    @r.message(Command("terms"))
    async def cmd_terms(m: Message, lang: str):
        await _show(m, *terms_screen(lang))

    @r.callback_query(OrdPage.filter())
    async def orders_page(c: CallbackQuery, callback_data: OrdPage, member: Member, lang: str):
        await _show(c, *await orders_screen(member, lang, callback_data.page))
        await c.answer()

    @r.message(Command("balance"))
    async def cmd_balance(m: Message, reseller: Reseller, member: Member, lang: str):
        await _show(m, *balance_screen(reseller, member, lang))

    @r.callback_query(Lang.filter())
    async def set_lang(c: CallbackQuery, callback_data: Lang, reseller: Reseller, member: Member, is_owner: bool):
        code = callback_data.code if callback_data.code in LANGS else "en"
        await repo.set_member_language(member.id, code)
        member.language = code
        await _show(c, *await menu_screen(reseller, member, code, is_owner))
        await c.answer(t(code, "lang_set"))

    @r.callback_query(Noop.filter())
    async def noop(c: CallbackQuery, callback_data: Noop, lang: str):
        if callback_data.k == "fc":
            # The Search button of a country list: the list stays, the next text is searched in it.
            await c.answer(t(lang, "find_hint", example="Indonesia"), show_alert=True)
        else:
            await c.answer()

    # ── buying ──
    @r.callback_query(SvcPage.filter())
    async def svc_page(c: CallbackQuery, reseller: Reseller, lang: str):
        await _show(c, *await services_screen(reseller, lang))
        await c.answer()

    @r.callback_query(AZ.filter())
    async def az(c: CallbackQuery, callback_data: AZ, reseller: Reseller, lang: str, state: FSMContext):
        await _show(c, *await az_screen(reseller, lang, callback_data.l, callback_data.page))
        # Remember the page, so Back from a country list comes here again.
        await state.update_data(az=[callback_data.l, callback_data.page] if callback_data.l not in ("", "*")
                                else None)
        await c.answer()

    @r.callback_query(Svc.filter())
    async def svc(c: CallbackQuery, callback_data: Svc, reseller: Reseller, lang: str, state: FSMContext):
        try:
            await _show(c, *await countries_screen(reseller, lang, callback_data.code, callback_data.page))
            # Typing now finds a COUNTRY for this service (falls back to apps),
            # and Back from a country returns to this page of the list.
            await state.update_data(svc=callback_data.code, cpage=callback_data.page)
            await c.answer()
        except SellError:
            await c.answer(t(lang, "err_busy"), show_alert=True)

    @r.callback_query(Cty.filter())
    async def cty(c: CallbackQuery, callback_data: Cty, reseller: Reseller, member: Member, lang: str,
                  state: FSMContext):
        data = await state.get_data()
        page = int(data.get("cpage") or 0) if data.get("svc") == callback_data.code else 0
        try:
            await _show(c, *await confirm_screen(reseller, member, lang, callback_data.code, callback_data.cc,
                                                 back_page=page))
            await c.answer()
        except SellError:
            await c.answer(t(lang, "err_busy"), show_alert=True)

    @r.callback_query(Car.filter())
    async def car(c: CallbackQuery, callback_data: Car, reseller: Reseller, member: Member, lang: str,
                  state: FSMContext):
        code, cc, op = callback_data.code, callback_data.cc, callback_data.op
        try:
            if op:
                rows = await selling.countries(reseller, code)
                row = next((x for x in rows if str(x["country"]) == str(cc)), None)
                if op == "-" or op in selling.offered_carriers(reseller, row):
                    selling.choose_carrier(member.id, code, cc, None if op == "-" else op)
            screen = None if op else await carrier_screen(reseller, member, lang, code, cc)
            if screen is None:
                # A choice was made, or there is none to make: the price screen, with it.
                data = await state.get_data()
                page = int(data.get("cpage") or 0) if data.get("svc") == code else 0
                screen = await confirm_screen(reseller, member, lang, code, cc, back_page=page)
            await _show(c, *screen)
            await c.answer()
        except SellError:
            await c.answer(t(lang, "err_busy"), show_alert=True)

    @r.callback_query(Buy.filter())
    @r.callback_query(BuyOp.filter())
    async def buy(c: CallbackQuery, callback_data: Buy | BuyOp, reseller: Reseller, member: Member, lang: str,
                  state: FSMContext):
        await c.answer(t(lang, "buying"))
        shown = Decimal(callback_data.cents) / 100
        # The carrier the tapped button's own screen showed ("-" or none = any carrier).
        carrier = getattr(callback_data, "op", "-")
        try:
            order = await selling.buy(reseller, member, callback_data.code, callback_data.cc, shown,
                                      None if carrier == "-" else carrier)
        except SellError as exc:
            if exc.reason == "duplicate":
                return                  # a double tap: the first tap is buying and shows the card
            fresh = await repo.get_member(member.id) or member
            if exc.reason in ("price_changed", "carrier_gone"):
                note = (t(lang, "err_price_changed", price=money(exc.price)) if exc.reason == "price_changed"
                        else t(lang, "err_carrier"))
                try:
                    await _show(c, *await confirm_screen(reseller, fresh, lang, callback_data.code,
                                                         callback_data.cc, note))
                    return
                except SellError as again:
                    exc = again
            kb = InlineKeyboardBuilder()
            if exc.reason == "no_credit" and _gap_button(kb, reseller, fresh, lang, exc.price):
                pass                    # one tap to the money that is missing
            elif exc.reason == "no_credit" and (payments.connected(reseller) or reseller.deposit_info):
                kb.button(text=t(lang, "btn_topup"), callback_data=Nav(to="deposit"))
            elif exc.reason == "no_credit" and support_url(reseller):
                kb.button(text=t(lang, "btn_support"), url=support_url(reseller))
            if exc.reason in ("no_credit", "busy", "failed"):
                # Back to the same number, ready to try again.
                kb.button(text=t(lang, "btn_back"), callback_data=Cty(code=callback_data.code, cc=callback_data.cc))
            if exc.reason in ("sold_out",):
                kb.button(text=t(lang, "btn_back"), callback_data=Svc(code=callback_data.code, page=0))
            if exc.reason in ("processing", "too_many_open"):
                kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(1)
            await _show(c, error_text(exc, reseller, fresh, lang), kb.as_markup())
            return
        except Exception:  # noqa: BLE001
            log.exception("buy crashed")
            kb = InlineKeyboardBuilder()
            kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(1)
            await _show(c, t(lang, "err_failed"), kb.as_markup())
            return
        await repo.set_member_last(member.id, callback_data.code, callback_data.cc)
        text, kb = order_card(member, order)
        await _show(c, text, kb)
        await repo.set_card(order.id, c.message.chat.id, c.message.message_id)
        # Bought: the customer is on an order card now, not on that app's list any more.
        await state.update_data(svc=None, cpage=None)

    # ── email codes ──
    async def _email_home(c: CallbackQuery, reseller: Reseller, lang: str, state: FSMContext) -> None:
        if not selling.email_on(reseller):
            await c.answer(t(lang, "err_paused"), show_alert=True)
            return
        # No popular sites (none listed, or the list could not be read): the screen keeps
        # "Any website" and the line saying any address can be typed.
        sites = (await selling.email_sites(reseller))[:EMAIL_SITES_SHOWN]
        await state.set_state(EmailForm.site)
        await state.update_data(em_sites=sites, em_site=None, em_domains=None)
        await _show(c, *email_home_screen(lang, sites))
        await c.answer()

    async def _email_domains(c: CallbackQuery | Message, reseller: Reseller, lang: str, state: FSMContext,
                             site: dict, page: int = 0) -> None:
        """The mailboxes for one site, after a tap or after the customer typed its address."""
        tapped = isinstance(c, CallbackQuery)
        try:
            rows = _email_rows(await selling.email_domains(reseller, site["site"]))
        except SellError:
            if tapped:
                await c.answer(t(lang, "err_busy"), show_alert=True)
            else:
                await c.answer(t(lang, "err_busy"), reply_markup=_cancel_member(lang))
            return
        await state.update_data(em_site=site, em_domains=rows)
        if not rows:
            kb = InlineKeyboardBuilder()
            kb.button(text=t(lang, "btn_back"), callback_data=Em(a="home"))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(2)
            await _show(c, t(lang, "email_no_domains", site=esc(site["name"])), kb.as_markup())
        else:
            await _show(c, *email_domains_screen(lang, site, rows, page))
        if tapped:
            await c.answer()

    @r.callback_query(Em.filter())
    async def email(c: CallbackQuery, callback_data: Em, reseller: Reseller, member: Member, lang: str,
                    state: FSMContext):
        a, i = callback_data.a, callback_data.i
        if a == "ask" and selling.email_on(reseller):
            # "Any website": the next text is its address.
            await state.set_state(EmailForm.site)
            await state.update_data(em_site=None, em_domains=None)
            await c.answer(t(lang, "email_type_prompt"), show_alert=True)
            return
        data = await state.get_data()
        sites, site, rows = data.get("em_sites") or [], data.get("em_site"), data.get("em_domains") or []
        made_for = callback_data.t
        if a == "site" and 0 <= i < len(sites) and made_for == _tok(sites[i]["site"]):
            # Opened from the general search too, where no state is set: on the mailbox list a
            # typed name ("gmail") must filter the mailboxes, not search the apps.
            await state.set_state(EmailForm.site)
            await _email_domains(c, reseller, lang, state, sites[i])
        elif a == "doms" and site and made_for == _tok(site["site"]):
            await _email_domains(c, reseller, lang, state, site, page=i)      # i = the page of the list
        elif a == "dom" and site and 0 <= i < len(rows) and made_for == _tok(site["site"], rows[i]["domain"]):
            await _show(c, *email_confirm_screen(member, lang, site, rows[i], i, reseller=reseller))
            await c.answer()
        elif a == "buy" and site and 0 <= i < len(rows) and made_for == _tok(site["site"], rows[i]["domain"]):
            await _email_buy(c, callback_data, reseller, member, lang, state, site, rows[i])
        else:
            # home, or a button from a list this session no longer has: start again.
            await _email_home(c, reseller, lang, state)

    async def _email_buy(c: CallbackQuery, callback_data: Em, reseller: Reseller, member: Member, lang: str,
                         state: FSMContext, site: dict, row: dict) -> None:
        await c.answer(t(lang, "buying"))
        try:
            order = await selling.buy_email(reseller, member, site["site"], site["name"], row["domain"],
                                            Decimal(callback_data.c) / 100)
        except SellError as exc:
            if exc.reason == "duplicate":
                return                  # a double tap: the first tap is buying and shows the card
            fresh = await repo.get_member(member.id) or member
            if exc.reason == "price_changed":
                # The list with today's prices, and the same domain to confirm again.
                try:
                    rows = _email_rows(await selling.email_domains(reseller, site["site"], fresh=True))
                except SellError:
                    rows = []
                await state.update_data(em_domains=rows)
                at = next((n for n, r in enumerate(rows) if r["domain"] == row["domain"]), None)
                if at is not None:
                    await _show(c, *email_confirm_screen(fresh, lang, site, rows[at], at,
                                                         t(lang, "err_price_changed", price=money(exc.price)), reseller))
                    return
                exc = SellError("sold_out")
            kb = InlineKeyboardBuilder()
            if exc.reason == "no_credit" and _gap_button(kb, reseller, fresh, lang, exc.price):
                pass                    # one tap to the money that is missing
            elif exc.reason == "no_credit" and (payments.connected(reseller) or reseller.deposit_info):
                kb.button(text=t(lang, "btn_topup"), callback_data=Nav(to="deposit"))
            elif exc.reason == "no_credit" and support_url(reseller):
                kb.button(text=t(lang, "btn_support"), url=support_url(reseller))
            if exc.reason in ("processing", "too_many_open"):
                kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
            else:
                kb.button(text=t(lang, "btn_back"), callback_data=Em(a="doms", t=_tok(site["site"])))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(1)
            # A mailbox is not a number: "no numbers for this country" was shown here.
            await _show(c, t(lang, "email_no_domains", site=esc(site["name"])) if exc.reason == "sold_out"
                        else error_text(exc, reseller, fresh, lang), kb.as_markup())
            return
        except Exception:  # noqa: BLE001
            log.exception("email buy crashed")
            kb = InlineKeyboardBuilder()
            kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(1)
            await _show(c, t(lang, "err_failed"), kb.as_markup())
            return
        await state.clear()
        text, kb = order_card(member, order)
        await _show(c, text, kb)
        await repo.set_card(order.id, c.message.chat.id, c.message.message_id)

    @r.message(StateFilter(EmailForm.site), F.text, ~F.text.startswith("/"))
    async def email_typed(m: Message, reseller: Reseller, lang: str, state: FSMContext):
        # On a site's list of mailboxes a typed name finds a mailbox ("gmail", "yandex").
        data = await state.get_data()
        on_site, rows = data.get("em_site"), data.get("em_domains") or []
        q = m.text.strip().lower().lstrip("@")
        if on_site and rows and 2 <= len(q) <= 40 and selling.email_on(reseller):
            hits = [i for i, row in enumerate(rows) if q in row["domain"]]
            if hits:
                await _show(m, *email_domains_screen(lang, on_site, rows, only=hits))
                return
        site = selling.email_site(m.text) if selling.email_on(reseller) else None
        if site:
            # A website address: straight to its mailboxes, whether the list knows it or not.
            known = next((s for s in await selling.email_search(reseller, site) if s["site"] == site), None)
            await _email_domains(m, reseller, lang, state, known or {"site": site, "name": site, "typed": True})
            return
        found = await selling.email_search(reseller, m.text) if selling.email_on(reseller) else []
        if not found:
            sites = (await state.get_data()).get("em_sites") or []
            await _show(m, *email_home_screen(lang, sites, t(lang, "email_none_found")))
            return
        await state.update_data(em_sites=found, em_site=None, em_domains=None)
        await _show(m, *email_home_screen(lang, found))

    # ── proxy data packages ──
    async def _proxy_card(target, reseller: Reseller, member: Member, order) -> None:
        """The package's card with NumberHub's live answer (how to connect, what is left)."""
        live = await selling.proxy_live(reseller, order)
        fresh = await repo.get_order(order.id) or order
        await _show(target, *proxy_card(member, fresh, live))

    @r.callback_query(Px.filter())
    async def proxy_(c: CallbackQuery, callback_data: Px, reseller: Reseller, member: Member, lang: str,
                     state: FSMContext):
        await state.clear()             # a site or an amount being typed is over: no later text is read as one
        rows = await selling.proxy_packages(reseller) if selling.proxy_on(reseller) else []
        if not rows:
            await c.answer(t(lang, "err_paused"), show_alert=True)
            return
        row = next((x for x in rows if x["gb"] == callback_data.g), None)
        if callback_data.a == "pkg" and row is not None:
            await _show(c, *proxy_confirm_screen(member, lang, row, reseller=reseller))
            await c.answer()
        elif callback_data.a == "buy" and row is not None:
            await _proxy_buy(c, callback_data, reseller, member, lang, row)
        else:
            await _show(c, *proxy_home_screen(lang, rows))
            await c.answer()

    async def _proxy_buy(c: CallbackQuery, callback_data: Px, reseller: Reseller, member: Member, lang: str,
                         row: dict) -> None:
        await c.answer("⏳")
        try:
            order = await selling.buy_proxy(reseller, member, row["gb"], Decimal(callback_data.c) / 100)
        except SellError as exc:
            if exc.reason == "duplicate":
                return                  # a double tap: the first tap is buying and shows the card
            fresh = await repo.get_member(member.id) or member
            if exc.reason == "price_changed":
                now = next((x for x in await selling.proxy_packages(reseller, fresh=True) if x["gb"] == row["gb"]), None)
                if now is not None:
                    await _show(c, *proxy_confirm_screen(fresh, lang, now,
                                                         t(lang, "err_price_changed", price=money(exc.price)), reseller))
                    return
                exc = SellError("sold_out")
            kb = InlineKeyboardBuilder()
            if exc.reason == "no_credit" and _gap_button(kb, reseller, fresh, lang, exc.price):
                pass                    # one tap to the money that is missing
            elif exc.reason == "no_credit" and (payments.connected(reseller) or reseller.deposit_info):
                kb.button(text=t(lang, "btn_topup"), callback_data=Nav(to="deposit"))
            elif exc.reason == "no_credit" and support_url(reseller):
                kb.button(text=t(lang, "btn_support"), url=support_url(reseller))
            if exc.reason in ("processing", "proxy_limit"):
                kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
            else:
                kb.button(text=t(lang, "btn_back"), callback_data=Px(a="home"))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(1)
            text = (t(lang, "proxy_unavailable") if exc.reason == "sold_out" else
                    t(lang, "err_proxy_limit", n=selling.PROXY_MAX_ACTIVE) if exc.reason == "proxy_limit" else
                    error_text(exc, reseller, fresh, lang))
            await _show(c, text, kb.as_markup())
            return
        except Exception:  # noqa: BLE001
            log.exception("proxy buy crashed")
            kb = InlineKeyboardBuilder()
            kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(1)
            await _show(c, t(lang, "err_failed"), kb.as_markup())
            return
        await _proxy_card(c, reseller, await repo.get_member(member.id) or member, order)

    # ── eSIM data plans ──
    async def _esim_qr(message: Message, lang: str, live: dict | None) -> bool:
        """The QR of a ready eSIM, drawn here from its install code."""
        ac = str(selling.esim_profile(live).get("ac") or "")
        if not ac:
            return False
        await message.answer_photo(BufferedInputFile(payments.qr_png(ac), filename="esim.png"),
                                   caption=t(lang, "esim_qr_caption"))
        return True

    @r.callback_query(Es.filter())
    async def esim_(c: CallbackQuery, callback_data: Es, reseller: Reseller, member: Member, lang: str,
                    state: FSMContext):
        regions = await selling.esim_regions(reseller) if selling.esim_on(reseller) else []
        if not regions:
            await state.clear()
            await c.answer(t(lang, "err_paused"), show_alert=True)
            return
        a = callback_data.a
        if a == "find":
            await state.set_state(EsimForm.region)
            await c.answer(t(lang, "find_hint", example="Japan"), show_alert=True)
            return
        place = next((x for x in regions if x["code"] == callback_data.r), None)
        if a == "home" or place is None:
            await state.clear()
            await state.set_state(EsimForm.region)       # a typed name is searched among the destinations
            await _show(c, *esim_home_screen(lang, regions, callback_data.p))
            await c.answer()
            return
        try:
            rows = await selling.esim_plans(reseller, place["code"])
        except SellError as exc:
            await c.answer(re.sub(r"<[^>]+>", "", error_text(exc, reseller, member, lang)), show_alert=True)
            return
        row = next((x for x in rows if x["code"] == callback_data.k), None)
        if a == "reg" or row is None:
            await _show(c, *esim_plans_screen(lang, place, rows, callback_data.p))
            if a in ("ok", "buy"):      # the plan they tapped is no longer sold: said next to the list
                await c.answer(t(lang, "esim_unavailable"), show_alert=True)
            else:
                await c.answer()
            return
        await state.clear()             # a plan is chosen: no later text is read as a destination
        if a == "buy":
            await _esim_buy(c, callback_data, reseller, member, lang, place, row)
            return
        await _show(c, *esim_confirm_screen(member, lang, place, row, reseller=reseller))
        await c.answer()

    async def _esim_buy(c: CallbackQuery, callback_data: Es, reseller: Reseller, member: Member, lang: str,
                        place: dict, row: dict) -> None:
        await c.answer("⏳")
        try:
            order = await selling.buy_esim(reseller, member, place["code"], row["code"], Decimal(callback_data.c) / 100)
        except SellError as exc:
            if exc.reason == "duplicate":
                return                  # a double tap: the first tap is buying and shows the card
            fresh = await repo.get_member(member.id) or member
            if exc.reason == "price_changed":
                try:
                    now = next((x for x in await selling.esim_plans(reseller, place["code"]) if x["code"] == row["code"]), None)
                except SellError:
                    now = None
                if now is not None:
                    await _show(c, *esim_confirm_screen(fresh, lang, place, now,
                                                        t(lang, "err_price_changed", price=money(exc.price)), reseller))
                    return
                exc = SellError("sold_out")
            kb = InlineKeyboardBuilder()
            if exc.reason == "no_credit" and _gap_button(kb, reseller, fresh, lang, exc.price):
                pass                    # one tap to the money that is missing
            elif exc.reason == "no_credit" and (payments.connected(reseller) or reseller.deposit_info):
                kb.button(text=t(lang, "btn_topup"), callback_data=Nav(to="deposit"))
            elif exc.reason == "no_credit" and support_url(reseller):
                kb.button(text=t(lang, "btn_support"), url=support_url(reseller))
            if exc.reason in ("processing", "esim_limit"):
                kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
            else:
                kb.button(text=t(lang, "btn_back"), callback_data=Es(a="reg", r=place["code"]))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(1)
            text = t(lang, "esim_unavailable") if exc.reason == "sold_out" else error_text(exc, reseller, fresh, lang)
            await _show(c, text, kb.as_markup())
            return
        except Exception:  # noqa: BLE001
            log.exception("esim buy crashed")
            kb = InlineKeyboardBuilder()
            kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(1)
            await _show(c, t(lang, "err_failed"), kb.as_markup())
            return
        fresh = await repo.get_member(member.id) or member
        live = None
        if order.status in Order.CHARGED_STATUSES:
            # It came with the purchase: shown here and now, so the order sync sends nothing.
            await repo.set_codes_announced(order.id, 1)
            live = await selling.esim_live(reseller, order)
        await _show(c, *esim_card(fresh, await repo.get_order(order.id) or order, live))
        await repo.set_card(order.id, c.message.chat.id, c.message.message_id)
        await _esim_qr(c.message, lang, live)

    @r.message(StateFilter(EsimForm.region), F.text, ~F.text.startswith("/"))
    async def esim_typed(m: Message, reseller: Reseller, lang: str):
        rows = await selling.esim_regions(reseller) if selling.esim_on(reseller) else []
        q = " ".join(m.text.split()).casefold()[:40]
        found = [x for x in rows if q and (q in x["name"].casefold() or q == x["code"].casefold())]
        if not found:
            await _show(m, *esim_home_screen(lang, rows, 0, t(lang, "esim_none_found")))
            return
        # The closest names first: one that starts with what was typed, then the shorter.
        found.sort(key=lambda x: (not x["name"].casefold().startswith(q), len(x["name"])))
        await _show(m, *esim_home_screen(lang, found, 0, found=True))

    # ── rented numbers ──
    @r.callback_query(Rn.filter())
    async def rent_(c: CallbackQuery, callback_data: Rn, reseller: Reseller, member: Member, lang: str,
                    state: FSMContext):
        if callback_data.a == "find":
            # The Search button of a rental list: the list stays, the next text is searched in it.
            await state.set_state(RentForm.find)
            await state.update_data(rent_h=callback_data.h, rent_cc=callback_data.cc)
            await c.answer(t(lang, "find_hint", example="WhatsApp" if callback_data.cc and callback_data.h else "USA"),
                           show_alert=True)
            return
        await state.clear()             # a site or an amount being typed is over: no later text is read as one
        if not selling.rent_on(reseller) or not await selling.rent_periods(reseller):
            await c.answer(t(lang, "err_paused"), show_alert=True)
            return
        # The country first, then for how long, then what the number is for.
        places = await selling.rent_places(reseller)
        a, h, cc = callback_data.a, callback_data.h, callback_data.cc
        place = next((x for x in places if x["country"] == cc), None)
        if a in ("home", "cty") or place is None:       # "cty" = a period button from before the new order
            if places:
                await state.set_state(RentForm.find)         # a typed name finds a country
                await state.update_data(rent_h=0, rent_cc="")
            await _show(c, *rent_home_screen(lang, places, callback_data.p))
            await c.answer()
            return
        if a == "per" or h not in place["hours"]:
            await _show(c, *rent_periods_screen(lang, place, await selling.rent_from_prices(reseller, place)))
            await c.answer()
            return
        try:
            rows = await selling.rent_services(reseller, h, cc)
        except SellError as exc:
            await c.answer(re.sub(r"<[^>]+>", "", error_text(exc, reseller, member, lang)), show_alert=True)
            return
        row = next((x for x in rows if x["code"] == callback_data.s), None)
        if a == "svc" or row is None:
            await state.set_state(RentForm.find)             # a typed name finds what the number is for
            await state.update_data(rent_h=h, rent_cc=cc)
            await _show(c, *rent_services_screen(lang, h, place, rows, callback_data.p))
            if a in ("ok", "buy"):      # what they tapped is no longer offered: say so, next to the list
                await c.answer(t(lang, "rent_unavailable"), show_alert=True)
            else:
                await c.answer()
            return
        if a == "buy":
            await _rent_buy(c, callback_data, reseller, member, lang, place, row)
            return
        await _show(c, *rent_confirm_screen(member, lang, h, place, row, reseller=reseller))
        await c.answer()

    async def _rent_buy(c: CallbackQuery, callback_data: Rn, reseller: Reseller, member: Member, lang: str,
                        place: dict, row: dict) -> None:
        await c.answer("⏳")
        h, cc = callback_data.h, callback_data.cc
        try:
            order = await selling.buy_rental(reseller, member, h, cc, row["code"], Decimal(callback_data.c) / 100)
        except SellError as exc:
            if exc.reason == "duplicate":
                return                  # a double tap: the first tap is renting and shows the card
            fresh = await repo.get_member(member.id) or member
            if exc.reason == "price_changed":
                try:
                    now = next((x for x in await selling.rent_services(reseller, h, cc) if x["code"] == row["code"]), None)
                except SellError:
                    now = None
                if now is not None:
                    await _show(c, *rent_confirm_screen(fresh, lang, h, place, now,
                                                        t(lang, "err_price_changed", price=money(exc.price)), reseller))
                    return
                exc = SellError("sold_out")
            kb = InlineKeyboardBuilder()
            if exc.reason == "no_credit" and _gap_button(kb, reseller, fresh, lang, exc.price):
                pass                    # one tap to the money that is missing
            elif exc.reason == "no_credit" and (payments.connected(reseller) or reseller.deposit_info):
                kb.button(text=t(lang, "btn_topup"), callback_data=Nav(to="deposit"))
            elif exc.reason == "no_credit" and support_url(reseller):
                kb.button(text=t(lang, "btn_support"), url=support_url(reseller))
            if exc.reason in ("processing", "rent_limit"):
                kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
            else:
                kb.button(text=t(lang, "btn_back"), callback_data=Rn(a="svc", h=h, cc=cc))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(1)
            text = t(lang, "rent_unavailable") if exc.reason == "sold_out" else error_text(exc, reseller, fresh, lang)
            await _show(c, text, kb.as_markup())
            return
        except Exception:  # noqa: BLE001
            log.exception("rent buy crashed")
            kb = InlineKeyboardBuilder()
            kb.button(text=t(lang, "btn_orders"), callback_data=Nav(to="orders"))
            kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
            kb.adjust(1)
            await _show(c, t(lang, "err_failed"), kb.as_markup())
            return
        await _show(c, *order_card(await repo.get_member(member.id) or member, order))
        await repo.set_card(order.id, c.message.chat.id, c.message.message_id)

    @r.message(StateFilter(RentForm.find), F.text, ~F.text.startswith("/"))
    async def rent_typed(m: Message, reseller: Reseller, lang: str, state: FSMContext):
        """A name typed on a rental list. Until 2026-11-25 it was searched among the apps for
        one-time numbers, and the 29 countries were in ABC order with USA on the second page."""
        data = await state.get_data()
        h, cc = int(data.get("rent_h") or 0), str(data.get("rent_cc") or "")
        q = " ".join(m.text.split()).casefold()[:40]
        nothing = t(lang, "svc_none", q=esc(m.text.strip()[:40]))
        try:
            places = await selling.rent_places(reseller) if selling.rent_on(reseller) else []
            place = next((x for x in places if x["country"] == cc), None) if h else None
            if place is None:
                found = [x for x in places if q and (q in x["name"].casefold() or q == (x["iso"] or "").casefold())]
                await _show(m, *rent_home_screen(lang, found or places, note="" if found else nothing))
                return
            rows = await selling.rent_services(reseller, h, cc)
            found = [x for x in rows if q and (q in rent_service_label(lang, x["code"], x["name"]).casefold()
                                               or q == x["code"].casefold())]
            await _show(m, *rent_services_screen(lang, h, place, found or rows, note="" if found else nothing))
        except SellError:
            await m.answer(t(lang, "err_busy"))

    # ── orders ──
    @r.callback_query(Ord.filter())
    async def ord_(c: CallbackQuery, callback_data: Ord, reseller: Reseller, member: Member, lang: str):
        order = await repo.get_order(callback_data.id)
        if order is None or order.member_id != member.id:
            await c.answer(t(lang, "toast_closed"), show_alert=True)
            return
        if getattr(order, "kind", "sms") == "proxy":
            # A data package has nothing to cancel: every button on it opens its card.
            await _proxy_card(c, reseller, member, order)
            await c.answer()
            return
        if getattr(order, "kind", "sms") == "esim":
            # An eSIM has nothing to cancel: every button on it opens its card with how to
            # install it, read from NumberHub now; "qr" sends its QR code again.
            live = await selling.esim_live(reseller, order)
            order = await repo.get_order(order.id) or order
            await _show(c, *esim_card(member, order, live))
            await repo.set_card(order.id, c.message.chat.id, c.message.message_id)
            if callback_data.a == "qr" and order.status in Order.CHARGED_STATUSES:
                await _esim_qr(c.message, lang, live)
            await c.answer()
            return
        if getattr(order, "kind", "sms") == "rent":
            # A rented number is given back for a refund, inside NumberHub's refund time only.
            toast = None
            if callback_data.a == "cancel":
                ok, why = await selling.cancel_rental(reseller, member, order.id)
                order = await repo.get_order(order.id)
                toast = (t(lang, "toast_cancelled", price=money(order.member_price)) if ok else
                         t(lang, {"locked": "rent_toast_locked", "closed": "rent_toast_closed", "sms": "rent_toast_sms",
                                  "refused": "rent_toast_refused", "busy": "err_busy"}.get(why, "toast_closed")))
            await _show(c, *order_card(member, order))
            await repo.set_card(order.id, c.message.chat.id, c.message.message_id)
            await c.answer(toast, show_alert=toast is not None)
            return
        if (callback_data.a == "why" and getattr(order, "kind", "sms") == "sms"
                and order.status in ("canceled", "expired") and not selling.order_codes(order)):
            # "Why no code?" under a number that ended without one: NumberHub's answer and
            # the countries delivering better, as a new message; the card stays as it is.
            # Taps in a row get the one answer already sent (selling.why_tap_due).
            await c.answer()
            if not selling.why_tap_due(order.id):
                return
            text, kb = await selling.no_code_message(reseller, member, order, asked=True)
            await c.message.answer(text, reply_markup=kb, disable_web_page_preview=True)
            return
        if callback_data.a == "another":
            # "Another code" on a number that got one: free, the number keeps its time,
            # and the new code shows on this card when it arrives.
            ok, why = await selling.another_code(reseller, member, order.id)
            order = await repo.get_order(order.id) or order
            await _show(c, *order_card(member, order))
            await repo.set_card(order.id, c.message.chat.id, c.message.message_id)
            await c.answer(t(lang, "toast_another_sent") if ok else
                           t(lang, {"unsupported": "toast_another_unsupported", "busy": "err_busy"}
                             .get(why, "toast_another_closed")), show_alert=True)
            return
        if callback_data.a == "cancel":
            ok, why, secs = await selling.cancel(reseller, member, order.id)
            order = await repo.get_order(order.id)
            if ok:
                await c.answer(t(lang, "toast_cancelled", price=money(order.member_price)), show_alert=True)
            elif why == "locked":
                await c.answer(t(lang, "toast_locked", s=secs), show_alert=True)
            elif why == "code_received":
                await c.answer(t(lang, "toast_code_first"), show_alert=True)
            elif why == "busy":
                await c.answer(t(lang, "err_busy"), show_alert=True)
            else:
                await c.answer(t(lang, "toast_closed"), show_alert=True)
            text, kb = order_card(member, order)
            await _show(c, text, kb)
            await repo.set_card(order.id, c.message.chat.id, c.message.message_id)
            return
        # view: show the card here and make it the one that refreshes
        text, kb = order_card(member, order)
        await _show(c, text, kb)
        await repo.set_card(order.id, c.message.chat.id, c.message.message_id)
        await c.answer()

    @r.callback_query(OrdNow.filter())
    async def ord_now(c: CallbackQuery, callback_data: OrdNow, reseller: Reseller, member: Member, lang: str):
        # "Get a number now" on a queued number, at the price on the button.
        order = await repo.get_order(callback_data.id)
        if order is None or order.member_id != member.id:
            await c.answer(t(lang, "toast_closed"), show_alert=True)
            return
        shown = (Decimal(callback_data.p) / 100).quantize(Decimal("0.01"))
        moved, why = await selling.get_number_now(reseller, member, order.id, shown)
        order = await repo.get_order(order.id) or order
        await _show(c, *order_card(member, order))
        await repo.set_card(order.id, c.message.chat.id, c.message.message_id)
        if why == "found":
            await c.answer(t(lang, "toast_now_found"))
        elif why == "waiting":
            await c.answer(t(lang, "toast_now_waiting", price=money(order.member_price)), show_alert=True)
        elif why == "no_offer":
            await c.answer(t(lang, "toast_now_no_offer"), show_alert=True)
        elif why == "price_changed":
            await c.answer(t(lang, "toast_now_price_changed"), show_alert=True)
        elif why == "funds":
            await c.answer(t(lang, "toast_now_funds", price=money(shown)), show_alert=True)
        elif why == "busy":
            await c.answer(t(lang, "err_busy"), show_alert=True)
        else:
            await c.answer(t(lang, "toast_closed"), show_alert=True)

    # ── deposits: the customer asks for balance, the owner approves ──
    @r.message(StateFilter(DepositForm.amount), F.text, ~F.text.startswith("/"))
    async def dep_amount(m: Message, reseller: Reseller, member: Member, lang: str, state: FSMContext):
        # "13,000" is thirteen thousand, not 13.00 (payments.read_amount); a manual
        # deposit is claimed in dollars, so an amount named in rupiah is asked again.
        read = payments.read_amount(m.text)
        # Written in thousands ("5.000") it is most likely another currency: the owner
        # would get "$5000.00" to approve with one tap. Asked again instead.
        amount = (read[1].quantize(Decimal("0.01"))
                  if read is not None and read[0] != "idr" and not (read[2] and read[0] is None) else None)
        if amount is None or amount <= 0 or amount > DEPOSIT_MAX:
            await m.answer(t(lang, "dep_bad_amount"), reply_markup=_cancel_member(lang))
            return
        if reseller.deposit_min and amount < reseller.deposit_min:
            await m.answer(t(lang, "dep_below_min", min=money(reseller.deposit_min)), reply_markup=_cancel_member(lang))
            return
        await state.update_data(dep_amount=str(amount))
        await state.set_state(DepositForm.proof)
        await m.answer(t(lang, "dep_proof"), reply_markup=_cancel_member(lang))

    @r.message(StateFilter(DepositForm.proof))
    async def dep_proof(m: Message, reseller: Reseller, member: Member, lang: str, state: FSMContext):
        photo = m.photo[-1].file_id if m.photo else None
        text = (m.text or m.caption or "").strip()
        if text.startswith("/") and not photo:
            await state.clear()
            await _show(m, *await menu_screen(reseller, member, lang, member.telegram_id == reseller.owner_id))
            return
        if not photo and not text:
            await m.answer(t(lang, "dep_bad_proof"), reply_markup=_cancel_member(lang))
            return
        data = await state.get_data()
        await state.clear()
        try:
            amount = Decimal(str(data.get("dep_amount")))
        except (InvalidOperation, ValueError):
            await _show(m, *balance_screen(reseller, member, lang))
            return
        dep = await repo.create_deposit(reseller.id, member.id, amount, text[:300] or None, photo)
        if dep is None:
            waiting = await repo.pending_deposit(member.id)
            await m.answer(t(lang, "dep_pending", n=waiting.number if waiting else "?",
                             amount=money(waiting.amount if waiting else amount)))
            return
        from app.bots import admin
        await admin.notify_owner_deposit(m.bot, reseller, member, dep)
        await m.answer(t(lang, "dep_sent", n=dep.number, amount=money(dep.amount)))

    # ── automatic top-ups: the owner's own OxaPay / @CryptoBot (app/payments.py) ──
    def _menu_kb(lang: str):
        kb = InlineKeyboardBuilder()
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        return kb.as_markup()

    async def _after_amount(target, reseller: Reseller, member: Member, lang: str, amount: Decimal):
        if not payments.connected(reseller):
            await _show(target, *balance_screen(reseller, member, lang))
            return
        # Only the ways that take this amount: QRIS starts lower than crypto, and
        # one QRIS payment has a ceiling in rupiah.
        gates = [g for g in payments.connected(reseller) if payments.takes(reseller, g, amount)]
        if not gates:
            await _show(target, *await pay_amount_screen(reseller, member, lang))
            return
        if len(gates) == 1 and gates[0] != payments.NUMBERHUB:
            await _make_link(target, reseller, member, lang, gates[0], amount)
            return
        # Several ways to pay, or built-in USDT (the customer picks the network).
        kb = InlineKeyboardBuilder()
        cents = int(amount * 100)
        if payments.OXAPAY in gates:
            kb.button(text=t(lang, "btn_pay_oxapay"), callback_data=Pay(a="via", g="ox", c=cents))
        if payments.CRYPTOBOT in gates:
            kb.button(text=t(lang, "btn_pay_cryptobot"), callback_data=Pay(a="via", g="cb", c=cents))
        qris = payments.KASERA in gates
        if qris:
            # What this amount is in rupiah, before the QR.
            kb.button(text=f'{t(lang, "btn_pay_qris")} · {rupiah(payments.usd_to_idr(reseller, amount))}',
                      callback_data=Pay(a="via", g="kq", c=cents))
        sizes = [1] * (sum(1 for g in (payments.OXAPAY, payments.CRYPTOBOT) if g in gates) + (1 if qris else 0))
        if payments.NUMBERHUB in gates:
            # Every coin the shop can take, three to a row; the network comes next.
            names = payments.coins(await payments.methods(reseller), amount)     # only coins that take this amount
            for coin in names:
                kb.button(text=f"{COIN_ICON.get(coin, '🪙')} {coin}", callback_data=Pay(a="coin", g=coin, c=cents))
            sizes += [3] * (len(names) // 3) + ([len(names) % 3] if len(names) % 3 else [])
        kb.button(text=t(lang, "btn_cancel"), callback_data=Nav(to="menu"))
        kb.adjust(*sizes, 1)
        await _show(target, t(lang, "pay_choose_method", amount=money(amount)), kb.as_markup())

    async def _pick_network(target, reseller: Reseller, member: Member, lang: str, coin: str, amount: Decimal):
        """A coin was chosen: straight to the address when it has one network, else the networks."""
        table = payments.for_amount(await payments.methods(reseller), amount)
        nets = [(mid, m) for mid, m in table.items() if m["coin"] == coin]
        if payments.NUMBERHUB not in payments.connected(reseller) or not nets:
            await _show(target, *await pay_amount_screen(reseller, member, lang))
            return
        if len(nets) == 1:
            await _make_link(target, reseller, member, lang, payments.NUMBERHUB, amount, nets[0][0])
            return
        kb = InlineKeyboardBuilder()
        for mid, m in nets:
            kb.button(text=f"{COIN_ICON.get(coin, '🪙')} {coin} · {m['network']}",
                      callback_data=Pay(a="via", g=mid, c=int(amount * 100)))
        kb.button(text=t(lang, "btn_cancel"), callback_data=Nav(to="menu"))
        kb.adjust(1)
        await _show(target, t(lang, "pay_choose_method", amount=money(amount)), kb.as_markup())

    async def _make_link(target, reseller: Reseller, member: Member, lang: str, provider: str, amount: Decimal,
                         method: str | None = None, idr: int | None = None):
        # One at a time per customer: taps sent together must not each see room under the limits.
        async with payments.member_lock(member.id):
            await _make_link_locked(target, reseller, member, lang, provider, amount, method, idr)

    async def _make_link_locked(target, reseller: Reseller, member: Member, lang: str, provider: str,
                                amount: Decimal, method: str | None = None, idr: int | None = None):
        low, high = pay_limits(reseller)
        if idr is not None:
            # The customer named rupiah: the dollars follow from them at the rate of this moment.
            amount = payments.idr_to_usd(reseller, idr) if provider == payments.KASERA else None
        if (amount is None or not low <= amount <= high or provider not in payments.connected(reseller)
                or not payments.takes(reseller, provider, amount)):
            await _show(target, *await pay_amount_screen(reseller, member, lang))
            return
        if (len(await repo.open_payments(member.id)) >= payments.OPEN_PER_MEMBER
                or await repo.payments_today(member.id) >= payments.PER_DAY_PER_MEMBER):
            await _show(target, t(lang, "pay_too_many"), _menu_kb(lang))
            return
        try:
            p = await payments.open_link(reseller, member.id, provider, amount, method, idr)
        except payments.PayError as exc:
            log.warning("reseller %s: %s payment link failed: %s", reseller.id, provider, exc)
            bot = target.bot if isinstance(target, Message) else target.message.bot
            await payments.warn_owner_once(bot, reseller, provider, str(exc))
            await _show(target, t(lang, "pay_unavailable", support=support_label(reseller, lang)), _menu_kb(lang))
            return
        if provider == payments.NUMBERHUB:
            await _show(target, *address_screen(p, lang))
            return
        if provider == payments.KASERA:
            await send_qris(target, p, lang)
            return
        kb = InlineKeyboardBuilder()
        kb.button(text=t(lang, "btn_pay_now", amount=money(p.amount)), url=p.pay_url)
        kb.button(text=t(lang, "btn_pay_check"), callback_data=Pay(a="chk", id=p.id))
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        kb.adjust(1)
        text = t(lang, "pay_invoice", amount=money(p.amount), minutes=payments.INVOICE_MINUTES)
        if provider == payments.OXAPAY:
            # The page's address has the same format on several networks, so an exchange
            # sends on one the page does not watch (lost), and its fee leaves the payment
            # short (credited only once the whole amount arrived). A @CryptoBot invoice is
            # paid inside Telegram: no network to pick.
            text += "\n\n" + t(lang, "pay_network_note")
        await _show(target, text, kb.as_markup())

    @r.callback_query(Pay.filter())
    async def pay_cb(c: CallbackQuery, callback_data: Pay, reseller: Reseller, member: Member, lang: str,
                     state: FSMContext):
        a = callback_data.a
        await state.clear()
        if a == "other":
            low, high = pay_limits(reseller)
            await state.set_state(PayForm.amount)
            await _show(c, t(lang, "pay_type_amount_idr" if takes_rupiah(reseller) else "pay_type_amount")
                        + "\n" + t(lang, "dep_min", min=money(low)), _cancel_member(lang))
        elif a == "amt":
            await _after_amount(c, reseller, member, lang, Decimal(callback_data.c) / 100)
        elif a == "via" and callback_data.g in GATEWAY:
            await _make_link(c, reseller, member, lang, GATEWAY[callback_data.g], Decimal(callback_data.c) / 100)
        elif a == "coin":
            await _pick_network(c, reseller, member, lang, callback_data.g.upper(), Decimal(callback_data.c) / 100)
        elif a == "via":
            # A network of a built-in coin (or one of the two codes old buttons carry).
            method = NETWORK.get(callback_data.g, callback_data.g)
            if payments.builtin_on(reseller) and method not in await payments.methods(reseller):
                # Not a network this shop takes (a button made by hand): the amounts
                # again, and no "a customer could not pay" alert to the owner.
                await _show(c, *await pay_amount_screen(reseller, member, lang))
            else:
                await _make_link(c, reseller, member, lang, payments.NUMBERHUB, Decimal(callback_data.c) / 100, method)
        elif a == "show":
            p = await repo.get_payment(callback_data.id)
            if p is None or p.member_id != member.id:
                await c.answer(t(lang, "toast_stale"), show_alert=True)
                return
            still = p.expires_at is None or (p.expires_at if p.expires_at.tzinfo
                                             else p.expires_at.replace(tzinfo=dt.timezone.utc)) > dt.datetime.now(dt.timezone.utc)
            shown = payments.details(p)
            if p.status != p.PENDING or not still or not (shown.get("address") or shown.get("qr")):
                await c.answer(t(lang, "pay_already" if p.status == p.PAID else "pay_expired"), show_alert=True)
                return
            if shown.get("qr"):
                await send_qris(c, p, lang)
            else:
                await _show(c, *address_screen(p, lang))
        elif a == "chk":
            p = await repo.get_payment(callback_data.id)
            if p is None or p.member_id != member.id:
                await c.answer(t(lang, "toast_stale"), show_alert=True)
                return
            if p.status == p.PENDING:
                state_ = await payments.check(p, reseller, c.bot)
            elif p.status == p.EXPIRED and p.provider == payments.NUMBERHUB:
                state_ = await payments.check_late(p, reseller, c.bot)     # paid after it was given up?
            else:
                state_ = "already"
            if state_ == "paid":
                fresh = await repo.get_member(member.id) or member
                p = await repo.get_payment(p.id)
                await _show(c, t(lang, "pay_received", amount=money(p.credited), balance=money(fresh.available)),
                            after_credit_kb(fresh))
            else:
                # "test" = paid with the shop's test key: it works, and adds no balance.
                key = {"already": "pay_already", "expired": "pay_expired", "manual": "pay_manual",
                       "failed": "pay_expired", "test": "pay_test"}.get(state_, "pay_not_yet")
                if state_ == "already" and p.status != p.PAID:
                    key = "pay_expired" if p.status in (p.EXPIRED, p.FAILED) else "pay_manual"
                await c.answer(t(lang, key), show_alert=True)
                return
        else:
            await _show(c, *await pay_amount_screen(reseller, member, lang))
        await c.answer()

    @r.message(StateFilter(PayForm.amount), F.text, ~F.text.startswith("/"))
    async def pay_amount_typed(m: Message, reseller: Reseller, member: Member, lang: str, state: FSMContext):
        low, high = pay_limits(reseller)
        qris = takes_rupiah(reseller)

        async def again():
            if qris:
                idr_low, idr_high = rupiah_range(reseller)
                await m.answer(t(lang, "pay_bad_amount_idr", min=money(low), max=money(high),
                                 idr_min=rupiah(idr_low), idr_max=rupiah(idr_high)), reply_markup=_cancel_member(lang))
            else:
                await m.answer(t(lang, "pay_bad_amount", min=money(low), max=money(high)),
                               reply_markup=_cancel_member(lang))

        read = payments.read_amount(m.text)
        if read is None:
            await again()
            return
        named, value, grouped = read
        if grouped and named is None and not qris:
            # "1,000" where only dollars are taken: one thousand or one? Not guessed.
            await again()
            return
        # Rupiah when the customer says so, and in a shop that takes QRIS also when the
        # number cannot be dollars: written in thousands, or more than the shop takes.
        in_rupiah = named == "idr" or (named is None and qris and value >= 1000 and (grouped or value > high))
        if in_rupiah:
            idr = int(value) if qris and value == value.to_integral_value() else None
            usd = payments.idr_to_usd(reseller, idr) if idr is not None else None
            if usd is None or not low <= usd <= high or not payments.takes(reseller, payments.KASERA, usd):
                await again()
                return
            await state.clear()
            await _make_link(m, reseller, member, lang, payments.KASERA, usd, idr=idr)
            return
        amount = value.quantize(Decimal("0.01"))
        if amount <= 0 or not low <= amount <= high:
            await again()
            return
        await state.clear()
        await _after_amount(m, reseller, member, lang, amount)

    # ── owner admin panel ──
    from app.bots import admin
    admin.register(r)

    # ── any other command (a typo, /help in another word, an old bot's command) ──
    # Registered after every real command and the owner's, so those still win. It got
    # no answer at all; the menu is the way on, from any step.
    @r.message(StateFilter("*"), F.text.startswith("/"))
    async def unknown_command(m: Message, reseller: Reseller, member: Member, lang: str, is_owner: bool,
                              state: FSMContext):
        await state.clear()
        await _show(m, *await menu_screen(reseller, member, lang, is_owner))

    # ── free text = service search (last, after the admin input states) ──
    @r.message(StateFilter(None), F.text, ~F.text.startswith("/"))
    async def search(m: Message, reseller: Reseller, lang: str, state: FSMContext):
        raw = m.text.strip()[:40]
        q, ql = esc(raw), raw.lower()
        # On a country list: the text is most likely a country for that app.
        svc_code = (await state.get_data()).get("svc")
        if svc_code:
            try:
                rows = await selling.countries(reseller, svc_code)
            except SellError:
                rows = []
            # By name, or by the 2-letter code (de, us, gb) that works in any language.
            hits = [row for row in rows if ql in (row.get("name") or "").lower()
                    or (len(ql) == 2 and ql == (row.get("flag") or "").lower())]
            if hits:
                kb = InlineKeyboardBuilder()
                for row in hits[:CTY_PAGE]:
                    kb.button(text=_country_label(row, shown_rate(reseller, row)),
                              callback_data=Cty(code=svc_code, cc=str(row["country"])))
                kb.button(text=t(lang, "btn_back"), callback_data=Svc(code=svc_code, page=0))
                kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
                kb.adjust(*([1] * min(len(hits), CTY_PAGE)), 2)
                name = await display_name(reseller, svc_code)
                await m.answer(t(lang, "cty_results", service=esc(name), q=q), reply_markup=kb.as_markup())
                return
        # Apps: by our clean name (ChatGPT, X (Twitter)…) and the catalog's own.
        items = await selling.services(reseller)
        scored = []
        for s in items:
            nice = nice_name(s["code"], s["name"]).lower()
            api = (s["name"] or "").lower()
            if nice.startswith(ql) or api.startswith(ql) or s["code"] == ql:
                scored.append((0, s))
            elif ql in nice or ql in api:
                scored.append((1, s))
        found = [s for _, s in sorted(scored, key=lambda x: x[0])][:12]
        kb = InlineKeyboardBuilder()
        for s in found:
            name = nice_name(s["code"], s["name"])
            label = f"{icon(s['code'])} {name}" if s["code"] in POPULAR_CODES else name
            kb.button(text=label[:36], callback_data=Svc(code=s["code"], page=0))
        tail = []
        # The address is read from the whole text: `raw` is cut to 40 characters for display,
        # and a cut address can be another site ("…aaaa.com.au" → "…aaaa.com").
        site = selling.email_site(m.text) if selling.email_on(reseller) else None
        if site:
            # A website's address typed in the search: its email codes are one tap away. It used
            # to answer "nothing found" with no word that a mailbox can be had for any website.
            await state.update_data(em_sites=[{"site": site, "name": site, "typed": True}], em_site=None,
                                    em_domains=None)
            kb.button(text=t(lang, "btn_email"), callback_data=Em(a="site", i=0, t=_tok(site)))
            tail.append(1)
        if svc_code:
            # Typed on a country list and matched nothing there: the way back to it.
            kb.button(text=t(lang, "btn_back"), callback_data=Svc(code=svc_code, page=0))
            tail.append(1)
        kb.button(text=t(lang, "btn_all_services", n=len(items)), callback_data=AZ())
        kb.button(text=t(lang, "btn_menu"), callback_data=Nav(to="menu"))
        kb.adjust(*_pairs(len(found)), *tail, 1, 1)
        await m.answer(t(lang, "svc_results", q=q) if found else t(lang, "svc_none", q=q),
                       reply_markup=kb.as_markup())

    # ── any button this bot no longer knows (an old message, a bot that used to
    #    run another router): answer it so it never spins, and open the menu ──
    @r.callback_query()
    async def stale(c: CallbackQuery, reseller: Reseller, member: Member, lang: str, is_owner: bool,
                    state: FSMContext):
        await state.clear()
        await c.answer(t(lang, "toast_stale"))
        await _show(c, *await menu_screen(reseller, member, lang, is_owner))

    return r


def parse_amount(raw: str) -> Decimal | None:
    """A dollar amount as typed, or None. Read like a customer's (payments.read_amount):
    a number written in thousands ("13,000", once read as $13.00) or named in rupiah
    is not guessed, and neither is "1e5" (once $100,000)."""
    read = payments.read_amount(raw)
    if read is None or read[0] == "idr" or (read[2] and read[0] is None):
        return None
    v = read[1].quantize(Decimal("0.01"))
    return v if 0 < v <= 100000 else None        # "0.004" would have added "$0.00"
