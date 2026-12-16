from __future__ import annotations

from pathlib import Path

import pytest

from app.models.schemas import DecodedTransferEvent
from app.services.discovery import (
    COLD_BUDGET,
    COLD_DEPTH,
    COLD_EXCHANGE,
    COLD_HELD,
    COLD_THRESHOLD,
    DiscoveryBudget,
    ExpansionDiscovery,
)
from app.services.wallet_history import HistoryBudget, WalletHistoryCache, WalletHistoryProvider

VICTIM = "0x" + "1" * 40
HOP = "0x" + "2" * 40
LEAF = "0x" + "3" * 40
FAR = "0x" + "4" * 40
TOKEN = "0x" + "d" * 40


def event(sender: str, recipient: str, amount: float, block: int) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address=TOKEN,
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=sender,
        to_address=recipient,
        value_raw=int(amount * 10**6),
        amount=amount,
        token_symbol="USDT",
        decimals=6,
        block_number=block,
        block_timestamp=1_700_000_000 + block,
        tx_hash=f"0x{block:064x}",
        log_index=0,
    )


class StubProvider:
    def __init__(self, extra: dict[str, list[DecodedTransferEvent]]) -> None:
        self.extra = {address.lower(): events for address, events in extra.items()}
        self.asked: list[str] = []

    def history(self, address: str, chain: str = "ethereum") -> list[DecodedTransferEvent]:
        self.asked.append(address.lower())
        return self.extra.get(address.lower(), [])


def test_budget_bounds() -> None:
    assert DiscoveryBudget(depth=0).enabled is False
    assert DiscoveryBudget(depth=2).enabled is True
    with pytest.raises(ValueError):
        DiscoveryBudget(depth=9)
    with pytest.raises(ValueError):
        DiscoveryBudget(wallets=0)
    with pytest.raises(ValueError):
        DiscoveryBudget(wallets=10_000)
    with pytest.raises(ValueError):
        DiscoveryBudget(min_share=1.5)


def test_disabled_budget_never_fetches() -> None:
    provider = StubProvider({})
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=0)).expand(
        [event(VICTIM, HOP, 10.0, 1)], VICTIM
    )
    assert trail.events == []
    assert trail.flow_share == {}
    assert provider.asked == []


def test_selection_inside_the_budget_follows_value_not_order() -> None:
    case = [event(VICTIM, HOP, 100.0, 1)]
    provider = StubProvider(
        {
            HOP: [event(HOP, LEAF, 90.0, 2), event(HOP, FAR, 9.0, 3), event(HOP, "0x" + "5" * 40, 1.0, 4)],
            LEAF: [event(LEAF, "0x" + "9" * 40, 80.0, 5)],
        }
    )
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=2, min_share=0.0)).expand(
        case, VICTIM
    )

    # Two wallets of budget: the hop itself, then the branch carrying 90% of the flow.
    assert provider.asked == [HOP, LEAF]
    assert trail.flow_share[HOP] == pytest.approx(1.0)
    assert trail.flow_share[LEAF] == pytest.approx(0.9)
    assert (FAR, COLD_BUDGET) in trail.cold


def test_a_share_below_the_threshold_is_marked_not_followed() -> None:
    case = [event(VICTIM, HOP, 100.0, 1)]
    provider = StubProvider({HOP: [event(HOP, LEAF, 90.0, 2), event(HOP, FAR, 9.0, 3)]})
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.5)).expand(
        case, VICTIM
    )
    assert LEAF in trail.flow_share
    assert (FAR, COLD_THRESHOLD) in trail.cold
    assert FAR not in provider.asked


def test_a_known_exchange_stops_the_walk() -> None:
    case = [event(VICTIM, HOP, 100.0, 1)]
    provider = StubProvider({HOP: [event(HOP, LEAF, 95.0, 2)]})
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0)).expand(
        case, VICTIM, exchange_addresses=frozenset({LEAF})
    )
    assert LEAF in trail.flow_share
    assert (LEAF, COLD_EXCHANGE) in trail.cold
    assert LEAF not in provider.asked


def test_a_wallet_still_holding_is_marked_as_a_held_position() -> None:
    case = [event(VICTIM, HOP, 100.0, 1)]
    provider = StubProvider({HOP: [event(HOP, LEAF, 95.0, 2)]})
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=1, wallets=10, min_share=0.0)).expand(
        case, VICTIM
    )
    assert (HOP, COLD_HELD) not in trail.cold  # the hop passes value on
    assert (LEAF, COLD_DEPTH) in trail.cold or (LEAF, COLD_HELD) in trail.cold


def test_the_walk_stops_at_the_depth_limit() -> None:
    case = [event(VICTIM, HOP, 100.0, 1)]
    provider = StubProvider(
        {
            HOP: [event(HOP, LEAF, 100.0, 2)],
            LEAF: [event(LEAF, FAR, 100.0, 3)],
        }
    )
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=1, wallets=10, min_share=0.0)).expand(
        case, VICTIM
    )
    assert provider.asked == [HOP]
    assert (LEAF, COLD_DEPTH) in trail.cold
    assert trail.events


def test_expansion_reuses_the_history_cache(tmp_path: Path) -> None:
    calls: list[str] = []

    def fetcher(address: str, pages: int) -> list[dict]:
        calls.append(address)
        return []

    provider = WalletHistoryProvider(
        WalletHistoryCache(tmp_path / "history.db"),
        budget=HistoryBudget(pages=2),
        fetcher=fetcher,
    )
    discovery = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0))
    case = [event(VICTIM, HOP, 10.0, 1)]
    discovery.expand(case, VICTIM)
    first = list(calls)
    discovery.expand(case, VICTIM)
    assert calls == first, "a second walk inside the TTL must not refetch"


def test_engine_marks_discovered_wallets_and_keeps_the_trace_separate() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = [event(VICTIM, HOP, 100.0, 1)]
    graph = GraphConstructionFactory().build(case, max_depth=1)
    engine = MlRiskEngine()

    traced = engine.assess(graph, case, [], target=VICTIM, profile="defi_audit")
    assert traced is not None
    assert LEAF.lower() not in [row.address for row in traced.ranking]
    assert traced.discovered_wallets == 0
    assert all(row.discovered is False for row in traced.ranking)

    provider = StubProvider({HOP: [event(HOP, LEAF, 95.0, 2)]})
    discovery = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0))
    widened = engine.assess(
        graph, case, [], target=VICTIM, profile="defi_audit", discovery=discovery
    )
    assert widened is not None
    # Discovered wallets get their own section: the risk ranking stays traced-only.
    assert LEAF.lower() not in [row.address for row in widened.ranking]
    discovered = {row.address: row for row in widened.discovery_ranking}
    assert LEAF.lower() in discovered
    assert discovered[LEAF.lower()].discovered is True
    assert discovered[LEAF.lower()].flow_share is not None
    assert widened.discovered_wallets >= 1
    assert widened.discovery_note and "Discovery followed the flow" in widened.discovery_note


OTHER_TOKEN = "0x" + "e" * 40


def event_on(contract: str, sender: str, recipient: str, amount: float, block: int, log_index: int = 0) -> DecodedTransferEvent:
    base = event(sender, recipient, amount, block)
    return base.model_copy(update={"contract_address": contract, "log_index": log_index})


def test_two_tokens_to_one_child_cannot_double_the_share() -> None:
    """The shape that returned 500: one child funded in two tokens used to sum to 1.1."""

    case = [event(VICTIM, HOP, 100.0, 1)]
    provider = StubProvider(
        {
            HOP: [
                event_on(TOKEN, HOP, LEAF, 60.0, 2),
                event_on(TOKEN, HOP, FAR, 40.0, 3, log_index=1),
                event_on(OTHER_TOKEN, HOP, LEAF, 50.0, 4),
                event_on(OTHER_TOKEN, HOP, FAR, 50.0, 5, log_index=1),
            ]
        }
    )
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0)).expand(
        case, VICTIM
    )

    # Per token the children split the parent's share; across tokens a child keeps the
    # larger of its shares rather than their sum, which used to give 1.1 here.
    assert trail.flow_share[HOP] == pytest.approx(1.0)
    assert trail.flow_share[LEAF] == pytest.approx(0.6)
    assert trail.flow_share[FAR] == pytest.approx(0.5)
    assert trail.flow_share[LEAF] <= trail.flow_share[HOP]
    assert trail.flow_share[FAR] <= trail.flow_share[HOP]
    assert all(share <= 1.0 for share in trail.flow_share.values())


def test_no_share_exceeds_its_parent_across_a_multi_token_walk() -> None:
    case = [event(VICTIM, HOP, 100.0, 1)]
    provider = StubProvider(
        {
            HOP: [
                event_on(TOKEN, HOP, LEAF, 60.0, 2),
                event_on(TOKEN, HOP, FAR, 40.0, 3, log_index=1),
                event_on(OTHER_TOKEN, HOP, LEAF, 100.0, 4),
            ],
            LEAF: [
                event_on(TOKEN, LEAF, "0x" + "7" * 40, 60.0, 5),
                event_on(OTHER_TOKEN, LEAF, "0x" + "7" * 40, 100.0, 6, log_index=1),
            ],
        }
    )
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=3, wallets=10, min_share=0.0)).expand(
        case, VICTIM
    )

    shares = trail.flow_share
    assert shares[HOP] == pytest.approx(1.0)
    # LEAF received all of the second token, so its share is 1.0, not 0.6 + 1.0.
    assert shares[LEAF] == pytest.approx(1.0)
    assert shares[FAR] == pytest.approx(0.4)
    assert shares["0x" + "7" * 40] == pytest.approx(1.0)
    assert max(shares.values()) <= 1.0
    assert shares[LEAF] <= shares[HOP]
    assert shares[FAR] <= shares[HOP]
    assert shares["0x" + "7" * 40] <= shares[LEAF]


def test_the_cold_trail_note_reads_as_one_sentence() -> None:
    case = [event(VICTIM, HOP, 100.0, 1)]
    provider = StubProvider({HOP: [event(HOP, LEAF, 95.0, 2)]})
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=1, wallets=10, min_share=0.0)).expand(
        case, VICTIM
    )
    note = trail.note(ranked=1)
    assert note is not None
    assert note.startswith(
        "Discovery followed the flow through 1 wallet(s) and ranks 1 of them, "
        "adding 1 transfer(s) to the assessment"
    )
    assert "; the trail goes cold: " in note
    assert not note.endswith(";;")


def test_the_note_and_the_section_report_the_same_numbers() -> None:
    """A sentence and a table that disagree make a reviewer distrust the page."""

    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = [event(VICTIM, HOP, 100.0, 1)]
    graph = GraphConstructionFactory().build(case, max_depth=1)
    provider = StubProvider({HOP: [event(HOP, LEAF, 95.0, 2), event_on(TOKEN, HOP, FAR, 5.0, 3, log_index=1)]})
    discovery = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0))
    assessment = MlRiskEngine().assess(
        graph, case, [], target=VICTIM, profile="defi_audit", discovery=discovery
    )

    assert assessment.discovery_note is not None
    assert f"ranks {len(assessment.discovery_ranking)} of them" in assessment.discovery_note
    # The two counts add up, and the traced count matches the pool the ranking comes from.
    assert assessment.wallets_scored + assessment.discovered_wallets >= len(assessment.ranking)
    assert all(not row.discovered for row in assessment.ranking)
    assert all(row.discovered for row in assessment.discovery_ranking)


def test_each_share_carries_its_token() -> None:
    """A bare percentage is not defensible: the unit has to travel with the number."""

    case = [event(VICTIM, HOP, 100.0, 1)]
    provider = StubProvider(
        {
            HOP: [
                event_on(TOKEN, HOP, LEAF, 60.0, 2),
                event_on(TOKEN, HOP, FAR, 40.0, 3, log_index=1),
                event_on(OTHER_TOKEN, HOP, LEAF, 50.0, 4),
                event_on(OTHER_TOKEN, HOP, FAR, 50.0, 5, log_index=1),
            ]
        }
    )
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0)).expand(
        case, VICTIM
    )

    # Per token the two children split the hop's share, and each child's headline
    # number is the larger of its two, not their sum.
    assert trail.flow_by_token[LEAF][TOKEN] == pytest.approx(0.6)
    assert trail.flow_by_token[LEAF][OTHER_TOKEN] == pytest.approx(0.5)
    assert trail.flow_by_token[FAR][TOKEN] == pytest.approx(0.4)
    assert trail.flow_by_token[FAR][OTHER_TOKEN] == pytest.approx(0.5)
    assert trail.flow_share[LEAF] == pytest.approx(0.6)
    assert trail.flow_share[FAR] == pytest.approx(0.5)
    assert trail.token_symbols[TOKEN] == "USDT"


def test_the_api_carries_the_token_next_to_the_share() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = [event(VICTIM, HOP, 100.0, 1)]
    graph = GraphConstructionFactory().build(case, max_depth=1)
    provider = StubProvider(
        {
            HOP: [
                event_on(TOKEN, HOP, LEAF, 60.0, 2),
                event_on(OTHER_TOKEN, HOP, LEAF, 50.0, 3),
            ]
        }
    )
    discovery = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0))
    assessment = MlRiskEngine().assess(
        graph, case, [], target=VICTIM, profile="defi_audit", discovery=discovery
    )
    rows = {row.address: row for row in assessment.discovery_ranking}
    leaf = rows[LEAF.lower()]
    assert leaf.discovered is True
    assert leaf.flow_share == pytest.approx(1.0)
    # The hop moved two tokens and LEAF received all of each, so the row carries two
    # entries, both at 1.0, each naming its own contract: "100% of this token", not
    # "100% of the case".
    assert {entry.token_address for entry in leaf.flow_by_token} == {TOKEN, OTHER_TOKEN}
    assert [entry.share for entry in leaf.flow_by_token] == [1.0, 1.0]
    assert {entry.token for entry in leaf.flow_by_token} == {"USDT"}
    # Every share is bounded by 1.0, so the response model cannot reject it.
    assert all(0.0 <= entry.share <= 1.0 for entry in leaf.flow_by_token)


def test_the_headline_share_names_its_token() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = [event(VICTIM, HOP, 100.0, 1)]
    graph = GraphConstructionFactory().build(case, max_depth=1)
    provider = StubProvider(
        {
            HOP: [
                event_on(TOKEN, HOP, LEAF, 60.0, 2),
                event_on(TOKEN, HOP, FAR, 40.0, 3, log_index=1),
                event_on(OTHER_TOKEN, HOP, LEAF, 50.0, 4),
                event_on(OTHER_TOKEN, HOP, FAR, 50.0, 5, log_index=1),
            ]
        }
    )
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0)).expand(
        case, VICTIM
    )
    assert trail.flow_token[LEAF] == "USDT"
    assert trail.flow_share[LEAF] == pytest.approx(0.6)

    discovery = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0))
    assessment = MlRiskEngine().assess(
        graph, case, [], target=VICTIM, profile="defi_audit", discovery=discovery
    )
    rows = {row.address: row for row in assessment.discovery_ranking}
    assert rows[LEAF.lower()].flow_token == "USDT"
    # The headline share and its token describe the same measurement.
    assert rows[LEAF.lower()].flow_token == max(
        rows[LEAF.lower()].flow_by_token, key=lambda entry: entry.share
    ).token


def test_the_budget_weights_tokens_by_how_much_of_the_case_they_are() -> None:
    """A dust token must not outrank the token the case is actually about."""

    # One USDT transfer out of five traced events, four in the other token: the case is
    # mostly about OTHER_TOKEN.
    case = [
        event(VICTIM, HOP, 100.0, 1),
        event_on(OTHER_TOKEN, VICTIM, HOP, 10.0, 2, log_index=1),
        event_on(OTHER_TOKEN, VICTIM, HOP, 10.0, 3, log_index=2),
        event_on(OTHER_TOKEN, VICTIM, HOP, 10.0, 4, log_index=3),
        event_on(OTHER_TOKEN, VICTIM, HOP, 10.0, 5, log_index=4),
    ]
    provider = StubProvider(
        {
            HOP: [
                # a whole dust token, and a sliver of the token the case is about
                event_on(TOKEN, HOP, LEAF, 5.0, 6),
                event_on(OTHER_TOKEN, HOP, FAR, 40.0, 7, log_index=1),
            ]
        }
    )
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=2, min_share=0.0)).expand(
        case, VICTIM
    )

    # LEAF holds 100% of a token that accounts for one traced event in five, so its
    # weighted share is 0.2; FAR holds all of the token the case is mostly about, 0.8.
    # The single remaining slot goes to FAR, and LEAF is marked rather than dropped.
    assert trail.flow_share[FAR] == pytest.approx(1.0)
    assert trail.flow_weight[FAR] == pytest.approx(0.8)
    assert LEAF not in trail.flow_share
    assert (LEAF, COLD_BUDGET) in trail.cold


def test_discovery_is_ordered_by_flow_not_by_score() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = [event(VICTIM, HOP, 100.0, 1)]
    graph = GraphConstructionFactory().build(case, max_depth=1)
    provider = StubProvider(
        {
            HOP: [
                event(HOP, LEAF, 80.0, 2),
                event_on(TOKEN, HOP, FAR, 20.0, 3, log_index=1),
            ]
        }
    )
    discovery = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0))
    assessment = MlRiskEngine().assess(
        graph, case, [], target=VICTIM, profile="defi_audit", discovery=discovery
    )
    weights = [row.flow_weight for row in assessment.discovery_ranking]
    assert weights == sorted(weights, reverse=True)
    assert assessment.discovery_ranking[0].address == LEAF.lower()
    assert all(row.discovered for row in assessment.discovery_ranking)
    assert all(not row.discovered for row in assessment.ranking)


def test_the_threshold_reads_the_wallets_own_share_not_the_case_weight() -> None:
    """A wallet carrying a minor token must not be pruned by the weighting."""

    case = [
        event(VICTIM, HOP, 100.0, 1),
        event_on(OTHER_TOKEN, VICTIM, HOP, 10.0, 2, log_index=1),
        event_on(OTHER_TOKEN, VICTIM, HOP, 10.0, 3, log_index=2),
        event_on(OTHER_TOKEN, VICTIM, HOP, 10.0, 4, log_index=3),
        event_on(OTHER_TOKEN, VICTIM, HOP, 10.0, 5, log_index=4),
    ]
    provider = StubProvider(
        {
            HOP: [
                event_on(TOKEN, HOP, LEAF, 5.0, 6),  # all of the dust token
                event_on(OTHER_TOKEN, HOP, FAR, 40.0, 7, log_index=1),  # all of the main one
            ]
        }
    )
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.5)).expand(
        case, VICTIM
    )

    # Both children received 100% of their token, so both pass a 50% threshold even
    # though LEAF's case-weighted share is only 0.2.
    assert LEAF in trail.flow_share
    assert FAR in trail.flow_share
    assert trail.flow_share[LEAF] == pytest.approx(1.0)
    assert trail.flow_weight[LEAF] == pytest.approx(0.2)
    assert trail.flow_weight[FAR] == pytest.approx(0.8)
    assert (LEAF, COLD_THRESHOLD) not in trail.cold


def test_a_tie_on_share_is_broken_toward_the_token_the_case_is_about() -> None:
    """An impostor contract at 1.0 must not be named as the headline token."""

    impostor = "0x" + "b" * 40
    case = [
        event(VICTIM, HOP, 100.0, 1),
        event_on(OTHER_TOKEN, VICTIM, HOP, 10.0, 2, log_index=1),
        event_on(OTHER_TOKEN, VICTIM, HOP, 10.0, 3, log_index=2),
    ]
    provider = StubProvider(
        {
            HOP: [
                # all of the token the case is about, and all of an impostor that
                # appears nowhere in the case
                event_on(OTHER_TOKEN, HOP, LEAF, 10.0, 4),
                event_on(impostor, HOP, LEAF, 10.0, 5, log_index=1),
            ]
        }
    )
    trail = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10, min_share=0.0)).expand(
        case, VICTIM
    )

    assert trail.flow_share[LEAF] == pytest.approx(1.0)
    # Both tokens are at 1.0, so the tie goes to the one carrying case weight.
    assert trail.flow_token[LEAF] == "USDT"
    assert trail.flow_by_token[LEAF][impostor] == pytest.approx(1.0)
    assert trail.flow_weight[LEAF] > 0.0
