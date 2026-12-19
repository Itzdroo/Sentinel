from __future__ import annotations

import os
from pathlib import Path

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
    tron_max_rows_per_address: int = Field(default=400, ge=1, le=10_000)
    tron_max_trace_addresses: int = Field(default=30, ge=1, le=10_000)
    tron_calls_per_second: int = Field(default=5, ge=1, le=50)
    database_url: str | None = None
    admin_key: str | None = None
    analytics_db_path: Path = Field(default=APP_DIR.parent / "data" / "analytics.sqlite3")
    ml_history_pages: int = Field(default=2, ge=0, le=10)
    ml_history_wallets: int = Field(default=25, ge=0, le=200)
    analytics_salt: str = Field(default="sentinel-demo-analytics")

    @classmethod
    def from_env(cls) -> "Settings":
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
            tron_max_trace_addresses=int(os.getenv("TRON_MAX_TRACE_ADDRESSES", "30")),
            tron_calls_per_second=int(os.getenv("TRON_CALLS_PER_SECOND", "5")),
            database_url=os.getenv("DATABASE_URL") or None,
            admin_key=os.getenv("ADMIN_KEY") or None,
            analytics_db_path=Path(os.getenv("ANALYTICS_DB_PATH", str(APP_DIR.parent / "data" / "analytics.sqlite3"))),
            ml_history_pages=int(os.getenv("ML_HISTORY_PAGES", "2")),
            ml_history_wallets=int(os.getenv("ML_HISTORY_WALLETS", "25")),
            analytics_salt=os.getenv("ANALYTICS_SALT", "sentinel-demo-analytics"),
        )
