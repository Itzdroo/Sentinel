from __future__ import annotations

import pytest

from app.models.schemas import DecodedTransferEvent
from app.services.discovery import DiscoveryBudget, ExpansionDiscovery
from app.services.graph_builder import GraphConstructionFactory
from app.services.ml.engine import MlRiskEngine

VICTIM = "0x" + "1" * 40
EXCHANGE = "0x" + "2" * 40
HOP = "0x" + "3" * 40
LEAF = "0x" + "4" * 40
TOKEN = "0x" + "d" * 40
IMPOSTOR = "0x" + "e" * 40


def event(
    sender: str,
    recipient: str,
    amount: float,
    block: int,
    contract: str = TOKEN,
    symbol: str = "USDT",
    log_index: int = 0,
) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address=contract,
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=sender,
        to_address=recipient,
        value_raw=int(amount * 10**6),
        amount=amount,
        token_symbol=symbol,
        decimals=6,
        block_number=block,
        block_timestamp=1_766_000_000 + block,
        tx_hash=f"0x{block:064x}",
        log_index=log_index,
    )


class StubProvider:
    def __init__(self, extra: dict[str, list[DecodedTransferEvent]]) -> None:
        self.extra = {address.lower(): items for address, items in extra.items()}

    def history(self, address: str, chain: str = "ethereum") -> list[DecodedTransferEvent]:
        return self.extra.get(address.lower(), [])


def summary_for(case: list[DecodedTransferEvent], history: dict[str, list[DecodedTransferEvent]], **kwargs) -> str:
    graph = GraphConstructionFactory().build(case, max_depth=1)
    discovery = ExpansionDiscovery(StubProvider(history), DiscoveryBudget(**kwargs))
    assessment = MlRiskEngine().assess(
        graph, case, [], target=VICTIM, profile="defi_audit", discovery=discovery
    )
    assert assessment is not None
    assert assessment.plain_summary
    return assessment.plain_summary


def sentences(text: str) -> list[str]:
    return [part.strip() for part in text.split(". ") if part.strip()]


def test_it_says_what_left_the_wallet_and_when() -> None:
    case = [event(VICTIM, HOP, 12_500.0, 100)]
    text = summary_for(case, {HOP: [event(HOP, LEAF, 12_000.0, 101)]})
    # A date leads and the block follows in brackets, for the auditor.
    assert "Funds first left the traced wallet on " in text
    assert "UTC (block 100)" in text
    assert "12,500 USDT" in text
    assert HOP[:6] in text


def test_it_stays_at_four_sentences() -> None:
    case = [event(VICTIM, HOP, 12_500.0, 100)]
    history = {HOP: [event(HOP, LEAF, 12_000.0, 101)]}
    text = summary_for(case, history)
    assert len(sentences(text)) <= 4


def test_it_says_where_the_trail_stops_and_what_it_does_not_cover() -> None:
    case = [event(VICTIM, HOP, 12_500.0, 100)]
    history = {HOP: [event(HOP, LEAF, 12_000.0, 101)]}
    text = summary_for(case, history)
    assert "The trail goes cold here" in text
    # The case window and the discovery lookback are two separate facts.
    assert "The case itself traced 1 transfer at block 100" in text
    assert "anything outside that range is not in it" in text
    assert "discovery read each wallet it followed back through its own history" in text
    assert "as far as block 101" in text


def test_it_flags_a_reused_ticker() -> None:
    case = [event(VICTIM, HOP, 12_500.0, 100)]
    history = {
        HOP: [
            event(HOP, LEAF, 12_000.0, 101),
            # the same ticker on a different contract: an impostor
            event(HOP, EXCHANGE, 500.0, 102, contract=IMPOSTOR, log_index=1),
        ]
    }
    text = summary_for(case, history)
    assert "USDT is used by 2 different token contracts here" in text
    assert "read the contract address rather than the ticker" in text


def test_it_does_not_hedge() -> None:
    case = [event(VICTIM, HOP, 12_500.0, 100)]
    text = summary_for(case, {HOP: [event(HOP, LEAF, 12_000.0, 101)]})
    for hedge in ("may ", "might", "possibly", "likely", "appears to", "seems", "could be"):
        assert hedge not in text


def test_it_is_deterministic() -> None:
    case = [event(VICTIM, HOP, 12_500.0, 100)]
    history = {HOP: [event(HOP, LEAF, 12_000.0, 101)]}
    assert summary_for(case, history) == summary_for(case, history)


def test_it_says_so_when_nothing_left_the_wallet() -> None:
    case = [event(VICTIM, EXCHANGE, 500.0, 100)]
    graph = GraphConstructionFactory().build(case, max_depth=1)
    assessment = MlRiskEngine().assess(
        graph, case, [], target=VICTIM, profile="defi_audit",
        exchange_addresses=frozenset({EXCHANGE}),
    )
    assert assessment is not None
    assert assessment.exit_hop is None
    assert "No funds left the traced wallet inside this window" in assessment.plain_summary


def test_it_pluralises_and_separates_thousands() -> None:
    case = [
        event(VICTIM, HOP, 12_500.0, 100),
        event(VICTIM, HOP, 1_500.0, 101, log_index=1),
        event(VICTIM, HOP, 500.0, 102, log_index=2),
    ]
    text = summary_for(case, {HOP: [event(HOP, LEAF, 12_000.0, 103)]})
    assert "(s)" not in text
    assert "3 transfers" in text


def test_a_single_wallet_uses_the_singular() -> None:
    case = [event(VICTIM, HOP, 12_500.0, 100)]
    text = summary_for(case, {HOP: [event(HOP, LEAF, 12_000.0, 101)]})
    assert "(s)" not in text
    assert "1 transfer" in text
    assert "1 wallet" in text
