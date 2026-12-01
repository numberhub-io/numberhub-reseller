"""Settings from the environment / .env (see .env.example)."""
from __future__ import annotations

from decimal import Decimal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    builder_bot_token: str = ""
    admin_ids: str = ""
    secret_key: str = ""
    db_url: str = "sqlite+aiosqlite:///./reseller.db"
    numberhub_api: str = "https://api.numberhub.io/v1"
    numberhub_site: str = "https://numberhub.io"
    numberhub_bot: str = "TheNumberHubBot"
    # Every shop on one platform calls the API from the same address, and the API
    # allows 10 requests a second per address (with a short burst of 20); past that
    # it answers 429. Calls are paced below that for the whole process; deposit checks,
    # which run in batches, get a smaller share so a customer's purchase never waits
    # behind them. 0 = no pacing.
    numberhub_api_per_sec: float = 8.0
    numberhub_api_burst: int = 16
    payment_checks_per_sec: float = 4.0
    # Each API key has a limit of its own as well: 60 calls in any 10 seconds. A shop's
    # client paces its own key under that (5 a second after 6 at once is at most 56 in
    # 10 seconds), so a busy shop is never refused for rate. 0 = no pacing.
    numberhub_key_per_sec: float = 5.0
    numberhub_key_burst: int = 6
    default_markup_pct: Decimal = Decimal("30")
    max_markup_pct: Decimal = Decimal("300")
    sync_interval_sec: float = 5.0
    max_open_per_member: int = 10
    max_open_per_route: int = 3
    # Hosted shops (app/provision.py): NumberHub's own bot creates shops from just a
    # bot token. Off unless a secret of 32+ characters is set; 127.0.0.1 only.
    provision_secret: str = ""
    provision_port: int = 8097
    # Built-in USDT payments (app/payments.py): what a shop gets while its owner has
    # not chosen. False = each owner turns it on in Admin → Payments.
    numberhub_pay_default: bool = False

    @property
    def admin_id_list(self) -> list[int]:
        return [int(x) for x in self.admin_ids.replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()]


settings = Settings()
