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

# Alchemy reads history through the same JSON-RPC URL the app already holds, so
# a deployment that traces through Alchemy can widen through it too. Each row
# records which provider produced it, because a case widened through both is a
# mixed set and has to say so.
ALCHEMY_SOURCE = "alchemy:eth"
BLOCKSCOUT_SOURCE = "blockscout:eth"
ALCHEMY_PAGE_SIZE = 1000
ALCHEMY_MAX_PAGE_SIZE = 1000
# A page is 1,000 rows here against 50 on Blockscout, so the depth a deployment
# wants is a different number per provider and the ceiling has to allow it.
MAX_ALCHEMY_PAGES = 20
ALCHEMY_TRANSFER_CATEGORY = ("erc20",)
FETCH_ATTEMPTS = 4
FETCH_BACKOFF_SECONDS = 0.4
RATE_LIMIT_CODES = frozenset({-32005, 429})
HISTORY_COMPLETE = "complete"
HISTORY_PAGE_CAP = "page_cap"
HISTORY_RATE_LIMITED = "rate_limited"
HISTORY_READ_ERROR = "read_error"
HISTORY_DISABLED = "disabled"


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


@dataclass(frozen=True)
class HistoryFetch:
    """What one provider returned, which provider it was, and how it ended."""

    rows: list[dict]
    source: str = ""
    status: str = HISTORY_COMPLETE


@dataclass(frozen=True)
class WalletHistory:
    """A wallet's widened history, with the provider that produced it.

    ``source`` names the provider that actually answered, so a wallet Alchemy
    could not read is marked as a Blockscout wallet rather than passed off as an
    Alchemy one. ``status`` says why a fetch ended early: the page budget ran
    out, the provider rate-limited, or the read failed.
    """

    events: list[DecodedTransferEvent]
    source: str = ""
    status: str = HISTORY_COMPLETE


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

    CREATE = """
        create table if not exists wallet_history (
            address text not null,
            chain text not null,
            provider text not null default '',
            pages integer not null,
            events_json text not null,
            fetched_at integer not null,
            source text not null default '',
            status text not null default '',
            primary key (address, chain, provider, pages)
        )
        """

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(self.CREATE)
            columns = {row[1] for row in connection.execute("pragma table_info(wallet_history)")}
            # A cache written before providers had a name keeps working: the
            # older rows are Blockscout rows, which is what they were.
            if "source" not in columns:
                connection.execute("alter table wallet_history add column source text not null default ''")
            if "status" not in columns:
                connection.execute("alter table wallet_history add column status text not null default ''")
            if "provider" not in columns:
                # The provider is part of the key. Without it, flipping the
                # provider would serve the other provider's cached history for
                # the whole TTL and a comparison would measure one source twice.
                connection.execute("alter table wallet_history rename to wallet_history_unkeyed")
                connection.execute(self.CREATE)
                connection.execute(
                    "insert into wallet_history "
                    "(address, chain, provider, pages, events_json, fetched_at, source, status) "
                    "select address, chain, coalesce(nullif(source, ''), ?), pages, events_json, fetched_at, "
                    "coalesce(nullif(source, ''), ?), coalesce(nullif(status, ''), ?) "
                    "from wallet_history_unkeyed",
                    (BLOCKSCOUT_SOURCE, BLOCKSCOUT_SOURCE, HISTORY_COMPLETE),
                )
                connection.execute("drop table wallet_history_unkeyed")

    def get(
        self, address: str, chain: str, pages: int, provider: str = BLOCKSCOUT_SOURCE
    ) -> tuple[list[dict], str, str] | None:
        """``(events, source, status)``, or None when nothing usable is cached."""

        with self._connect() as connection:
            row = connection.execute(
                "select events_json, fetched_at, source, status from wallet_history "
                "where address = ? and chain = ? and provider = ? and pages = ?",
                (address.lower(), chain, provider, pages),
            ).fetchone()
        if row is None:
            return None
        events_json, fetched_at, source, status = row
        if self.ttl_seconds and int(time.time()) - int(fetched_at) > self.ttl_seconds:
            return None
        return json.loads(events_json), source or BLOCKSCOUT_SOURCE, status or HISTORY_COMPLETE

    def put(
        self,
        address: str,
        chain: str,
        pages: int,
        events: list[dict],
        source: str = BLOCKSCOUT_SOURCE,
        status: str = HISTORY_COMPLETE,
        provider: str | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                "insert or replace into wallet_history "
                "(address, chain, provider, pages, events_json, fetched_at, source, status) "
                "values (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    address.lower(),
                    chain,
                    provider or source or BLOCKSCOUT_SOURCE,
                    pages,
                    json.dumps(events),
                    int(time.time()),
                    source,
                    status,
                ),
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


def _rpc_call(rpc_url: str, payload: dict, timeout: float) -> dict:
    """One JSON-RPC POST, with the URL never echoed into an error."""

    request = urllib.request.Request(
        rpc_url,
        data=json.dumps(payload).encode(),
        headers={
            "content-type": "application/json",
            "accept": "application/json",
            "user-agent": "cupel-wallet-history/1",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def _alchemy_page(
    direction: dict,
    page_key: str | None,
    *,
    rpc_url: str,
    timeout: float,
    page_size: int,
) -> tuple[list[dict], str | None, str]:
    """One page of one direction. Returns ``(transfers, next page key, status)``."""

    call: dict = {
        "fromBlock": "0x0",
        "toBlock": "latest",
        "category": list(ALCHEMY_TRANSFER_CATEGORY),
        "maxCount": hex(page_size),
        "withMetadata": True,
        "excludeZeroValue": False,
        "order": "desc",
        **direction,
    }
    if page_key:
        call["pageKey"] = page_key
    payload = {"jsonrpc": "2.0", "id": 1, "method": "alchemy_getAssetTransfers", "params": [call]}
    for attempt in range(FETCH_ATTEMPTS):
        last_attempt = attempt + 1 >= FETCH_ATTEMPTS
        try:
            body = _rpc_call(rpc_url, payload, timeout)
        except urllib.error.HTTPError as exc:
            rate_limited = exc.code in RATE_LIMIT_CODES
            if rate_limited and not last_attempt:
                time.sleep(FETCH_BACKOFF_SECONDS * (2**attempt))
                continue
            return [], None, HISTORY_RATE_LIMITED if rate_limited else HISTORY_READ_ERROR
        except (OSError, ValueError):
            if not last_attempt:
                time.sleep(FETCH_BACKOFF_SECONDS * (2**attempt))
                continue
            return [], None, HISTORY_READ_ERROR
        error = body.get("error") or {}
        if error:
            code = int(error.get("code") or 0)
            rate_limited = code in RATE_LIMIT_CODES
            if rate_limited and not last_attempt:
                time.sleep(FETCH_BACKOFF_SECONDS * (2**attempt))
                continue
            return [], None, HISTORY_RATE_LIMITED if rate_limited else HISTORY_READ_ERROR
        result = body.get("result") or {}
        return result.get("transfers") or [], result.get("pageKey") or None, HISTORY_COMPLETE
    return [], None, HISTORY_RATE_LIMITED


def _alchemy_log_index(item: dict, tx_hash: str, sender: str, recipient: str, value: int) -> int:
    """The transfer's index inside its transaction.

    Alchemy's ``uniqueId`` is ``<hash>:<index>`` for a log-based transfer and
    ``<hash>:external`` for a native one, so the index is read from it when it
    is there. Without one it is derived from the transfer itself, the same way
    the TRON client derives it, so de-duplication against the case window still
    lines up instead of collapsing a wallet's transfers in one transaction.
    """

    _, _, suffix = str(item.get("uniqueId") or "").partition(":")
    if suffix.isdigit():
        return int(suffix)
    from app.services.tron_client import stable_log_index

    return stable_log_index(tx_hash, sender, recipient, value)


def _alchemy_row(item: dict) -> dict | None:
    """An Alchemy transfer in the row shape the rest of this module reads."""

    contract = item.get("rawContract") or {}
    sender = item.get("from")
    recipient = item.get("to")
    raw_value = contract.get("value")
    if not (sender and recipient and raw_value):
        return None
    try:
        value = int(str(raw_value), 16)
    except ValueError:
        return None
    try:
        decimals = int(str(contract.get("decimal") or "0x0"), 16)
    except ValueError:
        decimals = 0
    try:
        block_number = int(str(item.get("blockNum") or "0x0"), 16)
    except ValueError:
        block_number = 0
    tx_hash = str(item.get("hash") or "")
    metadata = item.get("metadata") or {}
    return {
        "block_number": block_number,
        "log_index": _alchemy_log_index(item, tx_hash, sender, recipient, value),
        "timestamp": metadata.get("blockTimestamp") or "",
        "transaction_hash": tx_hash,
        "from": {"hash": sender},
        "to": {"hash": recipient},
        "total": {"value": str(value)},
        "token": {
            "address_hash": contract.get("address") or "0x" + "0" * 40,
            "symbol": item.get("asset") or "UNKNOWN",
            "decimals": decimals,
        },
    }


def fetch_alchemy_history(
    address: str,
    pages: int,
    *,
    rpc_url: str,
    timeout: float = 20.0,
    page_size: int = ALCHEMY_PAGE_SIZE,
) -> HistoryFetch:
    """ERC-20 transfers for one address through Alchemy, in Blockscout's row shape.

    A wallet's transfers sit on both sides of it and Alchemy filters by one side
    at a time, so every page is one call for what the wallet sent and one for
    what it received. The page budget is per direction, the way it is per wallet
    on the Blockscout path.
    """

    size = max(1, min(int(page_size), ALCHEMY_MAX_PAGE_SIZE))
    depth = max(1, int(pages))
    rows: list[dict] = []
    status = HISTORY_COMPLETE
    for direction in ({"fromAddress": address}, {"toAddress": address}):
        page_key: str | None = None
        for _ in range(depth):
            transfers, page_key, page_status = _alchemy_page(
                direction, page_key, rpc_url=rpc_url, timeout=timeout, page_size=size
            )
            if page_status != HISTORY_COMPLETE:
                # A partial read is not a history: the caller falls back to the
                # other provider rather than widening on half a wallet.
                return HistoryFetch(rows=[], source=ALCHEMY_SOURCE, status=page_status)
            rows.extend(row for row in (_alchemy_row(item) for item in transfers) if row is not None)
            if not page_key:
                break
        else:
            if page_key:
                status = HISTORY_PAGE_CAP
    return HistoryFetch(rows=rows, source=ALCHEMY_SOURCE, status=status)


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
    """Cache in front of the history fetch, with Alchemy ahead of Blockscout.

    Alchemy is tried first for a chain it can serve, because it pages 1,000
    transfers at a time against Blockscout's 50 and one page therefore covers
    wallets the public endpoint cannot page at all. A wallet Alchemy cannot
    read - rate-limited, failed, or no key in the environment - falls back to
    Blockscout and is marked with that source rather than censored, so the case
    still scores the wallet and the set says where each row came from.
    """

    def __init__(
        self,
        cache: WalletHistoryCache,
        *,
        budget: HistoryBudget | None = None,
        fetcher=fetch_evm_history,
        bases: dict[str, str] | None = None,
        alchemy_rpc_url: str | None = None,
        alchemy_fetcher=fetch_alchemy_history,
        alchemy_pages: int | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.cache = cache
        self.budget = budget or HistoryBudget()
        self.fetcher = fetcher
        self.bases = dict(bases if bases is not None else BLOCKSCOUT_BASES)
        self.alchemy_rpc_url = alchemy_rpc_url
        self.alchemy_fetcher = alchemy_fetcher
        self.timeout = timeout
        # Alchemy's depth is its own number: a page there is 1,000 transfers
        # against Blockscout's 50, so the depth Blockscout needs to reach a
        # wallet's history is twenty times too shallow here.
        if alchemy_pages is not None and not 1 <= alchemy_pages <= MAX_ALCHEMY_PAGES:
            raise ValueError(f"alchemy pages must be between 1 and {MAX_ALCHEMY_PAGES}, got {alchemy_pages}")
        self.alchemy_pages = alchemy_pages

    def supports(self, chain: str) -> bool:
        """Whether this deployment can read history for a chain at all."""

        return self.budget.enabled and chain.lower() in self.bases

    def alchemy_ready(self, chain: str) -> bool:
        """Whether Alchemy can serve this chain's history here.

        The URL has to name Alchemy: the same variable carries whatever RPC the
        deployment traces through, and a plain node answers no transfer API.
        """

        return chain.lower() == "ethereum" and "alchemy" in (self.alchemy_rpc_url or "").lower()

    def alchemy_depth(self) -> int:
        """Pages per direction when Alchemy is the one being asked."""

        return self.alchemy_pages if self.alchemy_pages is not None else self.budget.pages

    def _fetch(self, address: str, chain_key: str) -> HistoryFetch:
        if self.alchemy_ready(chain_key):
            result = self.alchemy_fetcher(
                address, self.alchemy_depth(), rpc_url=self.alchemy_rpc_url, timeout=self.timeout
            )
            if result.status in (HISTORY_COMPLETE, HISTORY_PAGE_CAP):
                return HistoryFetch(rows=result.rows, source=ALCHEMY_SOURCE, status=result.status)
            rows = self.fetcher(address, self.budget.pages, base_url=self.bases[chain_key])
            # The fallback is marked by its source, and keeps Alchemy's reason
            # so a wallet that was widened the narrow way says why.
            return HistoryFetch(rows=rows, source=BLOCKSCOUT_SOURCE, status=result.status)
        rows = self.fetcher(address, self.budget.pages, base_url=self.bases[chain_key])
        return HistoryFetch(rows=rows, source=BLOCKSCOUT_SOURCE, status=HISTORY_COMPLETE)

    def history_with_source(self, address: str, chain: str = "ethereum") -> WalletHistory:
        if not self.supports(chain):
            return WalletHistory(events=[], source="", status=HISTORY_DISABLED)
        chain_key = chain.lower()
        # Key the cache on the provider that was asked, not the one that
        # answered: a wallet widened through the fallback is still a wallet the
        # Alchemy path has read, and re-reading it would spend the same calls.
        requested = ALCHEMY_SOURCE if self.alchemy_ready(chain_key) else BLOCKSCOUT_SOURCE
        depth = self.alchemy_depth() if requested == ALCHEMY_SOURCE else self.budget.pages
        cached = self.cache.get(address, chain_key, depth, requested)
        if cached is None:
            fetched = self._fetch(address, chain_key)
            self.cache.put(
                address,
                chain_key,
                depth,
                fetched.rows,
                fetched.source,
                fetched.status,
                provider=requested,
            )
            rows, source, status = fetched.rows, fetched.source, fetched.status
        else:
            rows, source, status = cached
        events = [event for event in (to_event(row) for row in rows) if event is not None]
        return WalletHistory(events=events, source=source, status=status)

    def history(self, address: str, chain: str = "ethereum") -> list[DecodedTransferEvent]:
        return self.history_with_source(address, chain).events

    def history_for(self, addresses: list[str], chain: str = "ethereum") -> dict[str, list[DecodedTransferEvent]]:
        return {address.lower(): self.history(address, chain) for address in addresses}
