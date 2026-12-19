"""The report's candidate list is value order, and says so.

The report card sits beside the model's ranking, which is the list that ranks
suspects. This one is the structural list: where the value went. Printing its
composite as a percentage next to a model score made two different scales look
comparable, so the score is no longer printed and the order is value.
"""

from __future__ import annotations

from app.models.schemas import DecodedTransferEvent
from app.services.graph_builder import GraphConstructionFactory
from app.services.reporting import UseCaseReportBuilder

TOKEN = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
ROOT = "0x1111111111111111111111111111111111111111"
EXCHANGE = "0x00000000000000000000000000000000000000ee"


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


def case():
    """A large payout, a smaller one, and a mid-size payout to an exchange.

    The exchange bonus (0.35) is enough to lift the 200,000 payout over the
    900,000 one on the composite score, which is exactly the inversion this
    ordering removes.
    """

    return [
        event(ROOT, "0x00000000000000000000000000000000000000a1", 900_000.0, 100),
        event(ROOT, "0x00000000000000000000000000000000000000a2", 40_000.0, 101),
        event(ROOT, EXCHANGE, 200_000.0, 102),
        event(ROOT, "0x00000000000000000000000000000000000000a3", 5_000.0, 103),
        event(ROOT, "0x00000000000000000000000000000000000000a4", 2_000.0, 104),
        event(ROOT, "0x00000000000000000000000000000000000000a5", 1_000.0, 105),
    ]


def case_with_a_far_big_payout():
    """A large payout at the end of a trail, and a smaller one next door.

    On the composite score the far wallet loses: hop proximity is 0.35 for a
    direct recipient against 0.1 six hops out, enough to put a 500,000 payout
    above a 900,000 one. Value order puts the 900,000 first, which is the point.
    """

    hops = ["0x0000000000000000000000000000000000000b0" + str(i) for i in range(5)]
    events = [event(ROOT, hops[0], 1_000.0, 100)]
    previous = hops[0]
    for index, hop in enumerate(hops[1:], start=1):
        events.append(event(previous, hop, 1_000.0, 100 + index))
        previous = hop
    events.append(event(previous, "0x00000000000000000000000000000000000000c1", 900_000.0, 110))
    events.append(event(ROOT, "0x00000000000000000000000000000000000000c2", 500_000.0, 111))
    return events


def report(events=None):
    events = events or case()
    graph = GraphConstructionFactory().build(events, max_depth=6)
    return UseCaseReportBuilder().build(graph, events, [], profile="incident_response", root_target=ROOT)


def test_a_large_payout_further_out_still_leads_by_value() -> None:
    candidates = report(case_with_a_far_big_payout()).ranked_dispersal_candidates
    values = [candidate.total_value for candidate in candidates]
    assert values == sorted(values, reverse=True), "value order, not hop proximity"

    far = next(c for c in candidates if c.address.lower() == "0x00000000000000000000000000000000000000c1")
    near = next(c for c in candidates if c.address.lower() == "0x00000000000000000000000000000000000000c2")
    assert far.hops > near.hops, "the far payout really is further out"
    assert far.score < near.score, "and scores lower on the composite, which is why the order differs"
    assert candidates.index(far) < candidates.index(near), "900,000 at six hops still leads 500,000 next door"


def test_candidates_are_ordered_by_value() -> None:
    values = [candidate.total_value for candidate in report().ranked_dispersal_candidates]
    assert values == sorted(values, reverse=True)
    assert values[0] == 900_000.0, "the largest payout leads, whatever its hop count or role"


def test_an_exchange_payout_does_not_outrank_a_larger_one() -> None:
    """The exchange bonus used to lift a 200,000 USDT payout over a 900,000 one."""

    candidates = report().ranked_dispersal_candidates
    exchange = next(c for c in candidates if c.address.lower() == EXCHANGE.lower())
    largest = candidates[0]
    assert largest.total_value > exchange.total_value
    assert candidates.index(largest) < candidates.index(exchange)


def test_the_justification_no_longer_reads_as_a_rank() -> None:
    for candidate in report().ranked_dispersal_candidates:
        assert not candidate.justification.startswith("Rank "), candidate.justification
        assert "routed in" in candidate.justification


def test_the_score_is_still_in_the_payload_for_anything_that_reads_it() -> None:
    for candidate in report().ranked_dispersal_candidates:
        assert 0.0 <= candidate.score <= 0.99
