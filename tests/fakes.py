"""Test doubles: an in-memory NumberHub API (httpx MockTransport) and a fake
Telegram Bot API session for aiogram, so the real code runs end to end."""
from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

import httpx
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import (AnswerCallbackQuery, DeleteMessage, EditMessageText, GetChat, GetChatMember, GetMe,
                             SendMessage, SendPhoto, SetMyCommands)
from aiogram.types import Message, User

UTC = dt.timezone.utc


def iso(v: dt.datetime | None) -> str | None:
    return v.astimezone(UTC).isoformat().replace("+00:00", "Z") if v else None


class FakeNumberHub:
    """Behaves like api.numberhub.io/v1 for one API key."""

    def __init__(self, key: str = "nh_live_testkey_0123456789abcdef", wallet: str = "50.00"):
        self.key = key
        self.more_keys: set[str] = set()             # further keys of this same account
        self.wallet = Decimal(wallet)
        self.held = Decimal("0")
        self.orders: dict[int, dict] = {}
        self.next_id = 1000
        self.calls: list[tuple[str, str]] = []
        self.idem: dict[str, tuple[int, dict]] = {}
        self.countries = {
            "wa": [
                {"country": "187", "name": "USA", "flag": "US", "price": "0.30", "price_max": "0.30",
                 "in_stock": True, "rate": 62, "rate_low": False, "rate_dead": False, "collapsed": False},
                {"country": "6", "name": "Indonesia", "flag": "ID", "price": "0.20", "price_max": "0.25",
                 "in_stock": True, "rate": None, "rate_low": False, "rate_dead": False, "collapsed": False},
                {"country": "0", "name": "Russia", "flag": "RU", "price": "0.50", "price_max": "0.50",
                 "in_stock": False, "rate": 5, "rate_low": True, "rate_dead": False, "collapsed": False},
            ],
            "tg": [{"country": "187", "name": "USA", "flag": "US", "price": "1.00", "price_max": "1.10",
                    "in_stock": True, "rate": 40, "rate_low": False, "rate_dead": False, "collapsed": False}],
        }
        self.services = [{"code": "wa", "name": "WhatsApp"}, {"code": "tg", "name": "Telegram"},
                         {"code": "ig", "name": "Instagram"}]
        # knobs
        self.fail_next_buy: str | None = None       # an error code for the next POST /numbers
        self.carrier_stock: dict[tuple[str, str], list[str]] = {}   # (app, country) -> carriers with a number now
        self.number_bodies: list[dict] = []          # every POST /numbers body the purchase handler saw
        self.lose_replies = 0                        # POSTs that act, then "time out"
        self.cancel_lock = 0                         # seconds_remaining for DELETE
        self.why_no_code: dict[int, dict] = {}       # nh_id -> the why_no_code a number carries
        self.another_calls: list[int] = []           # POST /numbers/{id}/another, by nh_id
        self.another_unsupported: set[int] = set()   # numbers that can never get a second code
        self.cancel_code_first = False
        self.reject_key = False
        # (service, country) -> the price POST /numbers really reserves, when the
        # list under-reports it (live NumberHub did this from 09-23 to 10-02).
        self.true_reserve: dict[tuple[str, str], str] = {}
        # Like the real server's layers in front of the purchase handler:
        self.rate_limit_next = 0                     # next N requests: 429 rate_limited
        self.then_rate_limit = 0                     # after the next lost reply, N requests get 429
        self.in_progress_next = 0                    # next N replays: 409 idempotency_in_progress
        self.scopes = {"catalog:read", "orders:read", "orders:write", "wallet:read"}
        # email codes (GET /email/..., POST /emails, GET and DELETE /emails/{id})
        self.email_has = True                        # False = an API without email codes
        self.email_sites_list = [{"site": "openai.com", "name": "OpenAI"},
                                 {"site": "accounts.google.com", "name": "Google"},
                                 {"site": "reddit.com", "name": "Reddit"}]
        self.email_domains = {
            "openai.com": [{"domain": "gmx.com", "price": "0.03", "in_stock": True, "delivery": "high"},
                           {"domain": "hotmail.com", "price": "0.05", "in_stock": True, "delivery": None},
                           {"domain": "yandex.com", "price": "0.01", "in_stock": True, "delivery": "low"},
                           {"domain": "mail.ru", "price": "0.02", "in_stock": False, "delivery": None}],
            "accounts.google.com": [{"domain": "outlook.com", "price": "0.04", "in_stock": True, "delivery": "high"}],
            "reddit.com": [],
        }
        self.email_bodies: list[dict] = []
        # proxy data packages (GET /proxy/packages, POST /proxies, GET /proxies/{id} and .../usage)
        self.proxy_enabled = True
        self.proxy_packages_list = [
            {"code": "p1", "gb": 1, "price": "0.49", "per_gb": "0.49", "save_percent": 0, "popular": False},
            {"code": "p5", "gb": 5, "price": "2.45", "per_gb": "0.49", "save_percent": 0, "popular": True},
            {"code": "p10", "gb": 10, "price": "4.90", "per_gb": "0.49", "save_percent": 0, "popular": False}]
        self.proxy_bodies: list[dict] = []
        self.proxy_usage_down = False                # GET /proxies/{id}/usage answers 502
        self.proxy_down = False                      # every GET /proxies/... answers 503
        # eSIM data plans (GET /esim/regions, .../{region}/packages, POST /esims, GET /esims/{id})
        self.esim_regions_list = [{"code": "US", "name": "United States", "flag": "US"},
                                  {"code": "ID", "name": "Indonesia", "flag": "ID"},
                                  {"code": "EU-42", "name": "Europe (42 areas)", "flag": ""},
                                  {"code": "AT", "name": "Austria", "flag": "AT"}]
        plan = lambda code, name, gb, days, price, act, n=1, names=(): {  # noqa: E731
            "code": code, "name": name, "gb": gb, "duration": days, "unit": "day", "price": price, "scope": "",
            "is_local": n == 1, "countries": n, "active_type": act, "country_names": list(names)}
        self.esim_plans = {
            "US": [plan("USA1D", "United States 500MB 1Day", "500 MB", 1, "0.50", 2),
                   plan("USA5G30", "United States 5GB 30Days", "5 GB", 30, "4.00", 1),
                   plan("USA1G7", "United States 1GB 7Days", "1 GB", 7, "1.00", 2)],
            "EU-42": [plan("EU3G15", "Europe 3GB 15Days", "3 GB", 15, "3.00", 3, 42, ("France", "Germany", "Italy", "Spain"))],
            "ID": [], "AT": [],
        }
        self.esim_bodies: list[dict] = []
        self.esim_slow = False                       # not ready with the purchase: "waiting" until esim_ready()
        self.esim_down = False                       # the plans cannot be read: 503 esim_busy
        self.esim_buy_down = False                   # ...at the purchase itself, before anything is bought
        # rented numbers (GET /rent/..., POST /rentals, GET and DELETE /rentals/{id})
        self.rent_periods = [{"h": 24, "label": "1 day"}, {"h": 72, "label": "3 days"},
                             {"h": 168, "label": "1 week"}, {"h": 720, "label": "1 month"}]
        self.rent_places = [{"country": "16", "name": "United Kingdom", "flag": "GB"},
                            {"country": "187", "name": "USA", "flag": "US"}]
        self.rent_list = {       # country -> what a number can be rented for (the same price for every period)
            "187": [{"code": "full", "name": "Any service (all SMS)", "price": "2.00", "in_stock": True, "popular": True},
                    {"code": "ot", "name": "OT", "price": "1.00", "in_stock": True, "popular": False},
                    {"code": "zz", "name": "zeta", "price": "0.80", "in_stock": True, "popular": False},
                    {"code": "wa", "name": "WhatsApp", "price": "1.50", "in_stock": True, "popular": True},
                    {"code": "tg", "name": "Telegram", "price": "1.20", "in_stock": False, "popular": True}],
            "16": [{"code": "full", "name": "Any service (all SMS)", "price": "3.00", "in_stock": True, "popular": True}],
        }
        self.rent_empty_periods: set[int] = set()    # periods with no country to rent in right now
        self.rent_bodies: list[dict] = []
        self.rent_down = False                       # the price lists cannot be read: 503 rent_unavailable
        self.rent_buy_down = False                   # ...at the purchase itself, before anything is bought
        self.rent_refuse_cancel = False              # the number's source refuses a cancel: ok false, still running
        # deposits into the wallet (POST /topups, GET /topups/{id})
        self.topups: dict[int, dict] = {}
        self.next_topup = 500
        self.topup_bodies: list[dict] = []
        self.topup_supports_reference = True         # False = an older API that ignores `reference`
        self.fail_next_topup: str | None = None      # an error code for the next POST /topups
        self.lose_topup_replies = 0                  # POST /topups that act, then "time out"
        self.has_methods_list = True                 # False = an API from before GET /topups/methods
        # "Get a number now" (POST /numbers/{id}/now): nh_id -> the price at which numbers
        # are there now, shown as `price_now` on a queued number
        self.now_offers: dict[int, str] = {}
        self.now_fills = True                        # the moved number gets a number at once
        self.now_bodies: list[dict] = []

    def _scope(self, method: str, path: str) -> str:
        if path == "/balance":
            return "wallet:read"
        if (path in ("/services", "/countries") or path.startswith("/countries/") or path.startswith("/email/")
                or path.startswith("/proxy/")
                or path.startswith("/rent/") or path.startswith("/esim/")):
            return "catalog:read"
        if path.startswith("/topups"):
            return "orders:write" if method == "POST" else "wallet:read"
        return "orders:write" if method in ("POST", "DELETE") else "orders:read"

    # ── deposits ──
    # method id -> (network, short name, coin)
    NETWORKS = {"usdt_bsc": ("BNB Smart Chain (BEP20)", "BEP20", "USDT"), "usdt_tron": ("Tron (TRC20)", "TRC20", "USDT"),
                "btc": ("Bitcoin", "Bitcoin", "BTC"), "ltc": ("Litecoin", "Litecoin", "LTC"),
                "eth": ("Ethereum", "Ethereum", "ETH"), "eth_bsc": ("BNB Smart Chain (BEP20)", "BEP20", "ETH"),
                "usdc_base": ("Base", "Base", "USDC")}

    def topup_public(self, t: dict, reused: bool | None = None) -> dict:
        payable = t["status"] == "pending"
        out = {"id": t["id"], "status": t["status"], "amount": f"{t['amount']:.2f}",
               "credited": f"{t['credited']:.2f}" if t["credited"] is not None else None, "currency": "USD",
               "method": t["method"], "pay_currency": self.NETWORKS[t["method"]][2], "network": self.NETWORKS[t["method"]][0],
               "network_short": self.NETWORKS[t["method"]][1],
               "address": t["address"] if payable else None, "pay_amount": t["pay_amount"] if payable else None,
               "expires_at": iso(t["expires_at"]), "created_at": iso(t["created_at"]), "paid_at": iso(t["paid_at"]),
               "reference": t["reference"]}
        if reused is not None:
            out["reused"] = reused
        return out

    def pay_topup(self, topup_id: int, credited: str | None = None) -> None:
        """The customer's USDT arrived: the deposit is paid and the wallet has it."""
        t = self.topups[topup_id]
        t["status"], t["paid_at"] = "paid", dt.datetime.now(UTC)
        t["credited"] = Decimal(credited) if credited is not None else t["amount"]
        self.wallet += t["credited"]

    def owner_topup(self, amount: str) -> int:
        """A paid top-up the account owner made themselves (no reference)."""
        tid = self._new_topup(Decimal(amount), "usdt_bsc", None, 2880)
        self.pay_topup(tid)
        return tid

    def _new_topup(self, amount: Decimal, method: str, reference, lifetime: int) -> int:
        tid = self.next_topup
        self.next_topup += 1
        now = dt.datetime.now(UTC)
        self.topups[tid] = {"id": tid, "status": "pending", "amount": amount, "credited": None, "method": method,
                            "reference": reference, "lifetime": lifetime, "address": f"0xSHOPADDR{tid}",
                            "pay_amount": (f"{amount * Decimal('1.02'):.2f}" if self.NETWORKS[method][2] in ("USDT", "USDC")
                                           else "0.00031"),      # another coin: its own small number
                            "created_at": now, "paid_at": None,
                            "expires_at": now + dt.timedelta(minutes=lifetime)}
        return tid

    def _open_topup(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.topup_bodies.append(body)
        if self.fail_next_topup:
            code, self.fail_next_topup = self.fail_next_topup, None
            status = {"too_many_open_topups": 429, "topups_unavailable": 503, "topup_failed": 502}.get(code, 400)
            return self._json(status, {"error": code})
        amount = Decimal(str(body["amount"])).quantize(Decimal("0.01"))
        method = body.get("method")
        if method not in self.NETWORKS:
            return self._json(400, {"error": "unknown_method"})
        reference = body.get("reference") if self.topup_supports_reference else None
        lifetime = int(body.get("lifetime_minutes") or 2880)
        for t in self.topups.values():      # the same request again: the open deposit, never a second one
            if (t["status"] == "pending" and t["amount"] == amount and t["method"] == method
                    and t["reference"] == reference):
                return self._json(200, {"topup": self.topup_public(t, reused=True)})
        tid = self._new_topup(amount, method, reference, lifetime)
        if self.lose_topup_replies > 0:
            self.lose_topup_replies -= 1
            raise httpx.ReadTimeout("lost reply", request=request)
        return self._json(201, {"topup": self.topup_public(self.topups[tid], reused=False)})

    # ── state helpers for tests ──
    def set_status(self, nh_id: int, status: str, code: str | None = None) -> None:
        o = self.orders[nh_id]
        o["status"] = status
        if code:
            o["codes"].append(code)
            o["code"] = code
        if status in ("received", "completed") and not o.get("_charged"):
            o["_charged"] = True
            self.held -= Decimal(o["price"])
            self.wallet -= Decimal(o["price"])
        if status in ("canceled", "expired") and not o.get("_charged") and not o.get("_released"):
            o["_released"] = True
            self.held -= Decimal(o["price"])

    def public(self, o: dict) -> dict:
        out = {k: v for k, v in o.items() if not k.startswith("_")}
        if o.get("kind", "sms") == "sms" and o["status"] == "pending":
            out["price_now"] = self.now_offers.get(o["id"])
        if o.get("kind") == "rent":
            # Every SMS, and from when until when a cancel is refunded (empty once it is not).
            refundable = (o["status"] in ("waiting", "received") and not o["_messages"]
                          and dt.datetime.now(UTC) <= o["_start"] + self.REFUND_UNTIL)
            out.update(messages=[dict(m) for m in o["_messages"]],
                       refund_from=iso(o["_start"] + self.REFUND_FROM) if refundable else None,
                       refund_until=iso(o["_start"] + self.REFUND_UNTIL) if refundable else None)
        return out

    def email_public(self, o: dict) -> dict:
        """GET /emails/{id}: the order plus its `email` block."""
        mail = o.get("_mail") or {}
        return {**self.public(o), "email": {
            "address": o["phone"], "code": o["codes"][-1] if o["codes"] else None, "link": mail.get("link"),
            "links": [mail["link"]] if mail.get("link") else [], "message": mail.get("message")}}

    def mail_arrives(self, nh_id: int, code: str | None = None, link: str | None = None,
                     message: str | None = None) -> None:
        """The mailbox got its mail: a code, a link, or only text."""
        self.orders[nh_id]["_mail"] = {"link": link, "message": message}
        self.set_status(nh_id, "received", code)

    # ── HTTP ──
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(self, key: str | None = None):
        """A real client talking to this fake; `key` = the key the client sends."""
        from app.numberhub import NumberHub
        return NumberHub(key or self.key, base="https://fake.test/v1",
                         http=httpx.AsyncClient(transport=self.transport()))

    def _json(self, status: int, body: dict, headers=None) -> httpx.Response:
        return httpx.Response(status, json=body, headers=headers or {})

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.replace("/v1", "", 1)
        self.calls.append((request.method, path))
        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            return self._json(429, {"error": "rate_limited"})
        sent_key = (request.headers.get("authorization") or "").removeprefix("Bearer ")
        if sent_key not in {self.key, *self.more_keys} or self.reject_key:
            return self._json(401, {"error": "invalid_api_key"})
        need = self._scope(request.method, path)
        if need not in self.scopes:
            return self._json(403, {"error": "insufficient_scope", "required_scope": need})
        if request.method == "GET" and path == "/balance":
            return self._json(200, {"balance": f"{self.wallet:.2f}", "available": f"{self.wallet - self.held:.2f}",
                                    "held": f"{self.held:.2f}", "currency": "USD"})
        if request.method == "GET" and path == "/services":
            return self._json(200, {"services": self.services})
        if request.method == "GET" and path == "/countries":
            svc = request.url.params.get("service")
            return self._json(200, {"service": svc, "countries": self.countries.get(svc, [])})
        if request.method == "GET" and path.startswith("/countries/") and path.endswith("/operators"):
            cc, svc = path.split("/")[2], request.url.params.get("service")
            row = next((r for r in self.countries.get(svc, []) if r["country"] == cc), None)
            return self._json(200, {"country": cc, "operators": self.carrier_stock.get(
                (svc, cc), list((row or {}).get("operators") or []))})
        if request.method == "POST" and path in ("/numbers", "/emails", "/proxies", "/rentals", "/esims"):
            return self._buy(request)
        if request.method == "GET" and path == "/proxy/packages":
            return self._json(200, {"enabled": self.proxy_enabled, "validity_days": 30, "currency": "USD",
                                    "from_per_gb": "0.49",
                                    "packages": self.proxy_packages_list if self.proxy_enabled else []})
        if request.method == "GET" and path.startswith("/proxies/"):
            parts = path.split("/")
            o = self.orders.get(int(parts[2])) if parts[2].isdigit() else None
            if o is None or o.get("kind") != "proxy":
                return self._json(404, {"error": "not_found"})
            if self.proxy_down:
                return self._json(503, {"error": "unavailable"})
            if len(parts) > 3 and parts[3] == "usage":
                if self.proxy_usage_down:
                    return self._json(502, {"error": "usage_unavailable"})
                return self._json(200, {"proxy": self.proxy_public(o, usage=True)})
            return self._json(200, {"proxy": self.proxy_public(o)})
        if request.method == "GET" and path == "/email/sites":
            return self._json(200, {"sites": self.email_sites_list if self.email_has else []})
        if request.method == "GET" and path == "/email/suggest":
            q = (request.url.params.get("q") or "").lower()
            hits = [dict(s, known=True) for s in self.email_sites_list if q in s["site"] or q in s["name"].lower()]
            # a name the catalogue only knows as an app: its address is a guess
            hits += [dict(s, known=False) for s in getattr(self, "email_guesses", []) if q in s["name"].lower()]
            return self._json(200, {"suggestions": hits if self.email_has else []})
        if request.method == "GET" and path.startswith("/email/sites/") and path.endswith("/domains"):
            from urllib.parse import unquote
            site = unquote(path.split("/")[3])
            return self._json(200, {"site": site, "site_name": site, "domains": self.email_domains.get(site, [])})
        if path.startswith("/emails/"):
            tail = path.split("/")[2]
            o = self.orders.get(int(tail)) if tail.isdigit() else None
            if o is None or o.get("kind") != "email":
                return self._json(404, {"error": "not_found"})
            if request.method == "GET":
                return self._json(200, {"email": self.email_public(o)})
            if request.method == "DELETE":
                if o["status"] != "waiting":
                    return self._json(409, {"error": "not_cancelable", "order_status": o["status"]})
                if self.cancel_lock:
                    return self._json(409, {"error": "cancel_locked", "seconds_remaining": self.cancel_lock})
                if self.cancel_code_first:
                    self.mail_arrives(o["id"], "999111")
                    return self._json(200, {"ok": False, "email": self.email_public(o), "reason": "code_received"})
                self.set_status(o["id"], "canceled")
                return self._json(200, {"ok": True, "email": self.email_public(o)})
        if request.method == "GET" and path == "/esim/regions":
            return self._json(200, {"regions": self.esim_regions_list})
        if request.method == "GET" and path.startswith("/esim/regions/") and path.endswith("/packages"):
            from urllib.parse import unquote
            region = unquote(path.split("/")[3])
            if self.esim_down:
                return self._json(503, {"error": "esim_busy"})
            name = next((r["name"] for r in self.esim_regions_list if r["code"] == region), None)
            if name is None:
                return self._json(404, {"error": "unknown_region"})
            return self._json(200, {"region": region, "region_name": name, "packages": self.esim_plans.get(region, [])})
        if request.method == "GET" and path.startswith("/esims/"):
            tail = path.split("/")[2]
            o = self.orders.get(int(tail)) if tail.isdigit() else None
            if o is None or o.get("kind") != "esim":
                return self._json(404, {"error": "not_found"})
            return self._json(200, {"esim": self.esim_public(o)})
        if request.method == "GET" and path.startswith("/rent/"):
            parts = path.split("/")                  # "", "rent", h | "durations", country | "countries", "services"
            if parts[2] == "durations":
                return self._json(200, {"durations": self.rent_periods})
            if not parts[2].isdigit() or int(parts[2]) not in {p["h"] for p in self.rent_periods}:
                return self._json(404, {"error": "not_found"})
            if self.rent_down:
                return self._json(503, {"error": "rent_unavailable"})
            if len(parts) == 4 and parts[3] == "countries":
                return self._json(200, {"h": int(parts[2]), "countries": (
                    [] if int(parts[2]) in self.rent_empty_periods else self.rent_places)})
            if len(parts) == 5 and parts[4] == "services":
                return self._json(200, {"h": int(parts[2]), "country": parts[3],
                                        "services": self.rent_list.get(parts[3], [])})
        if path.startswith("/rentals/"):
            tail = path.split("/")[2]
            o = self.orders.get(int(tail)) if tail.isdigit() else None
            if o is None or o.get("kind") != "rent":
                return self._json(404, {"error": "not_found"})
            if request.method == "GET":
                return self._json(200, {"rental": self.public(o)})
            if request.method == "DELETE":
                return self._cancel_rental(o)
        if request.method == "POST" and path == "/topups":
            return self._open_topup(request)
        if request.method == "GET" and path == "/topups/methods" and self.has_methods_list:
            return self._json(200, {"methods": [
                {"id": mid, "coin": coin, "network": net, "network_short": short, "partial_credit": coin in ("USDT", "USDC"),
                 "min_amount": "25.00" if mid == "btc" else "1.00"}
                for mid, (net, short, coin) in self.NETWORKS.items()]})
        if request.method == "GET" and path.startswith("/topups/"):
            tid = path.split("/")[2]
            t = self.topups.get(int(tid)) if tid.isdigit() else None
            if t is None:
                return self._json(404, {"error": "not_found"})
            return self._json(200, {"topup": self.topup_public(t)})
        if request.method == "GET" and path == "/orders":
            rows = sorted(self.orders.values(), key=lambda o: -o["id"])
            limit = max(1, min(100, int(request.url.params.get("limit", 40))))   # the server clamps to 100
            return self._json(200, {"orders": [self.public(o) for o in rows[:limit]]})
        if request.method == "POST" and path.startswith("/numbers/") and path.endswith("/now"):
            return self._now(request, int(path.split("/")[2]))
        if request.method == "POST" and path.startswith("/numbers/") and path.endswith("/another"):
            # As NumberHub answers it: free, nothing held; a number whose source never
            # sends a second SMS is refused for good (409); one not "received" is a 502.
            nh_id = int(path.split("/")[2])
            o = self.orders.get(nh_id)
            if o is None or o.get("kind", "sms") != "sms":
                return self._json(404, {"error": "not_found"})
            if nh_id in self.another_unsupported:
                return self._json(409, {"error": "another_unsupported",
                                        "message": "This number cannot receive another code. Buy a new number if you need one."})
            if o["status"] != "received":
                return self._json(502, {"error": "another_failed"})
            self.another_calls.append(nh_id)
            return self._json(200, {"ok": True, "number": self.public(o)})
        if path.startswith("/numbers/"):
            nh_id = int(path.split("/")[2])
            o = self.orders.get(nh_id)
            if o is None or o.get("kind", "sms") != "sms":      # a mailbox or a rental is not a number here
                return self._json(404, {"error": "not_found"})
            if request.method == "GET":
                body = self.public(o)
                if nh_id in self.why_no_code:
                    body["why_no_code"] = self.why_no_code[nh_id]
                return self._json(200, {"number": body})
            if request.method == "DELETE":
                if self.cancel_lock:
                    return self._json(409, {"error": "cancel_locked", "seconds_remaining": self.cancel_lock})
                if self.cancel_code_first:
                    self.set_status(nh_id, "received", "999111")
                    return self._json(200, {"ok": False, "number": self.public(o), "reason": "code_received"})
                if o["status"] in ("pending", "waiting"):
                    self.set_status(nh_id, "canceled")
                    return self._json(200, {"ok": True, "number": self.public(o)})
                return self._json(200, {"ok": False, "number": self.public(o)})
        return self._json(404, {"error": "route_not_found"})

    def _now(self, request: httpx.Request, nh_id: int) -> httpx.Response:
        """POST /numbers/{id}/now, as NumberHub answers it."""
        key = request.headers.get("idempotency-key")
        if not key:
            return self._json(400, {"error": "idempotency_key_required"})
        if key in self.idem:
            _, prev = self.idem[key]
            self._maybe_lose(request)
            return httpx.Response(prev["status"], json=prev["body"], headers={"Idempotency-Replayed": "true"})
        body = json.loads(request.content)
        self.now_bodies.append(body)
        o = self.orders.get(nh_id)
        if o is None:
            status, out = 404, {"error": "not_found"}
        elif o["status"] != "pending":
            status, out = 409, {"error": "not_pending"}
        elif nh_id not in self.now_offers:
            status, out = 409, {"error": "no_offer", "number": self.public(o)}
        elif Decimal(body["max_price"]) < Decimal(self.now_offers[nh_id]):
            status, out = 409, {"error": "price_changed", "number": self.public(o)}
        elif self.wallet - self.held < Decimal(self.now_offers[nh_id]) - Decimal(o["price"]):
            status, out = 402, {"error": "insufficient_funds"}
        else:
            new = Decimal(self.now_offers.pop(nh_id))
            self.held += new - Decimal(o["price"])
            o["price"] = f"{new:.2f}"
            if self.now_fills:
                o["status"], o["phone"] = "waiting", f"1555777{nh_id}"
            status, out = 200, {"result": "filled" if self.now_fills else "waiting", "number": self.public(o)}
        self.idem[key] = (hash(request.content), {"status": status, "body": out})
        self._maybe_lose(request)
        return self._json(status, out)

    def _buy(self, request: httpx.Request) -> httpx.Response:
        key = request.headers.get("idempotency-key")
        if not key:
            return self._json(400, {"error": "idempotency_key_required"})
        body = json.loads(request.content)
        raw = request.content
        if key in self.idem:
            prev_raw, prev = self.idem[key]
            if prev_raw != hash(raw):
                return self._json(409, {"error": "idempotency_conflict"})
            if self.in_progress_next > 0:
                self.in_progress_next -= 1
                return self._json(409, {"error": "idempotency_in_progress"}, {"Retry-After": "2"})
            self._maybe_lose(request)
            return httpx.Response(prev["status"], json=prev["body"], headers={"Idempotency-Replayed": "true"})
        status, out = self._do_buy(body)
        self.idem[key] = (hash(raw), {"status": status, "body": out})
        self._maybe_lose(request)
        return self._json(status, out)

    def _maybe_lose(self, request) -> None:
        """The server acted, but the reply never arrives."""
        if self.lose_replies > 0:
            self.lose_replies -= 1
            self.rate_limit_next += self.then_rate_limit     # and the retries then hit 429
            self.then_rate_limit = 0
            raise httpx.ReadTimeout("lost reply", request=request)

    def proxy_public(self, o: dict, usage: bool = False) -> dict:
        """GET /proxies/{id}: the order plus its `proxy` block (with `usage` from .../usage)."""
        login, pw, ip = o["phone"], o["_password"], "203.0.113.7"
        used, limit = int(o.get("_used", 0)), o["_gb"] * 1024 ** 3
        size = lambda n: f"{n / 1024 ** 3:.2f} GB"   # noqa: E731
        return {**self.public(o), "proxy": {
            "host": "proxy.wallet.example", "ip": ip, "http_port": 8080, "socks_port": 1080,
            "username": login, "password": pw, "gb": o["_gb"], "validity_days": 30, "country": None,
            "lines": {"any": f"{ip}:8080:{login}:{pw}", "country": f"{ip}:8080:{login}-country-us:{pw}",
                      "sticky": f"{ip}:8080:{login}-country-us-sid-k3x9w2:{pw}",
                      "socks": f"{ip}:1080:{login}-country-us:{pw}"},
            "telegram_url": f"https://t.me/socks?server=proxy.wallet.example&port=1080&user={login}&pass={pw}",
            "setup": {},
            "usage": ({"used_bytes": used, "limit_bytes": limit, "left_bytes": limit - used, "used": size(used),
                       "total": size(limit), "left": size(limit - used), "left_pct": 100} if usage else None)}}

    def _do_buy_proxy(self, body: dict) -> tuple[int, dict]:
        self.proxy_bodies.append(body)
        if self.fail_next_buy:
            code, self.fail_next_buy = self.fail_next_buy, None
            if code == "price_exceeded":
                return 409, {"error": code, "price": "3.00", "max_price": body["max_price"]}
            return (402 if code == "insufficient_funds" else 409), {"error": code}
        pkg = (next((p for p in self.proxy_packages_list if p["gb"] == body.get("gb")), None)
               if self.proxy_enabled else None)
        if pkg is None:
            return 404, {"error": "unknown_package"}
        price = Decimal(pkg["price"])
        if Decimal(body["max_price"]) < price:
            return 409, {"error": "price_exceeded", "price": f"{price:.2f}", "max_price": body["max_price"]}
        if self.wallet - self.held < price:
            return 402, {"error": "insufficient_funds"}
        self.wallet -= price                         # paid when bought: nothing is held
        self.next_id += 1
        now = dt.datetime.now(UTC)
        o = {"id": self.next_id, "kind": "proxy", "service": "proxy",
             "service_name": f"{pkg['gb']} GB residential proxy", "country": "", "country_name": "Worldwide",
             "phone": f"nh{self.next_id}x", "verification": "sms", "status": "received", "status_label": "",
             "price": f"{price:.2f}", "code": None, "codes": [], "operator": None, "created_at": iso(now),
             "expires_at": iso(now + dt.timedelta(days=30)), "cancel_available_at": None,
             "_charged": True, "_gb": pkg["gb"], "_password": f"Pw{self.next_id}secret", "_used": 0}
        self.orders[o["id"]] = o
        return 201, {"proxy": self.proxy_public(o)}

    # ── eSIM data plans ──
    def esim_public(self, o: dict) -> dict:
        """GET /esims/{id}: the order plus its `esim` block (how to install it, once it is ready)."""
        ac = o.get("_ac")
        return {**self.public(o), "esim": {
            "ready": bool(ac), "qr": "https://qr.source.example/img.png" if ac else None, "ac": ac,
            "smdp": "rsp.example.net" if ac else None, "matchingId": o.get("_code") if ac else None,
            "iccid": o["phone"] or None, "short_url": "https://source.example/s/1" if ac else None,
            "install": ({"ios": f"https://esimsetup.apple.com/esim_qrcode_provisioning?carddata={ac}",
                         "android": f"https://esimsetup.android.com/esim_qrcode_provisioning?carddata={ac}"} if ac else {})}}

    def esim_ready(self, nh_id: int) -> None:
        """The eSIM is delivered: it has its install code now."""
        o = self.orders[nh_id]
        o["_code"], o["_ac"] = f"CODE{nh_id}", f"LPA:1$rsp.example.net$CODE{nh_id}"
        o["phone"], o["status"] = f"8900000{nh_id}", "completed"

    def esim_give_up(self, nh_id: int) -> None:
        """The wallet gives an eSIM order up that was never delivered, and refunds it."""
        o = self.orders[nh_id]
        o["status"] = "canceled"
        self.wallet += Decimal(o["price"])

    def _do_buy_esim(self, body: dict) -> tuple[int, dict]:
        self.esim_bodies.append(body)
        if self.esim_down or self.esim_buy_down:
            return 503, {"error": "esim_busy"}
        if self.fail_next_buy:
            code, self.fail_next_buy = self.fail_next_buy, None
            if code == "price_exceeded":
                return 409, {"error": code, "price": "1.50", "max_price": body["max_price"]}
            return (402 if code == "insufficient_funds" else 409), {"error": code}
        region = str(body.get("region"))
        name = next((r["name"] for r in self.esim_regions_list if r["code"] == region), None)
        if name is None:
            return 400, {"error": "unknown_region"}
        row = next((p for p in self.esim_plans.get(region, []) if p["code"] == body.get("pkg")), None)
        if row is None:
            return 409, {"error": "changed"}
        price = Decimal(row["price"])
        if Decimal(body["max_price"]) < price:
            return 409, {"error": "price_exceeded", "price": f"{price:.2f}", "max_price": body["max_price"]}
        if self.wallet - self.held < price:
            return 402, {"error": "insufficient_funds"}
        self.wallet -= price                         # paid when ordered: nothing is held
        self.next_id += 1
        now = dt.datetime.now(UTC)
        o = {"id": self.next_id, "kind": "esim", "service": row["code"], "service_name": row["name"], "country": region,
             "country_name": name, "phone": None, "verification": "sms", "status": "waiting", "status_label": "",
             "price": f"{price:.2f}", "code": None, "codes": [], "operator": None, "created_at": iso(now),
             "expires_at": iso(now + dt.timedelta(hours=1)), "cancel_available_at": None,
             "_charged": True, "_ac": None, "_code": None}
        self.orders[o["id"]] = o
        if not self.esim_slow:
            self.esim_ready(o["id"])
        return 201, {"esim": self.esim_public(o)}

    # ── rented numbers ──
    REFUND_FROM, REFUND_UNTIL = dt.timedelta(minutes=2), dt.timedelta(minutes=20)

    def rental_sms(self, nh_id: int, text: str, sender: str = "", code: str | None = None) -> None:
        """An SMS arrives on a rented number (many carry no code)."""
        o = self.orders[nh_id]
        o["_messages"].append({"from": sender or None, "text": text, "code": code})
        if code:
            o["codes"].append(code)
            o["code"] = code

    def rental_age(self, nh_id: int, minutes: float) -> None:
        """Make a rental `minutes` old, to move it into or past its refund time."""
        self.orders[nh_id]["_start"] = dt.datetime.now(UTC) - dt.timedelta(minutes=minutes)

    def _cancel_rental(self, o: dict) -> httpx.Response:
        age = dt.datetime.now(UTC) - o["_start"]
        if age < self.REFUND_FROM:
            return self._json(409, {"error": "cancel_window_closed", "window_state": "locked"})
        if age > self.REFUND_UNTIL:
            return self._json(409, {"error": "cancel_window_closed", "window_state": "closed"})
        if o["_messages"] or self.rent_refuse_cancel or o["status"] not in ("waiting", "received"):
            return self._json(200, {"ok": False, "rental": self.public(o)})
        o["status"] = "canceled"
        self.wallet += Decimal(o["price"])           # the refund
        return self._json(200, {"ok": True, "rental": self.public(o)})

    def _do_buy_rental(self, body: dict) -> tuple[int, dict]:
        self.rent_bodies.append(body)
        if self.rent_down or self.rent_buy_down:
            return 503, {"error": "rent_unavailable"}
        if self.fail_next_buy:
            code, self.fail_next_buy = self.fail_next_buy, None
            if code == "price_exceeded":
                return 409, {"error": code, "price": "2.50", "max_price": body["max_price"]}
            return (402 if code == "insufficient_funds" else 409), {"error": code}
        if body.get("h") not in {p["h"] for p in self.rent_periods}:
            return 400, {"error": "invalid_duration"}
        country = str(body.get("country"))
        row = next((r for r in self.rent_list.get(country, []) if r["code"] == body.get("code") and r["in_stock"]), None)
        if row is None:
            return 409, {"error": "sold_out"}
        price = Decimal(row["price"])
        if Decimal(body["max_price"]) < price:
            return 409, {"error": "price_exceeded", "price": f"{price:.2f}", "max_price": body["max_price"]}
        if self.wallet - self.held < price:
            return 402, {"error": "insufficient_funds"}
        self.wallet -= price                         # paid when rented: nothing is held
        self.next_id += 1
        now = dt.datetime.now(UTC)
        o = {"id": self.next_id, "kind": "rent", "service": row["code"], "service_name": row["name"], "country": country,
             "country_name": next((p["name"] for p in self.rent_places if p["country"] == country), country),
             "phone": f"1777000{self.next_id}", "verification": "sms", "status": "waiting", "status_label": "",
             "price": f"{price:.2f}", "code": None, "codes": [], "operator": None, "created_at": iso(now),
             "expires_at": iso(now + dt.timedelta(hours=body["h"])), "cancel_available_at": None,
             "_charged": True, "_start": now, "_messages": []}
        self.orders[o["id"]] = o
        return 201, {"rental": self.public(o)}

    def _do_buy_email(self, body: dict) -> tuple[int, dict]:
        self.email_bodies.append(body)
        if self.fail_next_buy:
            code, self.fail_next_buy = self.fail_next_buy, None
            return (402 if code == "insufficient_funds" else 409), {"error": code}
        site, domain = body.get("site"), body.get("domain")
        row = next((d for d in self.email_domains.get(site, []) if d["domain"] == domain and d["in_stock"]), None)
        if row is None:
            return 409, {"error": "sold_out"}
        price = Decimal(row["price"])
        if Decimal(body["max_price"]) < price:
            return 409, {"error": "price_exceeded", "price": f"{price:.2f}", "max_price": body["max_price"]}
        if self.wallet - self.held < price:
            return 402, {"error": "insufficient_funds"}
        self.held += price
        self.next_id += 1
        now = dt.datetime.now(UTC)
        name = next((s["name"] for s in self.email_sites_list if s["site"] == site), site)
        o = {"id": self.next_id, "kind": "email", "service": site, "service_name": name, "country": domain,
             "country_name": domain, "phone": f"box{self.next_id}@{domain}", "verification": "sms",
             "status": "waiting", "status_label": "", "price": f"{price:.2f}", "code": None, "codes": [],
             "operator": None, "created_at": iso(now), "expires_at": iso(now + dt.timedelta(minutes=20)),
             "cancel_available_at": iso(now + dt.timedelta(seconds=125)), "_mail": {}}
        self.orders[o["id"]] = o
        return 201, {"email": self.email_public(o)}

    def _do_buy(self, body: dict) -> tuple[int, dict]:
        if "site" in body:
            return self._do_buy_email(body)
        if "gb" in body:
            return self._do_buy_proxy(body)
        if "h" in body:
            return self._do_buy_rental(body)
        if "pkg" in body:
            return self._do_buy_esim(body)
        if self.fail_next_buy:
            code, self.fail_next_buy = self.fail_next_buy, None
            if code == "insufficient_funds":
                return 402, {"error": code}
            if code == "price_exceeded":
                return 409, {"error": code, "price": "0.45", "max_price": body["max_price"]}
            return 409, {"error": code}
        row = next((r for r in self.countries.get(body["service"], []) if r["country"] == body["country"]), None)
        if row is None:
            return 409, {"error": "sold_out"}
        self.number_bodies.append(body)
        if body.get("operator"):
            offered = list(row.get("operators") or [])
            if not offered:
                return 400, {"error": "operators_unavailable", "country": body["country"]}
            unknown = [x for x in str(body["operator"]).split(",") if x not in offered]
            if unknown:
                return 400, {"error": "bad_operator", "unknown": unknown, "operators": offered}
        price = Decimal(self.true_reserve.get((body["service"], body["country"]), row["price_max"]))
        if Decimal(body["max_price"]) < price:
            return 409, {"error": "price_exceeded", "price": f"{price:.2f}", "max_price": body["max_price"]}
        if self.wallet - self.held < price:
            return 402, {"error": "insufficient_funds"}
        self.held += price
        self.next_id += 1
        now = dt.datetime.now(UTC)
        o = {"id": self.next_id, "kind": "sms", "service": body["service"], "service_name": "WhatsApp",
             "country": body["country"], "country_name": row["name"], "phone": f"1555000{self.next_id}",
             "verification": "sms", "status": "waiting" if row["in_stock"] else "pending",
             "status_label": "", "price": f"{price:.2f}", "code": None, "codes": [],
             "operator": body.get("operator") or None,
             "created_at": iso(now), "expires_at": iso(now + dt.timedelta(minutes=20)),
             "cancel_available_at": iso(now + dt.timedelta(seconds=125))}
        if not row["in_stock"]:
            o["phone"] = None
        self.orders[o["id"]] = o
        return 201, {"number": self.public(o)}


class FakeFx:
    """The two public sources of the dollar-to-rupiah rate (app/fx.py)."""

    def __init__(self):
        self.first, self.second = 18195.480115, 18190.1
        self.down: set[str] = set()
        self.calls: list[str] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.calls.append(host)
        if host in self.down:
            return httpx.Response(503, text="down")
        if host == "open.er-api.com":
            return httpx.Response(200, json={"result": "success", "base_code": "USD", "rates": {"IDR": self.first, "EUR": 0.9}})
        if host == "cdn.jsdelivr.net":
            return httpx.Response(200, json={"date": "2026-11-23", "usd": {"idr": self.second, "eur": 0.9}})
        return httpx.Response(404, text="?")


# ─── Telegram ────────────────────────────────────────────────────────────────
class FakeSession(BaseSession):
    """Records every Bot API call and answers with plausible objects."""

    def __init__(self, bot_id: int = 777, username: str = "my_shop_bot"):
        super().__init__()
        self.requests: list = []
        self.bot_id = bot_id
        self.username = username
        self.msg_id = 100
        self.fail_get_me = 0          # next N getMe calls fail (a network blip at boot)
        self.fail_send = 0            # next N sendMessage calls hit a flood limit
        self.late_answers = 0         # next N answers to a tap come too late for Telegram
        self.bad_sends = 0            # next N sendMessage calls are refused outright
        self.chats: dict = {}         # getChat: chat id or @username -> an object with id, type, title
        self.chat_rights: dict = {}   # getChatMember: chat id -> an object with status, can_post_messages
        self.closed_chats: set = set()   # sendMessage to these chats is refused (the bot lost its right to post)

    async def close(self) -> None:
        pass

    async def stream_content(self, *a, **k):  # pragma: no cover
        raise NotImplementedError

    async def make_request(self, bot, method, timeout=None):  # noqa: ANN001
        self.requests.append(method)
        if isinstance(method, GetMe) and self.fail_get_me > 0:
            self.fail_get_me -= 1
            from aiogram.exceptions import TelegramNetworkError
            raise TelegramNetworkError(method=method, message="boot blip")
        if isinstance(method, SendMessage) and self.fail_send > 0:
            self.fail_send -= 1
            from aiogram.exceptions import TelegramRetryAfter
            raise TelegramRetryAfter(method=method, message="flood", retry_after=3)
        if isinstance(method, AnswerCallbackQuery) and self.late_answers > 0:
            self.late_answers -= 1
            from aiogram.exceptions import TelegramBadRequest
            raise TelegramBadRequest(method=method, message="Bad Request: query is too old and response timeout "
                                                            "expired or query ID is invalid")
        if isinstance(method, SendMessage) and self.bad_sends > 0:
            self.bad_sends -= 1
            from aiogram.exceptions import TelegramBadRequest
            raise TelegramBadRequest(method=method, message="Bad Request: chat not found")
        if isinstance(method, GetChat):
            chat = self.chats.get(method.chat_id)
            if chat is None:
                from aiogram.exceptions import TelegramBadRequest
                raise TelegramBadRequest(method=method, message="Bad Request: chat not found")
            return chat
        if isinstance(method, GetChatMember):
            from types import SimpleNamespace
            return self.chat_rights.get(method.chat_id) or SimpleNamespace(status="left")
        if isinstance(method, SendMessage) and method.chat_id in self.closed_chats:
            from aiogram.exceptions import TelegramForbiddenError
            raise TelegramForbiddenError(method=method, message="Forbidden: bot is not a member of the channel chat")
        if isinstance(method, GetMe):
            return User(id=self.bot_id, is_bot=True, first_name="My Shop", username=self.username)
        if isinstance(method, (SendMessage, EditMessageText)):
            self.msg_id += 1
            chat_id = method.chat_id
            return Message.model_validate({
                "message_id": method.message_id if isinstance(method, EditMessageText) and method.message_id else self.msg_id,
                "date": int(dt.datetime.now().timestamp()), "chat": {"id": chat_id, "type": "private"},
                "text": method.text}, context={"bot": bot})
        if isinstance(method, SendPhoto):
            self.msg_id += 1
            return Message.model_validate({
                "message_id": self.msg_id, "date": int(dt.datetime.now().timestamp()),
                "chat": {"id": method.chat_id, "type": "private"}, "caption": method.caption,
                "photo": [{"file_id": "f", "file_unique_id": "u", "width": 8, "height": 8}]}, context={"bot": bot})
        if isinstance(method, (AnswerCallbackQuery, DeleteMessage, SetMyCommands)):
            return True
        return True

    # helpers
    def texts(self) -> list[str]:
        return [m.text for m in self.requests if isinstance(m, (SendMessage, EditMessageText))]

    def last_text(self) -> str:
        t = self.texts()
        return t[-1] if t else ""

    def alerts(self) -> list[str]:
        return [m.text or "" for m in self.requests if isinstance(m, AnswerCallbackQuery)]

    def last_markup(self):
        for m in reversed(self.requests):
            if isinstance(m, (SendMessage, EditMessageText)):
                return m.reply_markup
        return None

    def last_to(self, chat_id: int):
        """(text, reply_markup) of the latest message sent or edited in one chat. A notice
        to the shop owner sent at the same moment (a first purchase) does not hide the
        customer's own screen, as it can with last_text()."""
        for m in reversed(self.requests):
            if isinstance(m, (SendMessage, EditMessageText)) and m.chat_id == chat_id:
                return m.text or "", m.reply_markup
        return "", None


def fake_bot(session: FakeSession) -> Bot:
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    return Bot("123456:" + "A" * 35, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


# ─── payment gateways (app/payments.py) ──────────────────────────────────────
class FakeGateways:
    """OxaPay (api.oxapay.com/v1) and Crypto Pay (pay.crypt.bot/api) for one shop
    owner's own account. Tests set invoice states and knobs, then let the real
    payments code talk to them through an httpx.MockTransport."""

    def __init__(self, ox_key: str = "OXA-GOOD-KEY-123", cb_token: str = "12345:CRYPTOPAYTOKEN"):
        self.ox_key, self.cb_token = ox_key, cb_token
        self.ox: dict[str, dict] = {}        # track_id -> {"status", "amount", "sandbox", ...}
        self.cb: dict[int, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.refuse_create = False
        self.next = 1
        # KaseraPay (pay.kasera.id/v1): a live key and a test key of one account
        self.ks_key, self.ks_test_key = "kp_live_GOODKEY1234567890", "kp_test_GOODKEY1234567890"
        self.ks: dict[str, dict] = {}
        self.ks_idem: dict[str, str] = {}
        self.ks_bodies: list[dict] = []
        self.ks_naive = False              # answer the expiry without a time zone

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        self.calls.append((host, path))
        if host == "api.oxapay.com":
            if request.headers.get("merchant_api_key") != self.ox_key:
                return httpx.Response(400, json={"data": {}, "message": "", "error": {
                    "type": "invalid_key", "key": "merchant_api_key", "message": "Invalid merchant API key"},
                    "status": 400})
            if request.method == "POST" and path == "/v1/payment/invoice":
                body = json.loads(request.content)
                if self.refuse_create:
                    return httpx.Response(400, json={"error": {"message": "Merchant is blocked"}, "status": 400})
                track = f"T{self.next}"
                self.next += 1
                self.ox[track] = {"status": "Waiting", "amount": body["amount"], "sandbox": body.get("sandbox"),
                                  "fee_paid_by_payer": body.get("fee_paid_by_payer"), "order_id": body["order_id"]}
                exp = int((dt.datetime.now(UTC) + dt.timedelta(minutes=body["lifetime"])).timestamp())
                return httpx.Response(200, json={"data": {"track_id": track, "payment_url":
                                                          f"https://pay.oxapay.com/m1/{track}", "expired_at": exp},
                                                 "message": "ok", "error": {}, "status": 200})
            if request.method == "GET" and path.startswith("/v1/payment/"):
                track = path.rsplit("/", 1)[1]
                inv = self.ox.get(track)
                if inv is None:
                    return httpx.Response(404, json={"error": {"message": "not found"}, "status": 404})
                return httpx.Response(200, json={"data": {"track_id": track, "status": inv["status"]},
                                                 "message": "ok", "error": {}, "status": 200})
        if host == "pay.kasera.id":
            auth = request.headers.get("authorization", "")
            if auth not in (f"Bearer {self.ks_key}", f"Bearer {self.ks_test_key}"):
                return httpx.Response(401, json={"error": {"code": "unauthorized", "message": "Invalid API key"}})
            if request.method == "POST" and path == "/v1/transactions":
                body = json.loads(request.content)
                self.ks_bodies.append(body)
                if self.refuse_create:
                    return httpx.Response(429, json={"error": {"code": "unverified_count_cap",
                                                               "message": "Unverified accounts can create 10 payments"}})
                idem = request.headers.get("idempotency-key") or f"none-{self.next}"
                if idem not in self.ks_idem:
                    tid = f"payreq_{self.next}"
                    self.next += 1
                    # The real gateway answers in Jakarta time: "2026-11-24T08:15:23+07:00".
                    wib = dt.timezone(dt.timedelta(hours=7))
                    until = (dt.datetime.now(UTC) + dt.timedelta(minutes=body.get("expires_in_minutes", 60))
                             ).astimezone(wib).replace(microsecond=0)
                    made = dt.datetime.now(wib).replace(microsecond=0)
                    if self.ks_naive:
                        until = until.replace(tzinfo=None)
                    self.ks[tid] = {"id": tid, "status": "pending", "amount": body["amount"], "currency": "IDR",
                                    "livemode": auth.endswith(self.ks_key), "payment_method": "qris",
                                    "payment": {"type": "qr", "qr_string": f"00020101021226670016ID.CO.QRIS.WWW{tid}"},
                                    "expires_at": until.isoformat(), "created_at": made.isoformat(),
                                    "paid_at": None, "fee": 285, "net": body["amount"] - 285,
                                    "merchant_ref": body.get("merchant_ref"), "external_id": body.get("external_id")}
                    self.ks_idem[idem] = tid
                return httpx.Response(201, json=self.ks[self.ks_idem[idem]])
            if request.method == "GET" and path.startswith("/v1/transactions/"):
                t = self.ks.get(path.rsplit("/", 1)[1])
                if t is None:
                    return httpx.Response(404, json={"error": {"code": "not_found", "message": "No such payment"}})
                return httpx.Response(200, json=t)
        if host == "pay.crypt.bot":
            if request.headers.get("crypto-pay-api-token") != self.cb_token:
                return httpx.Response(401, json={"ok": False, "error": {"code": 401, "name": "UNAUTHORIZED"}})
            body = json.loads(request.content or b"{}")
            method = path.rsplit("/", 1)[1]
            if method == "getMe":
                return httpx.Response(200, json={"ok": True, "result": {"app_id": 9, "name": "My shop app"}})
            if method == "createInvoice":
                if self.refuse_create:
                    return httpx.Response(400, json={"ok": False, "error": {"code": 400, "name": "APP_BLOCKED"}})
                iid = self.next
                self.next += 1
                self.cb[iid] = {"status": "active", **body}
                return httpx.Response(200, json={"ok": True, "result": {
                    "invoice_id": iid, "status": "active", "bot_invoice_url": f"https://t.me/CryptoBot?start=IV{iid}"}})
            if method == "getInvoices":
                ids = [int(x) for x in str(body.get("invoice_ids", "")).split(",") if x]
                return httpx.Response(200, json={"ok": True, "result": {"items": [
                    {"invoice_id": i, "status": self.cb[i]["status"]} for i in ids if i in self.cb]}})
        return httpx.Response(404, json={"error": "no such route"})
