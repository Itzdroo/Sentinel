"""TRON (TRC-20) trace client.

The rest of the pipeline - ingestion, the transfer decoder, the graph builder,
the rule engine, the feature builder and the risk layer - was written against
the log-shaped view an EVM node returns: a Transfer topic, indexed from and to,
a value payload, a block number and a log index. This client produces that same
view from TRON's HTTP API, so nothing downstream forks for TRON.

Where the two chains genuinely differ, and what is done about it:

* **Transfers are not logs.** TRON has no ``eth_getLogs``. The address-scoped
  endpoint ``/v1/accounts/{address}/transactions/trc20`` returns decoded TRC-20
  transfers for one account, which is exactly the query the tracer needs, and
  it returns both directions in one call. Rows of type ``Approval`` are dropped.
* **No block number on those rows.** They carry ``block_timestamp`` only. TRON
  timestamps sit on a 3-second slot grid, but the grid drifts: a slot whose
  witness misses its turn is skipped, so the offset at the head is not the
  offset at a height far below it (88 slots, 264 s, at block 88,719,778 on
  2026-12-19). A block range is therefore mapped to timestamps through the
  headers of its two ends, and a row's block number is derived with the offset
  measured at those ends. The head grid survives only as a fallback for
  numbering rows when a header lookup fails.
* **No log index.** Two transfers can share a block, so a stable synthetic
  index is derived from the transfer's own contents. That keeps the pipeline's
  ``(tx_hash, log_index)`` de-duplication working when the same transfer comes
  back from two different account queries.
* **Token metadata** comes from the ``token_info`` block on the transfer rows,
  with a TRC-20 ``symbol()`` / ``decimals()`` constant call as the fallback for
  transactions looked up directly by hash.
"""

from __future__ import annotations

import logging
import math
import random
import time
import zlib
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import requests

from app.core.addressing import TRON_CODEC, hex20_to_tron_address, tron_address_to_hex20
from app.core.config import Settings
from app.core.exceptions import RpcConnectionError, RpcQueryError
from app.models.schemas import TokenMetadata
from app.services.backoff import CallsPerSecondLimiter, CreditsPerSecondLimiter, is_retryable_message
from app.services.web3_client import TRANSFER_TOPIC, normalize_hex


logger = logging.getLogger(__name__)

SLOT_MS = 3_000
TRC20_TRANSFER_TYPE = "Transfer"

# TronGrid bills every call in credits and rate-limits on credits per second, so
# the budget has to be spent in credits. Costs are from TronGrid's published
# credit table: a TRC-20 transfer lookup is 200, and anything unlisted is 80.
TRC20_LOOKUP_CREDITS = 200
DEFAULT_CALL_CREDITS = 80


_CREDITS_SPENT: ContextVar[int] = ContextVar("tron_credits_spent", default=0)


def reset_credits_spent() -> None:
    """Start a fresh per-analysis credit tally for this context."""

    _CREDITS_SPENT.set(0)


def credits_spent() -> int:
    """Credits this analysis has asked TronGrid for, counted as they are spent."""

    return _CREDITS_SPENT.get()
RATE_LIMIT_ATTEMPTS = 5
MAX_RETRY_DELAY_SECONDS = 30.0


@dataclass(frozen=True)
class Truncation:
    """A transfer list that was cut short, and what the cut left out.

    ``reason`` says which limit bit. ``value_cap`` means the wallet had more
    transfers than the per-address cap and the smallest were dropped, so the
    totals are short by ``dropped_value``. ``page_budget`` means the page budget
    ran out with more pages still on the server, so ``dropped_rows`` is unknown
    and only the fact of the cut is recorded.
    """

    address: str
    reason: str
    total_rows: int
    kept_rows: int
    dropped_rows: int
    dropped_value: float | None
    largest_dropped_value: float | None
    token_symbol: str | None


@dataclass(frozen=True)
class BalancePoint:
    """A token balance for one address at one block."""

    block_number: int
    balance: float
    method: str
    complete: bool
    note: str


class TronClient:
    """TRC-20 transfers for one address, exposed as EVM-shaped transfer logs."""

    address_codec = TRON_CODEC

    def __init__(
        self,
        settings: Settings,
        api_url: str | None = None,
        api_key: str | None = None,
        session: Any | None = None,
    ) -> None:
        self.settings = settings
        self.api_url = (api_url or settings.tron_api_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.tron_api_key
        self._session = session or requests.Session()
        self._limiter = CallsPerSecondLimiter(settings.tron_calls_per_second)
        self._credits = CreditsPerSecondLimiter(settings.tron_credits_per_second)
        self._timestamp_cache: dict[int, int] = {}
        self._block_ms_cache: dict[int, int] = {}
        self._token_cache: dict[str, TokenMetadata] = {}
        self._slot_offset: int | None = None
        self._grid_checked = False
        self.warnings: list[str] = []
        self.truncations: list[Truncation] = []

    # -- capability surface shared with EthereumClient -------------------

    @property
    def max_block_range(self) -> int:
        return self.settings.tron_max_block_range

    @property
    def max_trace_addresses(self) -> int:
        return self.settings.tron_max_trace_addresses

    def normalize_address(self, address: str) -> str:
        return self.address_codec.normalize(address)

    # Ingestion and the watchlist were written against the EVM client's name.
    checksum_address = normalize_address

    @staticmethod
    def log_tx_hash(log: dict[str, Any]) -> str:
        return normalize_hex(log.get("transactionHash", "0x"))

    def ensure_connected(self) -> None:
        try:
            self._head_block()
        except RpcQueryError as exc:
            raise RpcConnectionError(
                "Could not reach the TRON API",
                details={"api_url": self.api_url, "error": exc.message},
            ) from exc

    def resolve_block_range(self, from_block: int, to_block: int | str) -> tuple[int, int]:
        if to_block == "latest":
            end_block = int(self._head_block()["number"])
        else:
            end_block = int(to_block)
        if end_block < from_block:
            raise RpcQueryError(
                "to_block must be greater than or equal to from_block",
                details={"from_block": from_block, "to_block": end_block},
            )
        return from_block, end_block

    def get_transfer_logs_for_participant(self, participant_address: str, from_block: int, to_block: int) -> list[dict[str, Any]]:
        address = self.normalize_address(participant_address)
        logs = self._transfers_in_window(address, from_block, to_block)
        return sorted(logs, key=lambda item: (int(item["blockNumber"]), int(item["logIndex"])))

    def get_transfer_logs_for_contract(self, contract_address: str, from_block: int, to_block: int) -> list[dict[str, Any]]:
        """TRON traces start from a wallet.

        On EVM this query picks up transfers of a token contract used as the
        trace root. On TRON the address-scoped endpoint would return every
        transfer of that contract on the chain for the window, which is not
        what an investigator wants and is not bounded by anything sensible, so
        a token contract as the root simply contributes no transfers here. The
        caller warns when a trace finds nothing at all.
        """

        logger.info("tron_contract_root_skipped", extra={"address": contract_address})
        return []

    def get_transfer_logs_for_transaction(self, tx_hash: str) -> list[dict[str, Any]]:
        txid = str(tx_hash).lower().removeprefix("0x")
        info = self._request("post", "/wallet/gettransactioninfobyid", body={"value": txid})
        if not info:
            raise RpcQueryError("TRON transaction not found", details={"tx_hash": txid})
        block_number = int(info.get("blockNumber", 0))
        block_timestamp_ms = int(info.get("blockTimeStamp", 0))
        logs: list[dict[str, Any]] = []
        for position, entry in enumerate(info.get("log") or []):
            topics = [normalize_hex(topic) for topic in entry.get("topics", [])]
            if not topics or topics[0].lower() != TRANSFER_TOPIC or len(topics) < 3:
                continue
            raw_address = str(entry.get("address", ""))
            contract = self._contract_display(raw_address)
            logs.append(
                {
                    "address": contract,
                    "topics": topics,
                    "data": normalize_hex(entry.get("data", "0x")),
                    "transactionHash": "0x" + txid,
                    "blockNumber": block_number,
                    "logIndex": position,
                }
            )
            self._remember_timestamp(block_number, block_timestamp_ms)
        return logs

    def get_block_timestamp(self, block_number: int) -> int:
        if block_number in self._timestamp_cache:
            return self._timestamp_cache[block_number]
        block = self._block_by_number(block_number)
        timestamp = int(block.get("timestamp", 0)) // 1000
        self._timestamp_cache[block_number] = timestamp
        return timestamp

    def get_token_metadata(self, contract_address: str) -> TokenMetadata:
        address = self._contract_display(contract_address)
        cached = self._token_cache.get(address.lower())
        if cached is not None:
            return cached
        symbol = self._read_string(address, "symbol()") or f"TKN-{address[-6:]}"
        decimals = self._read_uint(address, "decimals()")
        metadata = TokenMetadata(
            contract_address=address,
            symbol=symbol[:32],
            decimals=decimals if decimals is not None and 0 <= decimals <= 255 else 18,
        )
        self._token_cache[address.lower()] = metadata
        return metadata

    # -- block grid ------------------------------------------------------

    def block_from_timestamp(self, timestamp_ms: int) -> int:
        """Block number for a TRON block timestamp.

        TRON timestamps are multiples of 3 seconds and the head block fixes the
        offset between a slot and its block number. The first derived block is
        checked against the chain; if the grid does not hold, this falls back to
        a search rather than returning a number that might be wrong.
        """

        offset = self._slot_offset_for()
        if offset is not None and timestamp_ms % SLOT_MS == 0:
            return timestamp_ms // SLOT_MS - offset
        return self._search_block_for_timestamp(timestamp_ms)

    def timestamp_for_block(self, block_number: int) -> int:
        """Milliseconds for a block, read from that block's own header.

        The slot grid is anchored at the head block, and it drifts: TRON skips
        a slot whenever the scheduled witness misses its turn, so the offset at
        a height well below the head is not the offset at the head. On mainnet
        on 2026-12-19 the offset at block 88,719,778 was 88 slots (264 s) away
        from the head's, and the spot-check a thousand blocks back agreed with
        the head. Mapping a block through the head grid therefore asked TronGrid
        for a window minutes away from the one requested, and a narrow window
        came back empty with the transfer it wanted sitting inside it.

        The block header is the source of truth here; the grid stays only as a
        fallback for when the header lookup itself fails.
        """

        cached = self._block_ms_cache.get(block_number)
        if cached is not None:
            return cached
        try:
            timestamp = int(self._block_by_number(block_number).get("timestamp", 0))
        except RpcQueryError as exc:
            # A throttle is not a reason to fall back to a grid we know drifts;
            # it has to reach the caller so the trace fails loudly.
            if _is_rate_limited(exc):
                raise
            timestamp = 0
        if timestamp > 0:
            self._block_ms_cache[block_number] = timestamp
            return timestamp
        offset = self._slot_offset_for()
        if offset is None:
            raise RpcQueryError("TRON block lookup failed", details={"block": block_number})
        return (block_number + offset) * SLOT_MS

    def _slot_offset_for(self) -> int | None:
        if self._grid_checked:
            return self._slot_offset
        self._grid_checked = True
        head = self._head_block()
        timestamp = int(head.get("timestamp", 0))
        if timestamp % SLOT_MS != 0:
            logger.warning("tron_slot_grid_unavailable", extra={"head_timestamp": timestamp})
            return None
        offset = timestamp // SLOT_MS - int(head["number"])
        # Spot-check the grid on the block a thousand slots back before trusting it.
        probe = max(0, int(head["number"]) - 1_000)
        try:
            block = self._block_by_number(probe)
            if int(block.get("timestamp", 0)) != (probe + offset) * SLOT_MS:
                logger.warning("tron_slot_grid_mismatch", extra={"probe_block": probe})
                return None
        except RpcQueryError:
            return None
        self._slot_offset = offset
        return offset

    def _search_block_for_timestamp(self, timestamp_ms: int) -> int:
        low, high = 0, int(self._head_block()["number"])
        best = low
        while low <= high:
            middle = (low + high) // 2
            candidate = int(self._block_by_number(middle).get("timestamp", 0))
            if candidate <= timestamp_ms:
                best = middle
                low = middle + 1
            else:
                high = middle - 1
        return best

    # -- transfers -------------------------------------------------------

    def _transfers_in_window(self, address: str, from_block: int, to_block: int) -> list[dict[str, Any]]:
        min_timestamp = self.timestamp_for_block(from_block)
        max_timestamp = self.timestamp_for_block(to_block)
        rows = self._fetch_trc20(address, min_timestamp, max_timestamp)
        offsets = self._window_offsets(from_block, min_timestamp, to_block, max_timestamp)
        logs: list[dict[str, Any]] = []
        for row in rows:
            timestamp = int(row["block_timestamp"])
            # TronGrid filters on the timestamps that were asked for; this is
            # repeated so a server that ignores one of the bounds cannot slip a
            # transfer from outside the window into the trace. The bounds are
            # the block headers' own timestamps, so a transfer in the window
            # cannot be dropped by a grid that has drifted.
            if timestamp < min_timestamp or timestamp > max_timestamp:
                continue
            block_number = self._block_in_window(timestamp, min_timestamp, max_timestamp, offsets)
            log = self._row_to_log(row, block_number)
            if log is not None:
                logs.append(log)
        return logs

    @staticmethod
    def _window_offsets(
        from_block: int, min_timestamp: int, to_block: int, max_timestamp: int
    ) -> tuple[int | None, int | None]:
        """Slot offset measured at each end of the window, when both sit on the grid."""

        if min_timestamp % SLOT_MS or max_timestamp % SLOT_MS:
            return None, None
        return min_timestamp // SLOT_MS - from_block, max_timestamp // SLOT_MS - to_block

    def _block_in_window(
        self,
        timestamp: int,
        min_timestamp: int,
        max_timestamp: int,
        offsets: tuple[int | None, int | None],
    ) -> int:
        """Block number for a transfer timestamp, anchored on the window's own ends.

        Transfers carry a timestamp, not a block number. Anchoring the offset at
        the window's start keeps that exact there; interpolating between the two
        ends follows the drift across the window, so a transfer near the far end
        is not numbered with the offset the chain had hours earlier.
        """

        offset_from, offset_to = offsets
        if offset_from is None or offset_to is None:
            return self.block_from_timestamp(timestamp)
        if max_timestamp <= min_timestamp:
            return int(round(timestamp / SLOT_MS)) - offset_from
        drift = (offset_to - offset_from) * (timestamp - min_timestamp) / (max_timestamp - min_timestamp)
        return int(round(timestamp / SLOT_MS - offset_from - drift))

    def take_warnings(self) -> list[str]:
        """Warnings collected during a trace, handed to the caller once."""

        collected, self.warnings = self.warnings, []
        return collected

    def take_truncations(self) -> list[Truncation]:
        """Structured truncation records, handed to the caller once."""

        collected, self.truncations = self.truncations, []
        return collected

    # -- balances ---------------------------------------------------------

    def head_block_number(self) -> int:
        return int(self._head_block()["number"])

    def token_balance(self, address: str, contract_address: str) -> float | None:
        """Live TRC-20 balance, from a ``balanceOf`` constant call."""

        holder = self.normalize_address(address)
        contract = self._contract_display(contract_address)
        metadata = self.get_token_metadata(contract)
        raw = self._read_uint(contract, "balanceOf(address)", parameter=self._address_argument(holder))
        if raw is None:
            return None
        return raw / (10**metadata.decimals)

    def balance_at_block(self, address: str, contract_address: str, block_number: int) -> BalancePoint | None:
        """Token balance for ``address`` at ``block_number``.

        TRON's public HTTP API has no historical state read, so a balance in the
        past cannot be asked for directly. It is derived instead: the live
        balance, adjusted by every transfer in ``(block_number, head]``. That is
        exact when the transfer list for the range is complete, and it is
        flagged as incomplete when the list was truncated.

        This is the number that makes conservation computable. Without it a
        wallet whose balance predates the window looks like it created money,
        because its outflow has no matching visible inflow.
        """

        holder = self.normalize_address(address)
        contract = self._contract_display(contract_address)
        live = self.token_balance(holder, contract)
        if live is None:
            return None
        head = self.head_block_number()
        if block_number >= head:
            return BalancePoint(
                block_number=head,
                balance=live,
                method="live",
                complete=True,
                note="Read live at the head block.",
            )
        net, complete = self._net_flow(holder, contract, block_number, head)
        note = (
            "Live balance less every transfer since that block; TRON's public API has no historical state read."
            if complete
            else "Live balance less the transfers since that block, but that list was truncated, so the balance is approximate."
        )
        return BalancePoint(
            block_number=block_number,
            balance=live - net,
            method="derived_from_live",
            complete=complete,
            note=note,
        )

    def _net_flow(self, address: str, contract: str, from_block: int, to_block: int) -> tuple[float, bool]:
        """Net token flow into ``address`` over a block range, in token units."""

        before = len(self.truncations)
        rows = self._fetch_trc20(address, self.timestamp_for_block(from_block), self.timestamp_for_block(to_block))
        complete = len(self.truncations) == before
        metadata = self.get_token_metadata(contract)
        net = 0
        for row in rows:
            token = row.get("token_info") or {}
            if str(token.get("address", "")).lower() != contract.lower():
                continue
            try:
                value = int(row.get("value") or 0)
            except (TypeError, ValueError):
                continue
            if str(row.get("to", "")) == address:
                net += value
            elif str(row.get("from", "")) == address:
                net -= value
        return net / (10**metadata.decimals), complete

    def _fetch_trc20(self, address: str, min_timestamp: int, max_timestamp: int) -> list[dict[str, Any]]:
        """One address's TRC-20 transfers in a time window.

        Every page is read first, and only then is the list cut down to the
        per-address cap, largest transfers first. The earlier version stopped
        paging at the cap in time order, which on a busy hub returned the first
        few minutes of a day-long window and silently dropped the biggest exit
        in the case. A cut is now recorded as a ``Truncation`` and surfaced as a
        warning, so a partial list is never mistaken for a complete one.
        """

        limit = min(int(self.settings.tron_page_limit), 200)
        cap = max(1, min(int(self.settings.tron_max_rows_per_address), int(self.settings.max_total_logs)))
        page_budget = max(1, int(self.settings.tron_max_pages_per_address))
        params: dict[str, Any] = {
            "limit": limit,
            "only_confirmed": "true",
            "min_timestamp": min_timestamp,
            "max_timestamp": max_timestamp,
            "order_by": "block_timestamp,asc",
        }
        if self.settings.tron_contract_filter:
            params["contract_address"] = self.settings.tron_contract_filter
        rows: list[dict[str, Any]] = []
        url: str | None = f"{self.api_url}/v1/accounts/{address}/transactions/trc20"
        pages_read = 0
        while url is not None and pages_read < page_budget:
            payload = self._request("get", url, params=params)
            pages_read += 1
            rows.extend(row for row in payload.get("data") or [] if row.get("type") == TRC20_TRANSFER_TYPE)
            url = ((payload.get("meta") or {}).get("links") or {}).get("next")
            params = {}
        if url is not None:
            self._record_truncation(address, rows, len(rows), "page_budget")
        if len(rows) > cap:
            kept = _largest_by_value(rows, cap)
            self._record_truncation(address, rows, len(kept), "value_cap", kept)
            rows = kept
        return sorted(rows, key=lambda row: (int(row.get("block_timestamp", 0)), str(row.get("transaction_id", ""))))

    def _record_truncation(
        self,
        address: str,
        rows: list[dict[str, Any]],
        kept_rows: int,
        reason: str,
        kept: list[dict[str, Any]] | None = None,
    ) -> None:
        decimals, symbol = self._row_decimals(rows)
        scale = 10**decimals
        if kept is None:
            record = Truncation(address, reason, len(rows), kept_rows, 0, None, None, symbol)
            self.truncations.append(record)
            self.warnings.append(
                f"{address}: stopped reading TRC-20 transfers after {int(self.settings.tron_max_pages_per_address)} "
                "pages and the server had more, so this wallet's transfer list is incomplete. "
                "Narrow the From/To blocks to read the rest."
            )
            return
        kept_keys = {_row_key(row) for row in kept}
        dropped = [row for row in rows if _row_key(row) not in kept_keys]
        dropped_value = sum(_row_value(row) for row in dropped) / scale
        largest = max(dropped, key=_row_value, default=None)
        largest_value = _row_value(largest) / scale if largest is not None else None
        self.truncations.append(
            Truncation(
                address=address,
                reason=reason,
                total_rows=len(rows),
                kept_rows=kept_rows,
                dropped_rows=len(dropped),
                dropped_value=dropped_value,
                largest_dropped_value=largest_value,
                token_symbol=symbol,
            )
        )
        self.warnings.append(
            f"{address}: {len(rows)} TRC-20 transfers in the window, kept the largest {kept_rows} and dropped "
            f"{len(dropped)} ({dropped_value:,.2f} {symbol or 'tokens'}, largest dropped "
            f"{(largest_value or 0):,.2f}). Totals for this wallet are partial."
        )

    @staticmethod
    def _row_decimals(rows: list[dict[str, Any]]) -> tuple[int, str | None]:
        for row in rows:
            token = row.get("token_info") or {}
            decimals = token.get("decimals")
            if isinstance(decimals, int) and 0 <= decimals <= 255:
                return decimals, str(token.get("symbol") or "") or None
        return 6, None

    def _row_to_log(self, row: dict[str, Any], block_number: int) -> dict[str, Any] | None:
        token = row.get("token_info") or {}
        contract = token.get("address")
        if not contract:
            return None
        sender = str(row.get("from", ""))
        recipient = str(row.get("to", ""))
        try:
            value = int(row.get("value") or 0)
            topics = [
                TRANSFER_TOPIC,
                self.address_codec.to_topic(sender),
                self.address_codec.to_topic(recipient),
            ]
        except (ValueError, TypeError, KeyError):  # malformed row: skip rather than fail the trace
            logger.warning("tron_transfer_row_skipped", extra={"tx": row.get("transaction_id")})
            return None
        self._remember_token(contract, token)
        self._remember_timestamp(block_number, int(row.get("block_timestamp", 0)))
        return {
            "address": contract,
            "topics": topics,
            "data": "0x" + format(value, "064x"),
            "transactionHash": "0x" + str(row.get("transaction_id", "")),
            "blockNumber": block_number,
            "logIndex": stable_log_index(row.get("transaction_id", ""), sender, recipient, value),
        }

    def _remember_token(self, contract: str, token: dict[str, Any]) -> None:
        key = str(contract).lower()
        if key in self._token_cache:
            return
        decimals = token.get("decimals")
        self._token_cache[key] = TokenMetadata(
            contract_address=str(contract),
            symbol=str(token.get("symbol") or f"TKN-{str(contract)[-6:]}")[:32],
            decimals=int(decimals) if isinstance(decimals, int) and 0 <= decimals <= 255 else 18,
        )

    def _remember_timestamp(self, block_number: int, timestamp_ms: int) -> None:
        if block_number and timestamp_ms:
            self._timestamp_cache.setdefault(block_number, timestamp_ms // 1000)

    def _contract_display(self, raw_address: str) -> str:
        """Token contracts come back as base58 from one endpoint and hex41 from another."""

        text = str(raw_address)
        if text.startswith("41") and len(text) == 42:
            return hex20_to_tron_address("0x" + text[2:])
        if text.startswith("T"):
            return text
        if text.startswith("0x") and len(text) == 42:
            return hex20_to_tron_address(text)
        return text

    # -- TRC-20 constant calls -------------------------------------------

    def _read_string(self, contract: str, selector: str) -> str | None:
        result = self._constant_call(contract, selector)
        if not result:
            return None
        raw = bytes.fromhex(result)
        if len(raw) >= 64:
            offset = int.from_bytes(raw[:32], "big")
            if offset + 32 <= len(raw):
                length = int.from_bytes(raw[offset : offset + 32], "big")
                text = raw[offset + 32 : offset + 32 + length]
                return text.decode("utf-8", errors="ignore").strip("\x00") or None
        return raw.rstrip(b"\x00").decode("utf-8", errors="ignore") or None

    def _read_uint(self, contract: str, selector: str, parameter: str = "") -> int | None:
        result = self._constant_call(contract, selector, parameter=parameter)
        if not result:
            return None
        try:
            return int(result[:64], 16)
        except ValueError:
            return None

    def _address_argument(self, address: str) -> str:
        """A TRON address as the 32-byte argument a constant call expects."""

        return tron_address_to_hex20(self.normalize_address(address)).removeprefix("0x").rjust(64, "0")

    def _constant_call(self, contract: str, selector: str, parameter: str = "") -> str | None:
        try:
            body = {
                "owner_address": contract,
                "contract_address": contract,
                "function_selector": selector,
                "parameter": parameter,
                "visible": True,
            }
            payload = self._request("post", "/wallet/triggerconstantcontract", body=body)
        except RpcQueryError:
            return None
        result = payload.get("constant_result") or []
        return str(result[0]) if result else None

    # -- transport -------------------------------------------------------

    def _head_block(self) -> dict[str, Any]:
        payload = self._request("get", "/wallet/getnowblock")
        raw = (payload.get("block_header") or {}).get("raw_data") or {}
        if "number" not in raw:
            raise RpcQueryError("TRON head block response was not usable", details={"api_url": self.api_url})
        return raw

    def _block_by_number(self, block_number: int) -> dict[str, Any]:
        payload = self._request("post", "/wallet/getblockbynum", body={"num": int(block_number)})
        raw = (payload.get("block_header") or {}).get("raw_data") or {}
        if "timestamp" not in raw:
            raise RpcQueryError(
                "TRON block lookup failed",
                details={"block": block_number},
            )
        return raw

    def _request(self, method: str, path: str, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = path if path.startswith("http") else f"{self.api_url}{path}"
        attempts = 3
        last_error: RpcQueryError | None = None
        attempt = 0
        while attempt < attempts:
            # Spend the credit budget, not just a call slot: TronGrid throttles on
            # credits per second, and a 200-credit transfer lookup costs more than
            # two of the 80-credit block reads it counts the same as.
            self._limiter.wait()
            cost = self._credit_cost(path)
            self._credits.wait(cost)
            _CREDITS_SPENT.set(_CREDITS_SPENT.get() + cost)
            try:
                return self._send(method, url, params, body)
            except RpcQueryError as exc:
                last_error = exc
                attempt += 1
                if not is_retryable_message(exc.message) or attempt >= attempts:
                    raise
                if _is_rate_limited(exc):
                    # A throttled trace is worth waiting out: give it more
                    # attempts than a transport blip, and never retry into the
                    # same second, which is what a zero-length wait did.
                    attempts = max(attempts, RATE_LIMIT_ATTEMPTS)
                    delay = _rate_limit_delay(exc, attempt)
                else:
                    delay = 1.0 * attempt
                time.sleep(delay)
            except Exception as exc:
                last_error = RpcQueryError(
                    "TRON API call failed",
                    details={"path": path, "error": str(exc)},
                )
                attempt += 1
                if attempt >= attempts:
                    logger.error(
                        "tron_call_failed",
                        extra={"event_name": "rpc_failure", "action": path, "error_type": type(exc).__name__},
                    )
                    raise last_error from exc
                time.sleep(1.0 * attempt)
        raise last_error or RpcQueryError("TRON API call failed", details={"path": path})

    @staticmethod
    def _credit_cost(path: str) -> int:
        """Credits TronGrid charges for a call, from its published cost table."""

        if "/transactions/trc20" in path:
            return TRC20_LOOKUP_CREDITS
        return DEFAULT_CALL_CREDITS

    def _send(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        body: dict[str, Any] | None,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json", "User-Agent": "cupel/1.0"}
        if self.api_key:
            headers["TRON-PRO-API-KEY"] = self.api_key
        response = self._session.request(
            method.upper(),
            url,
            params=params,
            json=body,
            headers=headers,
            timeout=self.settings.rpc_timeout_seconds,
        )
        if response.status_code == 429:
            raise RpcQueryError(
                "TRON API rate limit exceeded",
                details={"status": 429, "retry_after": _retry_after(response)},
            )
        if response.status_code >= 400:
            raise RpcQueryError(
                "TRON API returned an error",
                details={"status": response.status_code, "url": url},
            )
        payload = response.json()
        if isinstance(payload, dict):
            # TronGrid can also answer 200 with the throttle in the body, either
            # as {"Error": ...} or {"success": false, "error": ..., "statusCode":
            # 429}. Reading that as data turns a throttled trace into an empty
            # one with no warning, which is worse than failing.
            error = str(payload.get("Error") or payload.get("error") or "")
            status_code = payload.get("statusCode")
            if payload.get("success") is False or error:
                if _is_rate_limit_text(error) or status_code == 429:
                    raise RpcQueryError(
                        "TRON API rate limit exceeded",
                        details={"error": error[:200], "status": status_code},
                    )
                raise RpcQueryError(
                    "TRON API returned an error",
                    details={"error": error[:200] or "unsuccessful response"},
                )
        return payload



def _is_rate_limit_text(text: str) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in ("rate", "credit", "suspend", "frequency", "too many"))


def _retry_after(response: Any) -> float | None:
    """Seconds from a Retry-After header, when the response carries one."""

    headers = getattr(response, "headers", None)
    if not headers:
        return None
    try:
        value = headers.get("Retry-After") or headers.get("retry-after")
    except AttributeError:
        return None
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_rate_limited(exc: RpcQueryError) -> bool:
    if "rate limit" in exc.message.lower():
        return True
    details = exc.details or {}
    return details.get("status") == 429 or details.get("statusCode") == 429


def _rate_limit_delay(exc: RpcQueryError, attempt: int) -> float:
    """How long to wait before retrying a throttled call.

    TronGrid asks for Retry-After to be honoured and otherwise for exponential
    backoff with jitter; its own "suspended for N seconds" message is used when
    present. The old code waited zero seconds when neither was there, so three
    retries landed inside the same throttled second and the trace failed.
    """

    details = exc.details or {}
    retry_after = details.get("retry_after")
    if isinstance(retry_after, (int, float)) and retry_after > 0:
        return min(MAX_RETRY_DELAY_SECONDS, float(retry_after))
    suspended = _suspension_seconds(details)
    if suspended:
        return min(MAX_RETRY_DELAY_SECONDS, suspended)
    return min(MAX_RETRY_DELAY_SECONDS, 1.0 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.5)


def _suspension_seconds(details: dict[str, Any] | None) -> float:
    """How long TronGrid said it suspended the query server, within reason."""

    text = str((details or {}).get("error", ""))
    marker = "suspended for "
    if marker in text:
        try:
            seconds = float(text.split(marker, 1)[1].split("s", 1)[0].strip())
            return max(1.0, min(10.0, seconds + 0.5))
        except (IndexError, ValueError):
            pass
    return 6.0


def _row_value(row: dict[str, Any] | None) -> int:
    if not row:
        return 0
    try:
        return int(row.get("value") or 0)
    except (TypeError, ValueError):
        return 0


def _row_key(row: dict[str, Any]) -> tuple[str, str, str, int]:
    return (
        str(row.get("transaction_id", "")),
        str(row.get("from", "")),
        str(row.get("to", "")),
        _row_value(row),
    )


def _largest_by_value(rows: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
    """The ``cap`` largest transfers, so a big exit is never the one dropped."""

    ordered = sorted(
        rows,
        key=lambda row: (_row_value(row), int(row.get("block_timestamp", 0))),
        reverse=True,
    )
    return ordered[:cap]


def stable_log_index(tx_hash: str, sender: str, recipient: str, value: int) -> int:
    """A repeatable index for a transfer inside its transaction.

    TRON's account endpoint does not return an event index, and the same
    transfer comes back from both participants' queries, so the index has to be
    derived from the transfer itself for de-duplication to line up.
    """

    key = f"{tx_hash}|{sender}|{recipient}|{value}".encode()
    return zlib.crc32(key) & 0x7FFFFFFF
