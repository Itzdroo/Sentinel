"""Chain facts about a wallet, cached.

The risk model needs to know how big a wallet's whole life is before it can say
how much of that life a case window represents: 400 transfers is a sliver for a
payment processor and the entire history of a wallet opened last week. That
number comes from the chain, costs a request per wallet, and changes slowly, so
it is cached here rather than fetched per trace.

The cache is its own table on purpose. Investigation history and chain facts
have different retention rules: a case may have to be kept for years, while a
transaction count is stale in a week. Keeping them together would force one
policy on both.

Nothing here stores a wallet that was not actually traced.
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

BLOCKSCOUT_BASE = "https://eth.blockscout.com/api/v2"
TRONGRID_BASE = "https://api.trongrid.io"
DEFAULT_TTL_SECONDS = 7 * 24 * 3600


@dataclass(frozen=True)
class ChainFact:
    address: str
    chain: str
    lifetime_transaction_count: int | None
    first_seen: int | None
    last_observed: int | None
    fetched_at: int

    @property
    def fresh(self) -> bool:
        return True


class ChainFactsCache:
    """SQLite-backed cache with a TTL, one row per (address, chain)."""

    def __init__(self, db_path: Path, *, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        self.db_path = Path(db_path)
        self.ttl_seconds = ttl_seconds
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.execute("pragma journal_mode=wal")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                create table if not exists chain_facts (
                    address text not null,
                    chain text not null,
                    lifetime_transaction_count integer,
                    first_seen integer,
                    last_observed integer,
                    fetched_at integer not null,
                    primary key (address, chain)
                )
                """
            )

    def get(self, address: str, chain: str) -> ChainFact | None:
        key = address.lower()
        with self._connect() as connection:
            row = connection.execute(
                "select address, chain, lifetime_transaction_count, first_seen, last_observed, fetched_at "
                "from chain_facts where address = ? and chain = ?",
                (key, chain),
            ).fetchone()
        if row is None:
            return None
        fact = ChainFact(*row)
        if self.ttl_seconds and int(time.time()) - fact.fetched_at > self.ttl_seconds:
            return None
        return fact

    def put(self, fact: ChainFact) -> None:
        with self._connect() as connection:
            connection.execute(
                "insert or replace into chain_facts "
                "(address, chain, lifetime_transaction_count, first_seen, last_observed, fetched_at) "
                "values (?, ?, ?, ?, ?, ?)",
                (
                    fact.address.lower(),
                    fact.chain,
                    fact.lifetime_transaction_count,
                    fact.first_seen,
                    fact.last_observed,
                    fact.fetched_at or int(time.time()),
                ),
            )

    def count(self) -> int:
        with self._connect() as connection:
            return int(connection.execute("select count(*) from chain_facts").fetchone()[0])


def fetch_evm_lifetime(address: str, *, timeout: float = 15.0) -> int | None:
    """Lifetime ERC-20 transfer count from Blockscout's per-address counters."""

    url = f"{BLOCKSCOUT_BASE}/addresses/{address}/counters"
    request = urllib.request.Request(url, headers={"accept": "application/json", "user-agent": "cupel-chain-facts/1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return None
    value = payload.get("token_transfers_count")
    return int(value) if value is not None else None


def fetch_tron_lifetime(address: str, api_key: str | None, *, timeout: float = 15.0) -> int | None:
    """Lifetime TRC-20 transfer count for a TRON account, best effort.

    TronGrid does not expose a single lifetime counter, so this reads the account
    record and counts the transfer entries it returns. Treat the result as a
    lower bound; the caller floors it at what the trace actually saw.
    """

    if not api_key:
        return None
    url = f"{TRONGRID_BASE}/v1/accounts/{address}/transactions?only_confirmed=true&limit=1"
    request = urllib.request.Request(
        url,
        headers={"accept": "application/json", "TRON-PRO-API-KEY": api_key, "user-agent": "cupel-chain-facts/1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return None
    data = payload.get("data") or []
    if not isinstance(data, list):
        return None
    # TronGrid reports a total when it has one; otherwise the page size is all we know.
    total = payload.get("total")
    if isinstance(total, int):
        return total
    return len(data) or None


class ChainFactsService:
    """Cache in front of the per-chain providers."""

    def __init__(
        self,
        cache: ChainFactsCache,
        *,
        tron_api_key: str | None = None,
        evm_fetcher=fetch_evm_lifetime,
        tron_fetcher=fetch_tron_lifetime,
    ) -> None:
        self.cache = cache
        self.tron_api_key = tron_api_key
        self.evm_fetcher = evm_fetcher
        self.tron_fetcher = tron_fetcher

    def lifetime(self, address: str, chain: str = "ethereum") -> int | None:
        cached = self.cache.get(address, chain)
        if cached is not None:
            return cached.lifetime_transaction_count
        if chain in {"tron", "trx"}:
            value = self.tron_fetcher(address, self.tron_api_key)
        else:
            value = self.evm_fetcher(address)
        self.cache.put(
            ChainFact(
                address=address,
                chain=chain,
                lifetime_transaction_count=value,
                first_seen=None,
                last_observed=None,
                fetched_at=int(time.time()),
            )
        )
        return value

    def lifetime_map(self, addresses: list[str], chain: str = "ethereum") -> dict[str, int]:
        """Lifetime counts for the wallets a case is about to rank."""

        found: dict[str, int] = {}
        for address in addresses:
            value = self.lifetime(address, chain)
            if value:
                found[address.lower()] = value
        return found
