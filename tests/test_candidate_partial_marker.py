"""A value card that quotes a cut transfer list has to say the total is partial.

The card is the number an investigator quotes in a report. The warning panel and
the finding on the same wallet already said the wallet's totals were partial, but
the card did not, so the same figure read as a total in one place and as a
partial in another.
"""

from __future__ import annotations

from app.models.schemas import DecodedTransferEvent
from app.services.graph_builder import GraphConstructionFactory
from app.services.reporting import UseCaseReportBuilder

TOKEN = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
ROOT = "0x1111111111111111111111111111111111111111"
CUT = "0x00000000000000000000000000000000000000a1"
WHOLE = "0x00000000000000000000000000000000000000a2"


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
    return [
        event(ROOT, CUT, 207_545.11, 100),
        event(ROOT, WHOLE, 40_000.0, 101),
        event(ROOT, "0x00000000000000000000000000000000000000a3", 5_000.0, 102),
        event(ROOT, "0x00000000000000000000000000000000000000a4", 2_000.0, 103),
        event(ROOT, "0x00000000000000000000000000000000000000a5", 1_000.0, 104),
    ]


def report(partial_wallets=frozenset()):
    events = case()
    graph = GraphConstructionFactory().build(events, max_depth=2)
    return UseCaseReportBuilder().build(
        graph,
        events,
        [],
        profile="incident_response",
        root_target=ROOT,
        partial_wallets=partial_wallets,
    )


def test_a_truncated_wallet_carries_the_marker_on_its_card() -> None:
    candidates = {c.address.lower(): c for c in report(frozenset({CUT.lower()})).ranked_dispersal_candidates}
    assert candidates[CUT.lower()].partial is True
    assert "partial" in (candidates[CUT.lower()].partial_note or "").lower()
    assert candidates[WHOLE.lower()].partial is False
    assert candidates[WHOLE.lower()].partial_note is None


def test_no_truncation_means_no_marker_anywhere() -> None:
    assert not any(candidate.partial for candidate in report().ranked_dispersal_candidates)


def test_the_marker_uses_the_same_words_as_a_finding() -> None:
    """One vocabulary for partial data, not a second one for this card."""

    from app.services.heuristics import PARTIAL_NOTE

    candidates = report(frozenset({CUT.lower()})).ranked_dispersal_candidates
    note = next(c.partial_note for c in candidates if c.partial)
    assert note == PARTIAL_NOTE
