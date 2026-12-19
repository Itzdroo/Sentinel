"""A drain is money leaving after it arrived.

The rule used to measure from the last inflow to the first outflow of any kind,
so a negative gap passed the "within the window" test. On the documented TRON
case that produced three high-severity drains for wallets that had spent
thousands of blocks before they were paid. A false high-severity finding is
worse than a missed one: it is the claim an investigator gets challenged on.

These tests pin the ordering, keep the Ethereum case that fires today firing
with the same numbers, and pin that the traced address cannot be a bridge
handoff in its own case.
"""

from __future__ import annotations

from app.models.schemas import DecodedTransferEvent, HeuristicThresholds
from app.services.graph_builder import GraphConstructionFactory
from app.services.heuristics import ForensicsHeuristicsEngine

TOKEN = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
VICTIM = "0x1111111111111111111111111111111111111111"
WALLET = "0x2222222222222222222222222222222222222222"
SINK = "0x3333333333333333333333333333333333333333"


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
        block_timestamp=1_700_000_000 + block * 12,
        tx_hash=f"0x{block:064x}{index}",
        log_index=index,
    )


def drains(events, window=2, **kwargs):
    graph = GraphConstructionFactory().build(events, max_depth=2)
    return [
        finding
        for finding in ForensicsHeuristicsEngine().analyze(graph, events, narrow_block_window=window, **kwargs)
        if finding.type == "liquidity_drain"
    ]


def test_an_outflow_before_the_inflow_is_not_a_drain() -> None:
    """The wallet spent 400 blocks before it was paid; nothing drained."""

    events = [
        event(WALLET, SINK, 5_000.0, 100),
        event(VICTIM, WALLET, 5_000.0, 500),
    ]
    assert drains(events) == []


def test_an_outflow_before_the_inflow_does_not_mask_the_one_after_it() -> None:
    """A real drain still fires when the wallet also spent earlier."""

    events = [
        event(WALLET, SINK, 10.0, 100),
        event(VICTIM, WALLET, 1_000.0, 500),
        event(WALLET, SINK, 900.0, 501),
    ]
    found = drains(events)
    assert len(found) == 1
    assert found[0].evidence["total_in"] == 1_000.0
    assert found[0].evidence["total_out"] == 900.0, "only the outflow inside the window counts"
    assert found[0].evidence["outflow_before_inflow_events"] == 1
    assert found[0].evidence["first_out_block"] == 501
    assert found[0].severity == "medium"


def test_the_ethereum_drain_that_fires_today_fires_with_the_same_numbers() -> None:
    """Positive gap, whole outflow inside the window: unchanged, high severity."""

    events = [
        event(VICTIM, WALLET, 1_000.0, 500),
        event(WALLET, SINK, 1_000.0, 501),
    ]
    found = drains(events)
    assert len(found) == 1
    assert found[0].severity == "high"
    assert found[0].evidence["total_in"] == 1_000.0
    assert found[0].evidence["total_out"] == 1_000.0
    assert found[0].evidence["last_in_block"] == 500
    assert found[0].evidence["first_out_block"] == 501
    assert found[0].evidence["window_outflow_events"] == 1
    assert found[0].evidence["outflow_before_inflow_events"] == 0


def test_an_outflow_after_the_window_is_not_a_drain() -> None:
    events = [
        event(VICTIM, WALLET, 1_000.0, 500),
        event(WALLET, SINK, 1_000.0, 900),
    ]
    assert drains(events, window=2) == []


def test_the_thresholds_still_decide_a_partial_drain() -> None:
    """Ordering fixed, ratio untouched: half the inflow leaving is not a drain."""

    events = [
        event(VICTIM, WALLET, 1_000.0, 500),
        event(WALLET, SINK, 500.0, 501),
    ]
    assert drains(events) == []
    assert len(drains(events, thresholds=HeuristicThresholds(drain_ratio=0.4))) == 1


def test_the_traced_address_is_not_a_bridge_handoff_in_its_own_case() -> None:
    hub = "0x4444444444444444444444444444444444444444"
    events = [event(VICTIM, f"0x{index:040x}", 100.0, 100 + index) for index in range(8)]
    events += [event(f"0x{100 + index:040x}", hub, 50.0, 200 + index) for index in range(6)]
    events += [event(hub, f"0x{200 + index:040x}", 45.0, 210 + index) for index in range(6)]
    graph = GraphConstructionFactory().build(events, max_depth=1)
    engine = ForensicsHeuristicsEngine()

    without_root = [f for f in engine.analyze(graph, events) if f.type == "bridge_activity"]
    with_root = [f for f in engine.analyze(graph, events, root=VICTIM) if f.type == "bridge_activity"]

    assert any(f.node.lower() == VICTIM for f in without_root), "the volume test alone flags the root"
    assert not any(f.node.lower() == VICTIM for f in with_root), "the root is the start of the case, not a waypoint"
    assert with_root, "other high-volume wallets are still reported"
