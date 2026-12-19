"""Wider history for the wallets a case is about to rank.

A case traces a handful of blocks, and production clamps the trace to
``MAX_BLOCK_RANGE`` blocks (5 by default), so the model used to see a five-block
slice of every wallet it scored. Scored at that width the shipped artifact is
close to chance: 0.554 ROC AUC on a 147-wallet holdout, against 0.947 when the
same artifact sees the wallet's wider fetched history, and the high band fires on
17.9% of ordinary wallets against 1.3% widened. This module fetches more of each
ranked wallet's own transfers so the model scores the wallet rather than the
slice.

It is bounded on purpose, because every page is an API call:

* only wallets that can appear in the ranking are widened (the engine decides);
* the depth is configuration, so a deployment can trade cost against accuracy;
* everything fetched is cached, so a second trace of the same case is cheap;
* a wallet whose history cannot be fetched keeps its case-window features rather
  than being dropped or scored on nothing.
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.models.schemas import DecodedTransferEvent

# One Blockscout endpoint per chain, and only the chains that have one. The
# provider refuses a chain it has no endpoint for rather than reading another
# chain's history for the same address.
BLOCKSCOUT_BASES: dict[str, str] = {
    "ethereum": "https://eth.blockscout.com/api/v2",
}
BLOCKSCOUT_BASE = BLOCKSCOUT_BASES["ethereum"]
DEFAULT_HISTORY_TTL_SECONDS = 24 * 3600
DEFAULT_HISTORY_PAGES = 2
MAX_HISTORY_PAGES = 10


@dataclass(frozen=True)
class HistoryBudget:
    """How much widening a deployment is willing to pay for."""

    pages: int = DEFAULT_HISTORY_PAGES

    def __post_init__(self) -> None:
        if self.pages < 0 or self.pages > MAX_HISTORY_PAGES:
            raise ValueError(f"history pages must be between 0 and {MAX_HISTORY_PAGES}, got {self.pages}")

    @property
    def enabled(self) -> bool:
        return self.pages > 0


class WalletHistoryCache:
    """One row per (address, chain, pages): the fetched events, with a TTL."""

    def __init__(self, db_path: Path, *, ttl_seconds: int = DEFAULT_HISTORY_TTL_SECONDS) -> None:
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
                create table if not exists wallet_history (
                    address text not null,
                    chain text not null,
                    pages integer not null,
                    events_json text not null,
                    fetched_at integer not null,
                    primary key (address, chain, pages)
                )
                """
            )

    def get(self, address: str, chain: str, pages: int) -> list[dict] | None:
        with self._connect() as connection:
            row = connection.execute(
                "select events_json, fetched_at from wallet_history where address = ? and chain = ? and pages = ?",
                (address.lower(), chain, pages),
            ).fetchone()
        if row is None:
            return None
        events_json, fetched_at = row
        if self.ttl_seconds and int(time.time()) - int(fetched_at) > self.ttl_seconds:
            return None
        return json.loads(events_json)

    def put(self, address: str, chain: str, pages: int, events: list[dict]) -> None:
        with self._connect() as connection:
            connection.execute(
                "insert or replace into wallet_history (address, chain, pages, events_json, fetched_at) "
                "values (?, ?, ?, ?, ?)",
                (address.lower(), chain, pages, json.dumps(events), int(time.time())),
            )

    def count(self) -> int:
        with self._connect() as connection:
            return int(connection.execute("select count(*) from wallet_history").fetchone()[0])


def fetch_evm_history(
    address: str, pages: int, *, timeout: float = 20.0, base_url: str = BLOCKSCOUT_BASE
) -> list[dict]:
    """ERC-20 transfers for one address, newest first, up to ``pages`` pages."""

    items: list[dict] = []
    params: dict | None = {"type": "ERC-20"}
    for _ in range(pages):
        query = "&".join(f"{key}={value}" for key, value in (params or {}).items())
        url = f"{base_url}/addresses/{address}/token-transfers" + (f"?{query}" if query else "")
        request = urllib.request.Request(
            url, headers={"accept": "application/json", "user-agent": "cupel-wallet-history/1"}
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            break
        items.extend(payload.get("items") or [])
        params = payload.get("next_page_params")
        if not params:
            break
    return items


def to_event(item: dict) -> DecodedTransferEvent | None:
    """Blockscout transfer row to the app's event model."""

    token = item.get("token") or {}
    total = item.get("total") or {}
    sender = (item.get("from") or {}).get("hash")
    recipient = (item.get("to") or {}).get("hash")
    if not (sender and recipient and total.get("value") is not None):
        return None
    decimals = int(token.get("decimals") or 0)
    raw_value = int(total["value"])
    timestamp = item.get("timestamp") or ""
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00")) if timestamp else None
    except ValueError:
        parsed = None
    return DecodedTransferEvent(
        contract_address=str(token.get("address_hash") or "0x" + "0" * 40),
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=sender,
        to_address=recipient,
        value_raw=max(raw_value, 0),
        amount=raw_value / (10**decimals) if decimals else float(raw_value),
        token_symbol=str(token.get("symbol") or "UNKNOWN"),
        decimals=decimals,
        block_number=int(item.get("block_number") or 0),
        block_timestamp=int(parsed.timestamp()) if parsed else 0,
        tx_hash=str(item.get("transaction_hash") or ""),
        log_index=int(item.get("log_index") or 0),
    )


class WalletHistoryProvider:
    """Cache in front of the history fetch."""

    def __init__(
        self,
        cache: WalletHistoryCache,
        *,
        budget: HistoryBudget | None = None,
        fetcher=fetch_evm_history,
        bases: dict[str, str] | None = None,
    ) -> None:
        self.cache = cache
        self.budget = budget or HistoryBudget()
        self.fetcher = fetcher
        self.bases = dict(bases if bases is not None else BLOCKSCOUT_BASES)

    def supports(self, chain: str) -> bool:
        """Whether this deployment can read history for a chain at all."""

        return self.budget.enabled and chain.lower() in self.bases

    def history(self, address: str, chain: str = "ethereum") -> list[DecodedTransferEvent]:
        if not self.supports(chain):
            return []
        chain_key = chain.lower()
        cached = self.cache.get(address, chain_key, self.budget.pages)
        if cached is None:
            cached = self.fetcher(address, self.budget.pages, base_url=self.bases[chain_key])
            self.cache.put(address, chain_key, self.budget.pages, cached)
        events = [event for event in (to_event(item) for item in cached) if event is not None]
        return events

    def history_for(self, addresses: list[str], chain: str = "ethereum") -> dict[str, list[DecodedTransferEvent]]:
        return {address.lower(): self.history(address, chain) for address in addresses}
