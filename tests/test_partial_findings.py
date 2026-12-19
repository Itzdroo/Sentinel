"""A finding computed from a cut transfer list has to say so on the finding.

The page budget keeps the largest rows of a wallet and drops the rest, so that
wallet's totals are partial. Saying that in a payload warning is not enough: the
person reading a liquidity drain has to see the caveat next to the claim.
"""

from __future__ import annotations

from app.models.schemas import DecodedTransferEvent
from app.services.graph_builder import GraphConstructionFactory
from app.services.heuristics import ForensicsHeuristicsEngine

TOKEN = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
PARTIAL_WALLET = "TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe"
COMPLETE_WALLET = "TQwTswa4rQ4noJQtEdxCrZAAxKHFvBw5Bi"


def event(sender: str, recipient: str, amount: float, block: int, index: int = 0):
    return DecodedTransferEvent(
        contract_address=TOKEN,
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=sender,
        to_address=recipient,
        value_raw=int(amount * 1e6),
        amount=amount,
        token_symbol="USDT",
        decimals=6,
        block_number=block,
        block_timestamp=1_700_000_000 + block * 3,
        tx_hash=f"0x{block:064x}{index}",
        log_index=index,
    )


def _drain(wallet: str, block: int) -> list[DecodedTransferEvent]:
    return [
        event("T" + "f" * 33, wallet, 1000.0, block),
        event(wallet, "T" + "e" * 33, 950.0, block + 1),
    ]


def test_a_drain_on_a_truncated_wallet_is_marked_partial() -> None:
    events = _drain(PARTIAL_WALLET, 100)
    graph = GraphConstructionFactory().build(events, max_depth=1)
    findings = ForensicsHeuristicsEngine().analyze(
        graph, events, narrow_block_window=2, partial_wallets=frozenset({PARTIAL_WALLET.lower()})
    )
    drains = [finding for finding in findings if finding.type == "liquidity_drain"]
    assert drains, "the drain pattern itself is unchanged"
    assert drains[0].partial is True
    assert "partial" in (drains[0].partial_note or "").lower()


def test_a_drain_on_a_complete_wallet_is_not_marked() -> None:
    events = _drain(COMPLETE_WALLET, 100)
    graph = GraphConstructionFactory().build(events, max_depth=1)
    findings = ForensicsHeuristicsEngine().analyze(
        graph, events, narrow_block_window=2, partial_wallets=frozenset({PARTIAL_WALLET.lower()})
    )
    drains = [finding for finding in findings if finding.type == "liquidity_drain"]
    assert drains
    assert drains[0].partial is False
    assert drains[0].partial_note is None


def test_no_truncation_means_no_caveat_anywhere() -> None:
    events = _drain(PARTIAL_WALLET, 100)
    graph = GraphConstructionFactory().build(events, max_depth=1)
    findings = ForensicsHeuristicsEngine().analyze(graph, events, narrow_block_window=2)
    assert findings
    assert not any(finding.partial for finding in findings)
