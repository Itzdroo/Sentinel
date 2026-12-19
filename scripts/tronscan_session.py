"""A requests-like session that answers the TRON client from Tronscan.

TronGrid's unauthenticated budget throttles a depth-two trace into a crawl:
requests come back 429 and the client waits out each suspension, so a run that
needs a few hundred calls takes hours. Tronscan's public API answers the same
questions without that ceiling.

Nothing about the trace changes. This is a transport: the client still asks for
block numbers, token metadata and an address's TRC-20 transfers in a window,
and the ingestion, attribution and conservation code sees exactly what it would
see from TronGrid. Use it only for measurement, and say so when quoting numbers
that came through it.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TRONSCAN = "https://apilist.tronscanapi.com"
PAGE = 50


class TronscanResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


class TronscanSession:
    def __init__(self, cache_dir: Path | None = None, *, pause: float = 0.45) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        # Tronscan allows three requests a second and suspends the query server
        # for over a minute when that is exceeded, so pace well under it.
        self.pause = pause
        self.calls = 0
        self.cache_hits = 0
        self._tokens: dict[str, dict] = {}

    # -- transport ------------------------------------------------------

    def _get(self, path: str) -> dict:
        url = TRONSCAN + path
        key = None
        if self.cache_dir:
            key = self.cache_dir / (hashlib.sha256(url.encode()).hexdigest()[:32] + ".json")
            if key.exists():
                self.cache_hits += 1
                return json.loads(key.read_text())
        request = urllib.request.Request(
            url, headers={"accept": "application/json", "user-agent": "curl/8"}
        )
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=25) as response:
                    payload = json.loads(response.read().decode())
                if isinstance(payload, dict) and payload.get("Error"):
                    raise RuntimeError(str(payload["Error"]))
                self.calls += 1
                time.sleep(self.pause)
                if self.calls % 10 == 0:
                    print(f"tronscan calls={self.calls} {url[-70:]}", flush=True)
                if key:
                    key.write_text(json.dumps(payload))
                return payload
            except urllib.error.HTTPError as error:  # noqa: PERF203
                body = ""
                try:
                    body = error.read().decode()[:200]
                except Exception:  # noqa: BLE001
                    pass
                wait = 80.0 if error.code == 429 else 1.0 * (attempt + 1)
                print(f"tronscan HTTP {error.code}, retry in {wait:.0f}s {body[:80]}", flush=True)
                time.sleep(wait)
            except Exception as error:  # noqa: BLE001
                text = str(error)
                wait = 80.0 if "suspend" in text.lower() or "rate" in text.lower() else 1.0 * (attempt + 1)
                print(f"tronscan retry in {wait:.0f}s: {text[:80]}", flush=True)
                time.sleep(wait)
        raise RuntimeError(f"tronscan request failed: {url}")

    # -- the client's surface -------------------------------------------

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):  # noqa: A002
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        query.update({key: value for key, value in (params or {}).items() if value is not None})
        if url.endswith("/wallet/getnowblock"):
            block = self._get("/api/block/latest")
            return TronscanResponse(
                {"block_header": {"raw_data": {"number": block.get("number"), "timestamp": block.get("timestamp")}}}
            )
        if url.endswith("/wallet/getblockbynum"):
            number = int((json or {}).get("num", 0))
            payload = self._get(f"/api/block?number={number}")
            rows = payload.get("data") or []
            if not rows:
                return TronscanResponse({"block_header": {"raw_data": {}}}, 404)
            return TronscanResponse(
                {"block_header": {"raw_data": {"number": rows[0]["number"], "timestamp": rows[0]["timestamp"]}}}
            )
        if url.endswith("/wallet/triggerconstantcontract"):
            return TronscanResponse(self._constant(json or {}))
        if "/transactions/trc20" in url:
            return TronscanResponse(self._transfers(url, query))
        raise AssertionError(f"unexpected url {url}")

    # -- pieces ---------------------------------------------------------

    def _constant(self, body: dict) -> dict:
        contract = str(body.get("contract_address", ""))
        selector = str(body.get("function_selector", ""))
        token = self._token(contract)
        if selector == "symbol()":
            text = str(token.get("symbol") or "").encode()
            encoded = format(32, "064x") + format(len(text), "064x") + text.hex().ljust(64, "0")
            return {"constant_result": [encoded]}
        if selector == "decimals()":
            return {"constant_result": [format(int(token.get("decimals") or 6), "064x")]}
        if selector == "balanceOf(address)":
            balance = self._balance(str(body.get("parameter", "")), contract)
            if balance is None:
                return {"constant_result": []}
            return {"constant_result": [format(balance, "064x")]}
        return {"constant_result": []}

    def _balance(self, parameter: str, contract: str) -> int | None:
        """Live TRC-20 balance, from Tronscan's account view of the holder."""

        from app.core.addressing import hex20_to_tron_address

        body = parameter.removeprefix("0x")[-40:]
        if len(body) != 40:
            return None
        holder = hex20_to_tron_address("0x" + body)
        payload = self._get(f"/api/account?address={holder}")
        for entry in payload.get("trc20token_balances") or []:
            if str(entry.get("tokenId", "")).lower() == contract.lower():
                try:
                    return int(entry.get("balance") or 0)
                except (TypeError, ValueError):
                    return None
        return 0

    def _token(self, contract: str) -> dict:
        if contract in self._tokens:
            return self._tokens[contract]
        payload = self._get(f"/api/token_trc20?contract={contract}")
        rows = payload.get("trc20_tokens") or payload.get("data") or []
        token = rows[0] if rows else {}
        resolved = {
            "symbol": token.get("symbol") or token.get("abbr") or "USDT",
            "decimals": token.get("decimals") if isinstance(token.get("decimals"), int) else token.get("tokenDecimal", 6),
        }
        self._tokens[contract] = resolved
        return resolved

    def _transfers(self, url: str, query: dict) -> dict:
        parts = urllib.parse.urlparse(url)
        address = parts.path.strip("/").split("/")[2] if "/accounts/" in parts.path else ""
        offset = int(query.get("fingerprint", 0) or 0)
        contract = str(query.get("contract_address") or "")
        min_ts = int(query.get("min_timestamp", 0) or 0)
        max_ts = int(query.get("max_timestamp", 0) or 0)
        path = (
            f"/api/token_trc20/transfers?limit={PAGE}&start={offset}&sort=-timestamp"
            f"&relatedAddress={address}"
        )
        if contract:
            path += f"&contract_address={contract}"
        payload = self._get(path)
        raw = payload.get("token_transfers") or []
        rows = [_row(item) for item in raw]
        rows = [
            row
            for row in rows
            if (not min_ts or row["block_timestamp"] >= min_ts)
            and (not max_ts or row["block_timestamp"] <= max_ts)
        ]
        next_url = None
        if raw and len(raw) == PAGE:
            oldest = min(int(item.get("block_ts", 0)) for item in raw)
            if not min_ts or oldest > min_ts:
                next_url = (
                    f"https://api.trongrid.io/v1/accounts/{address}/transactions/trc20"
                    f"?fingerprint={offset + PAGE}&min_timestamp={min_ts}&max_timestamp={max_ts}"
                    + (f"&contract_address={contract}" if contract else "")
                )
        return {"data": rows, "meta": {"page_size": len(rows), **({"links": {"next": next_url}} if next_url else {})}}


def _row(item: dict) -> dict:
    token = item.get("tokenInfo") or {}
    return {
        "block_timestamp": int(item.get("block_ts", 0)),
        "from": item.get("from_address", ""),
        "to": item.get("to_address", ""),
        "type": item.get("event_type", "Transfer"),
        "value": str(item.get("quant", "0")),
        "transaction_id": item.get("transaction_id", ""),
        "token_info": {
            "address": token.get("tokenId") or item.get("contract_address", ""),
            "decimals": token.get("tokenDecimal", 6),
            "symbol": token.get("tokenAbbr", ""),
            "name": token.get("tokenName", ""),
        },
    }
