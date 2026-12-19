from __future__ import annotations

import pytest

from app.core.addressing import (
    TRON_CODEC,
    hex20_to_tron_address,
    is_tron_address,
    tron_address_to_hex20,
)
from app.core.chains import describe_chains, get_chain_config
from app.core.config import Settings
from app.core.exceptions import DecodeError
from app.models.schemas import AnalyzeRequest, DecodedTransferEvent, TokenMetadata
from app.services.decoder import TransferDecoder
from app.models.schemas import AnomalyFinding
from app.services.heuristics import ForensicsHeuristicsEngine, restore_display_addresses
from app.services.ml.exit_hop import resolve_exit_hop
from app.services.tron_client import TronClient, stable_log_index


USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
VICTIM = "TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe"
HOP = "TQwTswa4rQ4noJQtEdxCrZAAxKHFvBw5Bi"
LEAF = "TU4vEruvZwLLkSfV9bNw12EJTPvNr7Pvaa"
TRON_BURN = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

SLOT_OFFSET = 510_224_926


# -- addressing ---------------------------------------------------------


def test_base58_matches_the_known_usdt_contract() -> None:
    assert tron_address_to_hex20(USDT_CONTRACT) == "0x" + "a614f803b6fd780986a42c78ec9c7f77e6ded13c"
    assert hex20_to_tron_address("0x" + "a614f803b6fd780986a42c78ec9c7f77e6ded13c") == USDT_CONTRACT


def test_burn_address_is_the_zero_account() -> None:
    assert hex20_to_tron_address("0x" + "00" * 20) == TRON_BURN
    assert TRON_BURN in TRON_CODEC.burn_addresses


def test_bad_checksum_is_rejected() -> None:
    broken = VICTIM[:-1] + ("a" if VICTIM[-1] != "a" else "b")
    assert not is_tron_address(broken)
    with pytest.raises(ValueError):
        tron_address_to_hex20(broken)


def test_topic_round_trip_is_base58() -> None:
    topic = TRON_CODEC.to_topic(VICTIM)
    assert len(topic) == 66 and topic.startswith("0x")
    assert TRON_CODEC.from_topic(topic) == VICTIM
    assert TRON_CODEC.fungible_standard == "TRC20"
    assert TRON_CODEC.fungible_event_type == "trc20_transfer"


def test_hex_address_normalises_to_base58() -> None:
    assert TRON_CODEC.normalize("0x" + "da" * 20).startswith("T")
    with pytest.raises(DecodeError):
        TRON_CODEC.normalize("not-an-address")


# -- request validation -------------------------------------------------


def test_tron_chain_is_registered() -> None:
    config = get_chain_config("tron")
    assert config.family == "tron" and config.native_symbol == "TRX"
    assert {"key": "tron", "family": "tron"} .items() <= next(
        chain for chain in describe_chains() if chain["key"] == "tron"
    ).items()


def test_tron_target_accepted_on_tron_only() -> None:
    request = AnalyzeRequest(target=VICTIM, from_block=1, chain="tron")
    assert request.chain == "tron" and request.target_type == "address"
    tx = AnalyzeRequest(target="ab" * 32, from_block=1, chain="tron")
    assert tx.target_type == "transaction"
    with pytest.raises(ValueError):
        AnalyzeRequest(target=VICTIM, from_block=1, chain="ethereum")
    with pytest.raises(ValueError):
        AnalyzeRequest(target="0x" + "ab" * 20, from_block=1, chain="tron")


# -- decoding -----------------------------------------------------------


def make_log(sender: str, recipient: str, value: int, block: int, tx: str = "11" * 32) -> dict:
    return {
        "address": USDT_CONTRACT,
        "topics": [TRANSFER_TOPIC, TRON_CODEC.to_topic(sender), TRON_CODEC.to_topic(recipient)],
        "data": "0x" + format(value, "064x"),
        "transactionHash": "0x" + tx,
        "blockNumber": block,
        "logIndex": 1,
    }


def test_decoder_keeps_base58_addresses() -> None:
    log = make_log(VICTIM, HOP, 150_000_000, 88681854)
    event = TransferDecoder().decode(
        log,
        token_metadata=TokenMetadata(contract_address=USDT_CONTRACT, symbol="USDT", decimals=6),
        block_timestamp=1_796_000_000,
        codec=TRON_CODEC,
    )
    assert event.from_address == VICTIM and event.to_address == HOP
    assert event.contract_address == USDT_CONTRACT
    assert event.asset_standard == "TRC20" and event.event_type == "trc20_transfer"
    assert event.amount == 150.0 and event.token_symbol == "USDT"


def tron_event(sender: str, recipient: str, block: int, log_index: int = 1, amount: float = 150.0) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address=USDT_CONTRACT,
        event_type="trc20_transfer",
        asset_standard="TRC20",
        from_address=sender,
        to_address=recipient,
        value_raw=int(amount * 10**6),
        amount=amount,
        token_symbol="USDT",
        decimals=6,
        block_number=block,
        block_timestamp=1_796_000_000 + block,
        tx_hash="0x" + f"{block:02x}".rjust(64, "0"),
        log_index=log_index,
    )


def test_heuristics_report_the_chain_spelling() -> None:
    events = [tron_event(VICTIM, HOP, 10)]
    finding = AnomalyFinding(
        type="bridge_activity",
        severity="medium",
        description="lowercased by the detector",
        node=VICTIM.lower(),
        path=[HOP.lower(), "0x" + "22" * 32],
    )
    restored = restore_display_addresses([finding], events)[0]
    assert restored.node == VICTIM
    assert restored.path[0] == HOP and restored.path[1] == "0x" + "22" * 32


def test_exit_hop_skips_the_tron_burn_address() -> None:
    events = [
        DecodedTransferEvent(
            contract_address=USDT_CONTRACT,
            event_type="trc20_transfer",
            asset_standard="TRC20",
            from_address=VICTIM,
            to_address=TRON_BURN,
            value_raw=1,
            amount=1.0,
            token_symbol="USDT",
            decimals=6,
            block_number=5,
            block_timestamp=1_796_000_000,
            tx_hash="0x" + "33" * 32,
            log_index=1,
        ),
        DecodedTransferEvent(
            contract_address=USDT_CONTRACT,
            event_type="trc20_transfer",
            asset_standard="TRC20",
            from_address=VICTIM,
            to_address=HOP,
            value_raw=150_000_000,
            amount=150.0,
            token_symbol="USDT",
            decimals=6,
            block_number=6,
            block_timestamp=1_796_000_012,
            tx_hash="0x" + "44" * 32,
            log_index=2,
        ),
    ]
    hop = resolve_exit_hop(
        events, target=VICTIM, burn_addresses=TRON_CODEC.burn_addresses
    )
    assert hop is not None and hop.address == HOP


# -- the client ---------------------------------------------------------


class StubResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status

    def json(self) -> dict:
        return self._payload


class StubSession:
    """Serves the three TRON endpoints the client uses, from fixed data."""

    def __init__(self, head_number: int, transfers: list[dict], block_times: dict[int, int]) -> None:
        self.head_number = head_number
        self.transfers = transfers
        self.block_times = block_times
        self.calls: list[str] = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):  # noqa: A002
        self.calls.append(url)
        if url.endswith("/wallet/getnowblock"):
            return StubResponse({"block_header": {"raw_data": {"number": self.head_number, "timestamp": (self.head_number + SLOT_OFFSET) * 3000}}})
        if url.endswith("/wallet/getblockbynum"):
            number = int((json or {}).get("num", 0))
            return StubResponse({"block_header": {"raw_data": {"number": number, "timestamp": self.block_times.get(number, (number + SLOT_OFFSET) * 3000)}}})
        if "/transactions/trc20" in url:
            return StubResponse({"data": self.transfers, "meta": {"page_size": len(self.transfers)}})
        raise AssertionError(f"unexpected url {url}")


def transfer(sender: str, recipient: str, value: int, block: int, tx: str = "55" * 32) -> dict:
    return {
        "block_timestamp": (block + SLOT_OFFSET) * 3000,
        "from": sender,
        "to": recipient,
        "type": "Transfer",
        "value": str(value),
        "transaction_id": tx,
        "token_info": {"address": USDT_CONTRACT, "decimals": 6, "name": "Tether USD", "symbol": "USDT"},
    }


def build_client(transfers: list[dict], head: int = 2000) -> TronClient:
    session = StubSession(head, transfers, {})
    return TronClient(Settings(), api_url="https://tron.example", session=session)


def test_block_number_comes_from_the_slot_grid() -> None:
    client = build_client([])
    assert client.block_from_timestamp((1234 + SLOT_OFFSET) * 3000) == 1234


def test_transfers_become_log_shaped_and_dedupe() -> None:
    rows = [
        transfer(VICTIM, HOP, 150_000_000, 1990, tx="aa" * 32),
        {"block_timestamp": 1, "from": VICTIM, "to": HOP, "type": "Approval", "value": "5", "transaction_id": "bb" * 32, "token_info": {"address": USDT_CONTRACT, "decimals": 6, "symbol": "USDT"}},
    ]
    client = build_client(rows)
    logs = client.get_transfer_logs_for_participant(VICTIM, 1980, 2000)
    assert len(logs) == 1, "Approval rows are not transfers"
    log = logs[0]
    assert log["address"] == USDT_CONTRACT
    assert TRON_CODEC.from_topic(log["topics"][1]) == VICTIM
    assert TRON_CODEC.from_topic(log["topics"][2]) == HOP
    assert int(log["data"], 16) == 150_000_000
    assert log["blockNumber"] == 1990
    metadata = client.get_token_metadata(USDT_CONTRACT)
    assert (metadata.symbol, metadata.decimals) == ("USDT", 6)
    # the same transfer from the other side's query de-duplicates on (tx, index)
    assert log["logIndex"] == stable_log_index("aa" * 32, VICTIM, HOP, 150_000_000)


def test_rows_outside_the_block_window_are_dropped() -> None:
    client = build_client([transfer(VICTIM, HOP, 10, 1990, tx="cc" * 32)])
    assert client.get_transfer_logs_for_participant(VICTIM, 1991, 2000) == []


def test_tron_cap_differs_from_the_evm_cap() -> None:
    settings = Settings(max_block_range=5, tron_max_block_range=50_000)
    client = TronClient(settings, api_url="https://tron.example", session=StubSession(10, [], {}))
    assert client.max_block_range == 50_000
    assert client.max_trace_addresses == settings.tron_max_trace_addresses
