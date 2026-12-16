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
  timestamps sit on a fixed 3-second slot grid, so the block number is
  ``timestamp_ms / 3000 - offset`` with the offset read from the head block at
  run time. The grid is checked against ``getblockbynum`` on first use; if it
  ever fails to hold, the client falls back to a binary search over blocks
  instead of guessing.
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
import time
import zlib
from collections.abc import Iterable
from typing import Any

import requests

from app.core.addressing import TRON_CODEC, hex20_to_tron_address, tron_address_to_hex20
from app.core.config import Settings
from app.core.exceptions import RpcConnectionError, RpcQueryError
from app.models.schemas import TokenMetadata
from app.services.backoff import CallsPerSecondLimiter, is_retryable_message
from app.services.web3_client import TRANSFER_TOPIC, normalize_hex


logger = logging.getLogger(__name__)

SLOT_MS = 3_000
TRC20_TRANSFER_TYPE = "Transfer"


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
        self._timestamp_cache: dict[int, int] = {}
        self._token_cache: dict[str, TokenMetadata] = {}
        self._slot_offset: int | None = None
        self._grid_checked = False
        self.warnings: list[str] = []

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
        """Milliseconds for a block, using the grid when it holds."""

        offset = self._slot_offset_for()
        if offset is not None:
            return (block_number + offset) * SLOT_MS
        return int(self._block_by_number(block_number).get("timestamp", 0))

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
        logs: list[dict[str, Any]] = []
        for row in rows:
            block_number = self.block_from_timestamp(int(row["block_timestamp"]))
            if block_number < from_block or block_number > to_block:
                continue
            log = self._row_to_log(row, block_number)
            if log is not None:
                logs.append(log)
        return logs

    def take_warnings(self) -> list[str]:
        """Warnings collected during a trace, handed to the caller once."""

        collected, self.warnings = self.warnings, []
        return collected

    def _fetch_trc20(self, address: str, min_timestamp: int, max_timestamp: int) -> list[dict[str, Any]]:
        """One address's TRC-20 transfers in a time window.

        Bounded on purpose: one busy address in a wide TRON window can have tens
        of thousands of transfers, and the demo has to stay usable on a small
        instance. When the cap bites, the trace says so instead of pretending it
        saw everything.
        """

        limit = min(int(self.settings.tron_page_limit), 200)
        cap = min(int(self.settings.tron_max_rows_per_address), int(self.settings.max_total_logs))
        max_pages = max(1, math.ceil(cap / limit))
        params: dict[str, Any] = {
            "limit": limit,
            "only_confirmed": "true",
            "min_timestamp": min_timestamp,
            "max_timestamp": max_timestamp,
            "order_by": "block_timestamp,asc",
        }
        rows: list[dict[str, Any]] = []
        url: str | None = f"{self.api_url}/v1/accounts/{address}/transactions/trc20"
        truncated = False
        for _ in range(max_pages):
            if url is None:
                break
            payload = self._request("get", url, params=params)
            page = [row for row in payload.get("data") or [] if row.get("type") == TRC20_TRANSFER_TYPE]
            rows.extend(page)
            url = ((payload.get("meta") or {}).get("links") or {}).get("next")
            params = {}
            if url is None:
                break
            if len(rows) >= cap:
                truncated = True
                break
        if truncated or len(rows) > cap:
            self.warnings.append(
                f"{address}: TRC-20 transfer list truncated at {cap} transfers for this block window. "
                "Narrow the From/To blocks to trace the rest."
            )
        return rows[:cap]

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

    def _read_uint(self, contract: str, selector: str) -> int | None:
        result = self._constant_call(contract, selector)
        if not result:
            return None
        try:
            return int(result[:64], 16)
        except ValueError:
            return None

    def _constant_call(self, contract: str, selector: str) -> str | None:
        try:
            body = {
                "owner_address": contract,
                "contract_address": contract,
                "function_selector": selector,
                "parameter": "",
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
        for attempt in range(attempts):
            self._limiter.wait()
            try:
                return self._send(method, url, params, body)
            except RpcQueryError as exc:
                last_error = exc
                if not is_retryable_message(exc.message) or attempt == attempts - 1:
                    raise
                # TronGrid suspends the query server for a few seconds when the
                # unauthenticated credit budget is exceeded, so wait that out
                # rather than walking an exponential ladder into it.
                if "rate limit" in exc.message.lower():
                    time.sleep(_suspension_seconds(exc.details) )
                else:
                    time.sleep(1.0 * (attempt + 1))
            except Exception as exc:
                last_error = RpcQueryError(
                    "TRON API call failed",
                    details={"path": path, "error": str(exc)},
                )
                if attempt == attempts - 1:
                    logger.error(
                        "tron_call_failed",
                        extra={"event_name": "rpc_failure", "action": path, "error_type": type(exc).__name__},
                    )
                    raise last_error from exc
                time.sleep(1.0 * (attempt + 1))
        raise last_error or RpcQueryError("TRON API call failed", details={"path": path})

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
            raise RpcQueryError("TRON API rate limit exceeded", details={"status": 429})
        if response.status_code >= 400:
            raise RpcQueryError(
                "TRON API returned an error",
                details={"status": response.status_code, "url": url},
            )
        payload = response.json()
        if isinstance(payload, dict) and payload.get("Error"):
            error = str(payload["Error"])
            if "rate" in error.lower() or "credit" in error.lower() or "suspend" in error.lower():
                raise RpcQueryError("TRON API rate limit exceeded", details={"error": error[:200]})
            raise RpcQueryError("TRON API returned an error", details={"error": error[:200]})
        return payload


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


def stable_log_index(tx_hash: str, sender: str, recipient: str, value: int) -> int:
    """A repeatable index for a transfer inside its transaction.

    TRON's account endpoint does not return an event index, and the same
    transfer comes back from both participants' queries, so the index has to be
    derived from the transfer itself for de-duplication to line up.
    """

    key = f"{tx_hash}|{sender}|{recipient}|{value}".encode()
    return zlib.crc32(key) & 0x7FFFFFFF
