"""A rule that found nothing has to say what it saw.

An empty findings panel is indistinguishable from a clean case, which is the
worst output this tool can give an investigator. These tests pin the record each
rule leaves behind: how many candidates reached its conditions, which single
condition excluded the rest, and when a rule could not have fired at all.
"""

from __future__ import annotations

from app.models.schemas import DecodedTransferEvent
from app.services.graph_builder import GraphConstructionFactory
from app.services.heuristics import ForensicsHeuristicsEngine

TOKEN = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
ROOT = "TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe"


def event(sender: str, recipient: str, amount: float, block: int, index: int = 0, token: str = "USDT"):
    return DecodedTransferEvent(
        contract_address=TOKEN,
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=sender,
        to_address=recipient,
        value_raw=int(amount * 1e6),
        amount=amount,
        token_symbol=token,
        decimals=6,
        block_number=block,
        block_timestamp=1_700_000_000 + block * 3,
        tx_hash=f"0x{block:064x}{index}",
        log_index=index,
    )


def _peel_outside_the_window() -> list[DecodedTransferEvent]:
    """A 95% forward chain whose hops are 40 blocks apart: the pattern, not the timing."""

    hops = ["T" + chr(65 + i) + "a" * 32 for i in range(4)]
    events = []
    previous = ROOT
    for index, hop in enumerate(hops):
        events.append(event(previous, hop, 100.0 - index * 5, 100 + index * 40))
        previous = hop
    return events


def test_a_peel_chain_outside_the_window_says_the_window_declined_it() -> None:
    events = _peel_outside_the_window()
    graph = GraphConstructionFactory().build(events, max_depth=2)
    engine = ForensicsHeuristicsEngine()
    findings = engine.analyze(graph, events, narrow_block_window=2)
    outcomes = {outcome.rule: outcome for outcome in engine.diagnose(graph, events, narrow_block_window=2, findings=findings)}

    peel = outcomes["peeling_chain"]
    assert peel.findings == 0
    assert peel.candidates > 0, "the pattern is there; the record must show it was seen"
    assert peel.declined_by == "block window"
    assert "inside 2 block(s)" in peel.note
    assert "smallest gap" in peel.note


def test_the_same_chain_fires_when_the_window_is_wide_enough() -> None:
    events = _peel_outside_the_window()
    graph = GraphConstructionFactory().build(events, max_depth=2)
    engine = ForensicsHeuristicsEngine()
    findings = engine.analyze(graph, events, narrow_block_window=50)
    outcomes = {outcome.rule: outcome for outcome in engine.diagnose(graph, events, narrow_block_window=50, findings=findings)}

    assert outcomes["peeling_chain"].findings >= 1
    assert outcomes["peeling_chain"].declined_by is None
    assert outcomes["peeling_chain"].counts["inside_window"] >= 1


def test_a_single_token_case_says_the_rug_rule_could_not_look() -> None:
    events = [event(ROOT, "T" + "b" * 33, 10.0, 100 + index) for index in range(3)]
    graph = GraphConstructionFactory().build(events, max_depth=1)
    engine = ForensicsHeuristicsEngine()
    outcomes = {outcome.rule: outcome for outcome in engine.diagnose(graph, events, narrow_block_window=2)}

    rug = outcomes["rug_pull"]
    assert rug.findings == 0
    assert rug.declined_by == "no protocol role in the case"
    assert "needs two or more distinct tokens" in rug.note
    assert rug.counts["distinct_tokens"] == 1


def test_a_hub_is_reported_as_a_finding_and_counted_in_the_outcome() -> None:
    events = [event("T" + "c" * 33, "T" + f"{index:033d}"[:33], 5.0, 200 + index) for index in range(8)]
    graph = GraphConstructionFactory().build(events, max_depth=1)
    engine = ForensicsHeuristicsEngine()
    findings = engine.analyze(graph, events, narrow_block_window=2)
    outcomes = {outcome.rule: outcome for outcome in engine.diagnose(graph, events, narrow_block_window=2, findings=findings)}

    assert outcomes["bridge_activity"].findings >= 1
    assert outcomes["bridge_activity"].counts["busiest_wallet_events"] >= 8


def test_every_rule_leaves_a_record_even_when_nothing_fired() -> None:
    events = [event(ROOT, "T" + "d" * 33, 1.0, 300)]
    graph = GraphConstructionFactory().build(events, max_depth=1)
    outcomes = ForensicsHeuristicsEngine().diagnose(graph, events, narrow_block_window=2)
    assert {outcome.rule for outcome in outcomes} == {
        "peeling_chain",
        "splitter_mixer",
        "liquidity_drain",
        "flash_loan",
        "rug_pull",
        "bridge_activity",
    }
    assert all(outcome.note for outcome in outcomes), "every outcome must be readable on its own"
