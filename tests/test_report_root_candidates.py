"""The report ranks suspects from the traced address, not from the first event.

The dispersal list took its root from the sender of the first decoded event. On
a scam case the first decoded event is usually the payment *into* the traced
wallet, so that sender is the counterparty: the traced wallet then ranked first
in its own dispersal list and every hop was measured from the wrong node.
"""

from __future__ import annotations

from app.models.schemas import DecodedTransferEvent
from app.services.graph_builder import GraphConstructionFactory
from app.services.reporting import UseCaseReportBuilder

TOKEN = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
ROOT = "0x1111111111111111111111111111111111111111"
SCAMMER = "0x9999999999999999999999999999999999999999"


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


def case_where_the_root_is_paid_first():
    """The traced wallet receives first, then disperses: the ordinary scam shape."""

    events = [event(SCAMMER, ROOT, 50_000.0, 100)]
    for index in range(6):
        events.append(event(ROOT, f"0x{index + 1:040x}", 8_000.0 - index * 500, 101 + index))
    return events


def report_for(events, **kwargs):
    graph = GraphConstructionFactory().build(events, max_depth=2)
    return UseCaseReportBuilder().build(graph, events, [], profile="incident_response", **kwargs)


def test_the_traced_wallet_is_not_one_of_its_own_dispersal_candidates() -> None:
    events = case_where_the_root_is_paid_first()
    report = report_for(events, root_target=ROOT)

    ranked = [candidate.address.lower() for candidate in report.ranked_dispersal_candidates]
    assert ranked, "the case has six recipients to rank"
    assert ROOT.lower() not in ranked


def test_hops_are_measured_from_the_traced_wallet() -> None:
    events = case_where_the_root_is_paid_first()
    report = report_for(events, root_target=ROOT)

    assert report.ranked_dispersal_candidates[0].hops == 1, "every recipient is one hop from the root"
    assert {candidate.hops for candidate in report.ranked_dispersal_candidates} == {1}


def test_without_a_root_the_first_sender_is_still_the_fallback() -> None:
    """The old behaviour, pinned: this is what the bug looked like."""

    events = case_where_the_root_is_paid_first()
    report = report_for(events)

    ranked = [candidate.address.lower() for candidate in report.ranked_dispersal_candidates]
    assert ROOT.lower() in ranked, "the caller must pass root_target; nothing else can supply it"
    top = report.ranked_dispersal_candidates[0]
    assert top.address.lower() == ROOT.lower(), "the traced wallet ranked first in its own dispersal list"
    assert top.score == 0.75
