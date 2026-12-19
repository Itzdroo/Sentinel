from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv(override=True)  # always prefer .env over stale session env vars


APP_DIR = Path(__file__).resolve().parents[1]
STATIC_DIR = APP_DIR / "static"


class Settings(BaseModel):
    ethereum_rpc_url: str = Field(default="http://localhost:8545")
    rpc_timeout_seconds: int = Field(default=20, ge=1, le=120)
    block_chunk_size: int = Field(default=5_000, ge=1, le=100_000)
    max_total_logs: int = Field(default=20_000, ge=1, le=100_000)
    max_trace_addresses: int = Field(default=100, ge=1, le=10_000)
    etherscan_api_key: str | None = None
    etherscan_base_url: str = Field(default="https://api.etherscan.io/api")
    etherscan_calls_per_second: int = Field(default=5, ge=1, le=5)
    cache_enabled: bool = True
    cache_ttl_seconds: int = Field(default=900, ge=0)
    persistence_path: Path = Field(default=APP_DIR.parent / "data" / "analyzer_cache.sqlite3")
    public_demo: bool = Field(default=False)
    max_block_range: int = Field(default=5, ge=1, le=100_000)
    tron_api_url: str = Field(default="https://api.trongrid.io")
    tron_api_key: str | None = None
    tron_max_block_range: int = Field(default=50_000, ge=1, le=1_000_000)
    tron_page_limit: int = Field(default=200, ge=1, le=200)
    # Rows kept per address after a full fetch. When a wallet has more transfers
    # than this in the window the smallest ones are dropped and the drop is
    # reported; the largest transfers are never the ones cut. The default is
    # main's shipped cap; the bound is the branch's wider one.
    tron_max_rows_per_address: int = Field(default=400, ge=1, le=50_000)
    # Pages read per address before giving up (200 rows a page), so one busy
    # wallet cannot stall a trace, and a page-budget stop is reported as such.
    tron_max_pages_per_address: int = Field(default=25, ge=1, le=500)
    tron_max_trace_addresses: int = Field(default=30, ge=1, le=10_000)
    # Optional: restrict transfer fetches to one TRC-20 contract. TronGrid filters
    # server-side, which on a busy wallet is the difference between a handful of
    # USDT transfers and a thousand rows of airdropped spam tokens. Off by
    # default so a trace still sees every token unless the operator asks.
    tron_contract_filter: str | None = None
    # Opening-balance derivation is opt-in. It is expensive: on TRON the past
    # balance has to be derived from a live read plus every transfer since the
    # case block, which is a page-through per wallet, and on a wide window that
    # is minutes of enforced waiting. Nothing in the product reads the number -
    # no rule, no score, no page element - so the default is off and the
    # conservation block reports not_available instead.
    balance_lookup_enabled: bool = Field(default=False)
    # How many wallets may get a balance-at-window-start lookup in one trace.
    tron_balance_lookup_limit: int = Field(default=0, ge=0, le=500)
    tron_calls_per_second: int = Field(default=5, ge=1, le=50)
    # TronGrid rate-limits on credits per second, not on requests. 300 is the
    # ceiling for requests without a key, so it is the default that is safe for
    # every deployment; raise it to the account's per-second limit when a key is
    # configured and the dashboard shows a higher one.
    tron_credits_per_second: int = Field(default=300, ge=1, le=100_000)
    database_url: str | None = None
    admin_key: str | None = None
    analytics_db_path: Path = Field(default=APP_DIR.parent / "data" / "analytics.sqlite3")
    ml_history_pages: int = Field(default=2, ge=0, le=10)
    ml_history_wallets: int = Field(default=25, ge=0, le=200)
    # Which provider widens a wallet's history. "blockscout" reads the public
    # endpoint, 50 transfers a page. "alchemy" reads through the RPC URL the app
    # already holds, 1,000 a page, and falls back to Blockscout per wallet. The
    # default keeps the source every published number was measured on.
    ml_history_provider: Literal["blockscout", "alchemy"] = Field(default="blockscout")
    # Pages per direction when Alchemy is the provider. Its page is 1,000 rows
    # against Blockscout's 50, so the two depths are not the same number.
    #
    # Two, from the measured distribution rather than from taste: of the frozen
    # set's 58 censored wallets, 35 have under 2,000 transfers and are covered
    # by two pages, and 20 have more than 10,000, which no small budget covers.
    # Ten pages returns 40 of the 58 complete against 36 at two, and leaves the
    # same twenty biggest wallets censored, so it costs five times the worst case
    # for four wallets. The tail needs a different design, not a bigger number.
    ml_history_alchemy_pages: int = Field(default=2, ge=1, le=20)
    analytics_salt: str = Field(default="sentinel-demo-analytics")

    @classmethod
    def from_env(cls) -> "Settings":
        balance_lookup_enabled = os.getenv("BALANCE_LOOKUP_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
        return cls(
            ethereum_rpc_url=os.getenv("ETHEREUM_RPC_URL", "http://localhost:8545"),
            rpc_timeout_seconds=int(os.getenv("RPC_TIMEOUT_SECONDS", "20")),
            block_chunk_size=int(os.getenv("BLOCK_CHUNK_SIZE", "5000")),
            max_total_logs=int(os.getenv("MAX_TOTAL_LOGS", "20000")),
            max_trace_addresses=int(os.getenv("MAX_TRACE_ADDRESSES", "100")),
            etherscan_api_key=os.getenv("ETHERSCAN_API_KEY") or None,
            etherscan_base_url=os.getenv("ETHERSCAN_BASE_URL", "https://api.etherscan.io/api"),
            etherscan_calls_per_second=int(os.getenv("ETHERSCAN_CALLS_PER_SECOND", "5")),
            cache_enabled=os.getenv("CACHE_ENABLED", "true").lower() in {"1", "true", "yes", "on"},
            cache_ttl_seconds=int(os.getenv("CACHE_TTL_SECONDS", "900")),
            persistence_path=Path(os.getenv("PERSISTENCE_PATH", str(APP_DIR.parent / "data" / "analyzer_cache.sqlite3"))),
            public_demo=os.getenv("PUBLIC_DEMO", "false").lower() in {"1", "true", "yes", "on"},
            max_block_range=int(os.getenv("MAX_BLOCK_RANGE", "5")),
            tron_api_url=os.getenv("TRON_API_URL", "https://api.trongrid.io"),
            tron_api_key=os.getenv("TRON_API_KEY") or None,
            tron_max_block_range=int(os.getenv("TRON_MAX_BLOCK_RANGE", "50000")),
            tron_page_limit=int(os.getenv("TRON_PAGE_LIMIT", "200")),
            tron_max_rows_per_address=int(os.getenv("TRON_MAX_ROWS_PER_ADDRESS", "400")),
            tron_max_pages_per_address=int(os.getenv("TRON_MAX_PAGES_PER_ADDRESS", "25")),
            tron_max_trace_addresses=int(os.getenv("TRON_MAX_TRACE_ADDRESSES", "30")),
            tron_contract_filter=os.getenv("TRON_CONTRACT_FILTER") or None,
            balance_lookup_enabled=balance_lookup_enabled,
            tron_balance_lookup_limit=(
                int(os.getenv("TRON_BALANCE_LOOKUP_LIMIT", "40")) if balance_lookup_enabled else 0
            ),
            tron_calls_per_second=int(os.getenv("TRON_CALLS_PER_SECOND", "5")),
            tron_credits_per_second=int(os.getenv("TRON_CREDITS_PER_SECOND", "300")),
            database_url=os.getenv("DATABASE_URL") or None,
            admin_key=os.getenv("ADMIN_KEY") or None,
            analytics_db_path=Path(os.getenv("ANALYTICS_DB_PATH", str(APP_DIR.parent / "data" / "analytics.sqlite3"))),
            ml_history_pages=int(os.getenv("ML_HISTORY_PAGES", "2")),
            ml_history_wallets=int(os.getenv("ML_HISTORY_WALLETS", "25")),
            ml_history_provider=os.getenv("ML_HISTORY_PROVIDER", "blockscout").lower(),
            ml_history_alchemy_pages=int(os.getenv("ML_HISTORY_ALCHEMY_PAGES", "2")),
            analytics_salt=os.getenv("ANALYTICS_SALT", "sentinel-demo-analytics"),
        )
