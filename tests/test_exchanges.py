"""The shipped exchange registry must be checkable, not just plausible.

The registry decides what the exit hop treats as an exchange, which touchpoints
a freeze request is drafted from, and which wallets the risk model excludes from
ranking. An address that is wrong in either direction costs an investigator
real time, so every entry has to carry where it came from and every address has
to be well formed.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.core.addressing import is_evm_address, is_tron_address
from app.core.chains import CHAIN_REGISTRY
from app.services.complaint import ExchangeRegistry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "app" / "data" / "exchanges.json"

DATA_PATH = REGISTRY


def load() -> dict:
    return json.loads(DATA_PATH.read_text())


EVM = re.compile(r"^0x[0-9a-f]{40}$")
TRON = re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{33}$")


@pytest.fixture(scope="module")
def registry_file() -> dict:
    return json.loads(REGISTRY.read_text())


def test_registry_ships_populated(registry_file: dict) -> None:
    entries = registry_file["exchanges"]
    assert entries, "the registry must not ship empty"
    chains = {entry["chain"] for entry in entries}
    assert {"ethereum", "tron"} <= chains


def test_every_entry_states_its_provenance(registry_file: dict) -> None:
    for entry in registry_file["exchanges"]:
        assert entry["name"].strip()
        assert entry["chain"] in {"ethereum", "tron"}
        assert entry["addresses"], entry["name"]
        assert entry["source"].startswith("http") or "Etherscan" in entry["source"] or "Tronscan" in entry["source"]
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", entry["as_of"])


def test_every_address_has_its_label_and_a_valid_format(registry_file: dict) -> None:
    for entry in registry_file["exchanges"]:
        labels = entry.get("labels") or {}
        for address in entry["addresses"]:
            if entry["chain"] == "ethereum":
                assert EVM.match(address.lower()), address
            else:
                assert TRON.match(address), address
            assert labels.get(address), f"{address} has no label in {entry['name']}"


def test_no_address_is_listed_twice(registry_file: dict) -> None:
    seen: dict[tuple[str, str], str] = {}
    for entry in registry_file["exchanges"]:
        for address in entry["addresses"]:
            key = (entry["chain"], address.lower())
            assert key not in seen, f"{address} listed under both {seen.get(key)} and {entry['name']}"
            seen[key] = entry["name"]


def test_the_file_states_its_method_and_its_limits(registry_file: dict) -> None:
    assert registry_file["method"].strip()
    assert len(registry_file["limitations"]) >= 3


def test_registry_loads_into_the_service(registry_file: dict) -> None:
    registry = ExchangeRegistry(REGISTRY)
    ethereum = [entry for entry in registry_file["exchanges"] if entry["chain"] == "ethereum"]
    sample = ethereum[0]
    address = sample["addresses"][0]
    assert registry.name_for("ethereum", address) == sample["name"]
    assert address.lower() in registry.addresses("ethereum")
    tron = [entry for entry in registry_file["exchanges"] if entry["chain"] == "tron"]
    assert tron[0]["addresses"][0].lower() in registry.addresses("tron")


def test_registry_file_parses_and_declares_its_provenance() -> None:
    document = load()
    assert document["exchanges"], "the exchange list ships populated, not empty"
    assert document.get("as_of"), "the list says when it was read"
    assert document.get("method"), "the list says how the labels were obtained"
    assert document.get("limitations"), "the list says what it cannot cover"


def test_every_entry_is_well_formed() -> None:
    document = load()
    for entry in document["exchanges"]:
        assert entry["name"].strip()
        assert entry["chain"] in CHAIN_REGISTRY, entry["chain"]
        assert entry["addresses"], f"{entry['name']} has no addresses"
        assert entry.get("source"), f"{entry['name']} has no source"
        assert entry.get("as_of"), f"{entry['name']} has no as_of"


def test_addresses_match_their_chain_and_are_unique() -> None:
    document = load()
    seen: dict[str, str] = {}
    for entry in document["exchanges"]:
        for address in entry["addresses"]:
            if entry["chain"] == "tron":
                assert is_tron_address(address), address
            else:
                assert is_evm_address(address), address
            assert address not in seen, f"{address} is listed under {seen.get(address)} and {entry['name']}"
            seen[address] = entry["name"]


def test_the_registry_answers_by_address_and_chain() -> None:
    registry = ExchangeRegistry(DATA_PATH)
    # Tronscan tags this wallet Bybit; it is also the terminal wallet of the
    # USDT case the trace was tested against.
    assert registry.name_for("tron", "TU4vEruvZwLLkSfV9bNw12EJTPvNr7Pvaa") == "Bybit"
    assert registry.name_for("tron", "TAUN6FwrnwwmaEqYcckffC7wYmbaS6cBiX") == "Binance"
    assert registry.name_for("tron", "TQwTswa4rQ4noJQtEdxCrZAAxKHFvBw5Bi") is None
    assert len(registry.addresses("tron")) >= 30
    # Ethereum addresses were added after this test was written; both chains ship populated.
    assert len(registry.addresses("ethereum")) >= 30
