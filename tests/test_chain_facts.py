from __future__ import annotations

import time
from pathlib import Path

from app.services.chain_facts import ChainFact, ChainFactsCache, ChainFactsService


def test_cache_round_trip(tmp_path: Path) -> None:
    cache = ChainFactsCache(tmp_path / "facts.db")
    assert cache.get("0xAbC", "ethereum") is None
    cache.put(ChainFact("0xAbC", "ethereum", 42, None, None, int(time.time())))
    fact = cache.get("0xabc", "ethereum")
    assert fact is not None
    assert fact.lifetime_transaction_count == 42


def test_cache_honours_ttl(tmp_path: Path) -> None:
    cache = ChainFactsCache(tmp_path / "facts.db", ttl_seconds=60)
    cache.put(ChainFact("0xdead", "ethereum", 5, None, None, int(time.time()) - 120))
    assert cache.get("0xdead", "ethereum") is None


def test_service_caches_so_a_wallet_is_fetched_once(tmp_path: Path) -> None:
    calls: list[str] = []

    def fetcher(address: str) -> int:
        calls.append(address)
        return 100

    service = ChainFactsService(ChainFactsCache(tmp_path / "facts.db"), evm_fetcher=fetcher)
    assert service.lifetime("0xabc") == 100
    assert service.lifetime("0xabc") == 100
    assert calls == ["0xabc"]


def test_tron_uses_its_own_fetcher_and_key(tmp_path: Path) -> None:
    seen: dict[str, str | None] = {}

    def tron_fetcher(address: str, key: str | None) -> int:
        seen["key"] = key
        return 7

    service = ChainFactsService(
        ChainFactsCache(tmp_path / "facts.db"), tron_api_key="k", tron_fetcher=tron_fetcher
    )
    assert service.lifetime("TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7", "tron") == 7
    assert seen["key"] == "k"


def test_missing_value_is_not_cached_as_zero(tmp_path: Path) -> None:
    service = ChainFactsService(ChainFactsCache(tmp_path / "facts.db"), evm_fetcher=lambda address: None)
    assert service.lifetime("0xabc") is None
    assert service.lifetime_map(["0xabc", "0xdef"]) == {}
