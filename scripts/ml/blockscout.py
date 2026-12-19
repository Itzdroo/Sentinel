"""Blockscout client for the ML pipeline.

Every response is cached on disk so a dataset rebuild is a local operation:
re-running the pipeline re-reads the cache, and only ``--refresh`` goes back to
the network. The public Blockscout API needs no key, so the pipeline stays
reproducible for anyone who clones the repo.
"""

from __future__ import annotations

import hashlib
import random
import json
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://eth.blockscout.com/api/v2"
USER_AGENT = "cupel-ml-pipeline/0.2 (+https://github.com/Itzdroo/cupel)"


class BlockscoutError(RuntimeError):
    pass


class BlockscoutClient:
    def __init__(self, cache_dir: Path, *, pause: float = 0.3, timeout: float = 25.0, retries: int = 4) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.pause = pause
        self.timeout = timeout
        self.retries = retries
        self.requests = 0
        self.cache_hits = 0
        self._last_request = 0.0

    # -- transport ---------------------------------------------------------
    def _get(self, path: str, params: dict | None = None) -> dict:
        key = hashlib.sha256((path + json.dumps(params or {}, sort_keys=True)).encode()).hexdigest()[:32]
        cached = self.cache_dir / f"{key}.json"
        if cached.exists():
            self.cache_hits += 1
            return json.loads(cached.read_text())

        url = f"{BASE}{path}"
        if params:
            from urllib.parse import urlencode

            url = f"{url}?{urlencode(params)}"

        last_error: Exception | None = None
        for attempt in range(self.retries):
            gap = time.monotonic() - self._last_request
            if gap < self.pause:
                time.sleep(self.pause - gap)
            request = urllib.request.Request(url, headers={"accept": "application/json", "user-agent": USER_AGENT})
            self._last_request = time.monotonic()
            self.requests += 1
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    payload = json.load(response)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = exc
                # The public instance answers 403, 429 and 500 in bursts under load and
                # recovers on its own, so every one of those is retried with a wider gap
                # and jitter rather than treated as a permanent failure. Retry-After is
                # honoured when the server sends it, which is the only signal it gives
                # that the gap was too short rather than the request being wrong.
                wait = min(2 ** attempt, 20)
                if isinstance(exc, urllib.error.HTTPError) and exc.headers.get("retry-after"):
                    try:
                        wait = max(wait, float(exc.headers["retry-after"]))
                    except (TypeError, ValueError):
                        pass
                time.sleep(wait + random.uniform(0, 1.5))
                continue
            cached.write_text(json.dumps(payload))
            return payload
        raise BlockscoutError(f"{url} failed after {self.retries} attempts: {last_error}")

    # -- endpoints ---------------------------------------------------------
    def token_transfers(self, address: str, *, max_pages: int = 2) -> list[dict]:
        """ERC-20 transfers for one address, newest first, up to ``max_pages`` pages."""

        items, _ = self.token_transfers_capped(address, max_pages=max_pages)
        return items

    def token_transfers_capped(self, address: str, *, max_pages: int = 2) -> tuple[list[dict], bool]:
        """Transfers plus whether the history continued past the page cap.

        The flag matters: a wallet cut off at the cap looks busier than its
        fetched rows say, and a training set that mixes censored and complete
        histories teaches the model the fetch depth instead of the behaviour.
        """

        items: list[dict] = []
        params: dict | None = {"type": "ERC-20"}
        has_more = False
        for page in range(max_pages):
            payload = self._get(f"/addresses/{address}/token-transfers", params)
            items.extend(payload.get("items") or [])
            params = payload.get("next_page_params")
            has_more = bool(params)
            if not params:
                break
        return items, has_more

    def token_holders(self, token: str, pages: int = 1, start_page: int = 1) -> list[dict]:
        """Holders of one token, walking pages so deep pages can be sampled."""

        params: dict | None = None
        collected: list[dict] = []
        for page in range(1, start_page + pages):
            payload = self._get(f"/tokens/{token}/holders", params)
            if page >= start_page:
                collected.extend(payload.get("items") or [])
            params = payload.get("next_page_params")
            if not params:
                break
        return collected

    def address_info(self, address: str) -> dict:
        return self._get(f"/addresses/{address}")

    def block_transactions(self, block_number: int) -> list[dict]:
        payload = self._get(f"/blocks/{block_number}/transactions")
        return payload.get("items") or []

    def latest_block(self) -> int:
        payload = self._get("/main-page/blocks")
        items = payload if isinstance(payload, list) else payload.get("items") or []
        return int(items[0]["height"])
