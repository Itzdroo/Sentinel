from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.exceptions import ChainUnavailableError
from app.main import create_app
from app.core.exceptions import RateLimitError, RpcQueryError
from app.services import token_check as token_check_module
from app.services.token_check import (
    DeployerInfo,
    InvalidTokenAddress,
    TokenChecker,
    TronTokenSource,
    explorer_token_url,
    tron_address_checksum_ok,
    validate_address,
)
from app.services.token_identity import PROTECTED_TOKENS, TokenFacts


USDT_ETH = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
USDT_TRON = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
OTHER = "0x" + "ab" * 20


class FakeSource:
    """Stands in for the RPC or TronGrid read, so the tests never touch a network."""

    def __init__(self, facts: TokenFacts) -> None:
        self.facts = facts
        self.calls: list[str] = []
        self.warnings: list[str] = []

    def read(self, address: str) -> TokenFacts:
        self.calls.append(address)
        return self.facts


class NoDeployer:
    def lookup(self, chain: str, address: str) -> DeployerInfo:
        return DeployerInfo(note="No deployer lookup in this test.")


class FoundDeployer:
    def lookup(self, chain: str, address: str) -> DeployerInfo:
        return DeployerInfo(
            address="0x" + "99" * 20,
            creation_tx="0x" + "77" * 32,
            source="Blockscout address API",
            reported_scam=True,
        )


def usdt_facts(**overrides) -> TokenFacts:
    base = dict(
        chain="ethereum",
        address=USDT_ETH,
        is_contract=True,
        symbol="USDT",
        name="Tether USD",
        decimals=6,
        total_supply="80,281,603.38",
        explorer_url=explorer_token_url("ethereum", USDT_ETH),
    )
    base.update(overrides)
    return TokenFacts(**base)


def make_checker(
    facts: TokenFacts,
    *,
    ttl: int = 900,
    clock=None,
    deployer=None,
) -> tuple[TokenChecker, FakeSource]:
    checker = TokenChecker(
        Settings(),
        cache_ttl_seconds=ttl,
        clock=clock or (lambda: 0.0),
        deployer_lookup=deployer or NoDeployer(),
    )
    source = FakeSource(facts)
    checker._evm_sources["ethereum"] = source
    return checker, source


# ------------------------------------------------------------------ addresses


def test_evm_and_tron_addresses_are_accepted() -> None:
    assert validate_address("ethereum", USDT_ETH) == USDT_ETH
    assert validate_address("tron", USDT_TRON) == USDT_TRON


def test_a_transaction_hash_is_refused_with_the_reason() -> None:
    with pytest.raises(InvalidTokenAddress) as excinfo:
        validate_address("ethereum", "0x" + "ab" * 32)
    assert "transaction hash" in excinfo.value.message


def test_an_address_on_the_wrong_chain_is_refused_rather_than_judged() -> None:
    with pytest.raises(InvalidTokenAddress) as tron_on_evm:
        validate_address("ethereum", USDT_TRON)
    assert "Pick TRON" in tron_on_evm.value.message
    with pytest.raises(InvalidTokenAddress) as evm_on_tron:
        validate_address("tron", USDT_ETH)
    assert "EVM address" in evm_on_tron.value.message


def test_a_tron_address_with_a_broken_checksum_is_refused() -> None:
    broken = USDT_TRON[:-1] + ("a" if USDT_TRON[-1] != "a" else "b")
    assert tron_address_checksum_ok(USDT_TRON) is True
    assert tron_address_checksum_ok(broken) is False
    with pytest.raises(InvalidTokenAddress):
        validate_address("tron", broken)


def test_explorer_links_exist_for_every_chain_we_serve() -> None:
    assert explorer_token_url("ethereum", USDT_ETH) == (
        f"https://eth.blockscout.com/token/{USDT_ETH}"
    )
    assert explorer_token_url("tron", USDT_TRON) == (
        f"https://tronscan.org/#/token20/{USDT_TRON}"
    )


# -------------------------------------------------------------------- checker


def test_a_genuine_contract_comes_back_as_a_full_payload() -> None:
    checker, _ = make_checker(usdt_facts())
    payload = checker.check("ethereum", USDT_ETH).to_payload()
    assert payload["verdict"] == "genuine"
    assert payload["headline"] == "Real USDT"
    assert payload["chain_display"] == "Ethereum"
    assert payload["token"]["symbol"] == "USDT"
    assert payload["token"]["total_supply"] == "80,281,603.38"
    assert payload["explorer_url"].endswith(USDT_ETH)
    assert any(source["label"] == "Protected list" for source in payload["sources"])
    assert payload["checked_at"]


def test_the_deployer_is_reported_with_its_source() -> None:
    checker, _ = make_checker(usdt_facts(), deployer=FoundDeployer())
    payload = checker.check("ethereum", USDT_ETH).to_payload()
    assert payload["deployer"]["address"] == "0x" + "99" * 20
    assert payload["deployer"]["source"] == "Blockscout address API"
    assert "reported_scam" in payload["signals"]


def test_a_missing_deployer_is_a_note_not_a_failure() -> None:
    checker, _ = make_checker(usdt_facts())
    payload = checker.check("ethereum", USDT_ETH).to_payload()
    assert payload["deployer"] is None
    assert any("No deployer lookup" in note for note in payload["notes"])


def test_a_second_check_is_served_from_the_cache() -> None:
    now = [1000.0]
    checker, source = make_checker(usdt_facts(), ttl=900, clock=lambda: now[0])
    first = checker.check("ethereum", USDT_ETH)
    second = checker.check("ethereum", USDT_ETH.lower())
    assert first.cached is False
    assert second.cached is True
    assert source.calls == [USDT_ETH]
    now[0] += 901
    third = checker.check("ethereum", USDT_ETH)
    assert third.cached is False
    assert len(source.calls) == 2


def test_an_address_with_no_contract_is_reported_as_such() -> None:
    checker, _ = make_checker(usdt_facts(is_contract=False, symbol=None, name=None, decimals=None))
    payload = checker.check("ethereum", OTHER).to_payload()
    assert payload["verdict"] == "not_a_contract"


def test_an_unconfigured_chain_is_refused_before_any_call() -> None:
    checker, source = make_checker(usdt_facts())
    with pytest.raises(ChainUnavailableError):
        checker.check("polygon", OTHER)
    assert source.calls == []


# ------------------------------------------------------------------ the routes


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("PERSISTENCE_PATH", str(tmp_path / "cache.sqlite3"))
    monkeypatch.setenv("ANALYTICS_DB_PATH", str(tmp_path / "analytics.sqlite3"))
    monkeypatch.setenv("ADMIN_KEY", "test-key")
    app = create_app()
    checker, _ = make_checker(usdt_facts())
    app.state.token_checker = checker
    return TestClient(app)


def test_the_endpoint_returns_a_verdict(client) -> None:
    response = client.get("/api/token-check", params={"chain": "ethereum", "address": USDT_ETH})
    assert response.status_code == 200
    body = response.json()
    assert body["verdict"] == "genuine"
    assert body["characters"] == []
    assert body["evidence"]


def test_the_endpoint_explains_a_bad_address(client) -> None:
    response = client.get("/api/token-check", params={"chain": "ethereum", "address": "nope"})
    assert response.status_code == 422
    assert "40 hexadecimal" in response.json()["detail"]["message"]


def test_the_protected_list_is_public(client) -> None:
    response = client.get("/api/token-check/protected")
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == len(PROTECTED_TOKENS)
    assert {"chain", "address", "symbol", "decimals"} <= set(body["tokens"][0])


def test_the_page_is_served_and_the_check_is_counted(client) -> None:
    page = client.get("/check")
    assert page.status_code == 200
    assert "Token check" in page.text
    client.get("/api/token-check", params={"chain": "ethereum", "address": USDT_ETH})
    summary = client.get("/api/analytics/summary", headers={"x-admin-key": "test-key"}).json()
    assert summary["token_checks"] == 1
    assert summary["unique_token_checkers"] == 1


def test_the_check_is_open_on_the_public_demo(monkeypatch, tmp_path) -> None:
    # The whole point of the tool is that a stranger can use it: demo mode locks
    # the case and watchlist endpoints, and must not lock this one.
    monkeypatch.setenv("PUBLIC_DEMO", "true")
    monkeypatch.setenv("PERSISTENCE_PATH", str(tmp_path / "demo.sqlite3"))
    monkeypatch.setenv("ANALYTICS_DB_PATH", str(tmp_path / "demo-analytics.sqlite3"))
    app = create_app()
    checker, _ = make_checker(usdt_facts())
    app.state.token_checker = checker
    demo = TestClient(app)
    assert demo.get("/api/token-check", params={"address": USDT_ETH}).status_code == 200


# --------------------------------------------------------------- the TRON reader


def abi_string(text: str) -> str:
    """A string return value as TronGrid returns it: offset, length, bytes."""

    payload = text.encode("utf-8")
    padded = payload + b"\x00" * ((32 - len(payload) % 32) % 32)
    return (32).to_bytes(32, "big").hex() + len(payload).to_bytes(32, "big").hex() + padded.hex()


def tron_fake_http(monkeypatch, *, contract, calls, index=None, refuse=False):
    """Stand in for TronGrid and Tronscan, recording which was asked."""

    def fake(url, *, payload=None, headers=None, timeout=0, service=""):
        if "getcontract" in url:
            calls.append("getcontract")
            if refuse:
                raise RateLimitError("TronGrid is rate limiting this instance right now.")
            return contract
        if "triggerconstantcontract" in url:
            selector = payload["function_selector"]
            calls.append(selector)
            if refuse:
                raise RateLimitError("TronGrid is rate limiting this instance right now.")
            return {"constant_result": [contract[selector]]}
        if "tronscan" in url:
            calls.append("index")
            if isinstance(index, Exception):
                raise index
            return index
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(token_check_module, "_http_json", fake)


def test_tron_reads_the_contract_before_any_index(monkeypatch) -> None:
    calls: list[str] = []
    tron_fake_http(
        monkeypatch,
        contract={
            "contract_address": USDT_TRON,
            "origin_address": "THPvaUhoh2Qn2y9THCZML3H815hhFhn5YC",
            "symbol()": abi_string("USDT"),
            "name()": abi_string("Tether USD"),
            "decimals()": "0000000000000000000000000000000000000000000000000000000000000006",
        },
        calls=calls,
    )
    facts = TronTokenSource().read(USDT_TRON)
    assert facts.symbol == "USDT"
    assert facts.name == "Tether USD"
    assert facts.decimals == 6
    assert facts.deployer == "THPvaUhoh2Qn2y9THCZML3H815hhFhn5YC"
    assert facts.deployer_source.startswith("TronGrid")
    assert "index" not in calls


def test_tron_falls_back_to_the_index_when_trongrid_refuses(monkeypatch) -> None:
    calls: list[str] = []
    tron_fake_http(
        monkeypatch,
        contract={},
        calls=calls,
        refuse=True,
        index={
            "total": 1,
            "trc20_tokens": [
                {
                    "symbol": "USDT",
                    "name": "Tether USD",
                    "decimals": 6,
                    "total_supply": 0,
                    "total_supply_with_decimals": "80281603379930019",
                    "issue_address": "THPvaUhoh2Qn2y9THCZML3H815hhFhn5YC",
                }
            ],
        },
    )
    source = TronTokenSource()
    facts = source.read(USDT_TRON)
    assert facts.symbol == "USDT"
    assert facts.deployer == "THPvaUhoh2Qn2y9THCZML3H815hhFhn5YC"
    assert facts.deployer_source == "Tronscan token index"
    assert facts.total_supply == "80,281,603,379.93"
    assert source.warnings and "Tronscan" in source.warnings[0]


def test_tron_index_rejecting_the_address_means_there_is_no_token(monkeypatch) -> None:
    calls: list[str] = []
    tron_fake_http(
        monkeypatch,
        contract={},
        calls=calls,
        refuse=True,
        index=RpcQueryError("The TRON token index refused the request", details={"status": 400}),
    )
    facts = TronTokenSource().read(USDT_TRON)
    assert facts.is_contract is False


def test_tron_reports_a_clear_error_when_both_sources_are_down(monkeypatch) -> None:
    calls: list[str] = []
    tron_fake_http(
        monkeypatch,
        contract={},
        calls=calls,
        refuse=True,
        index=RpcQueryError("The TRON token index refused the request", details={"status": 503}),
    )
    with pytest.raises(RpcQueryError) as excinfo:
        TronTokenSource().read(USDT_TRON)
    assert "unavailable right now" in excinfo.value.message
