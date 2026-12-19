from __future__ import annotations

import pytest

from app.models.schemas import DecodedTransferEvent
from app.services.graph_builder import GraphConstructionFactory
from app.services.ml.engine import MODEL_PATH, MlRiskEngine
from app.services.ml.exit_hop import resolve_exit_hop
from app.services.ml.features import FEATURE_NAMES, build_profiles
from app.services.ml.model import RiskModel


VICTIM = "0x1111111111111111111111111111111111111111"
EXCHANGE = "0x2222222222222222222222222222222222222222"
TOKEN = "0x3333333333333333333333333333333333333333"
HOP = "0x4444444444444444444444444444444444444444"
LEAF_A = "0x5555555555555555555555555555555555555555"
LEAF_B = "0x6666666666666666666666666666666666666666"


def event(sender: str, recipient: str, amount: float, block: int, log_index: int = 0, contract: str = TOKEN) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address=contract,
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
        log_index=log_index,
    )


def peeling_case() -> list[DecodedTransferEvent]:
    return [
        event(VICTIM, EXCHANGE, 5, 1),
        event(VICTIM, HOP, 100, 2),
        event(HOP, LEAF_A, 95, 3),
        event(HOP, LEAF_B, 90, 3, log_index=1),
    ]


def test_exit_hop_skips_exchange_and_token_contract() -> None:
    events = [
        event(VICTIM, EXCHANGE, 5, 1),
        event(VICTIM, TOKEN, 1, 2),
        event(VICTIM, HOP, 100, 3),
        event(HOP, LEAF_A, 95, 4),
    ]
    hop = resolve_exit_hop(events, target=VICTIM, exchange_addresses=frozenset({EXCHANGE}))
    assert hop is not None
    assert hop.address == HOP
    assert hop.tx_hash == f"0x{3:064x}"
    assert hop.skipped_addresses == [EXCHANGE, TOKEN]


def test_exit_hop_is_none_without_outgoing_transfers() -> None:
    events = [event(LEAF_A, VICTIM, 10, 1)]
    assert resolve_exit_hop(events, target=VICTIM) is None


def test_features_describe_the_hop_wallet() -> None:
    profiles = build_profiles(peeling_case())
    hop = profiles[HOP.lower()]
    assert hop.total_in == pytest.approx(100)
    assert hop.total_out == pytest.approx(185)
    assert hop.features["max_fanout"] == 2
    assert hop.features["one_off_counterparty_ratio"] == 1.0
    assert hop.features["out_in_ratio"] == pytest.approx(1.85)
    assert set(hop.features) == set(FEATURE_NAMES)


def test_features_handle_a_wallet_with_no_outgoing_transfers() -> None:
    profiles = build_profiles([event(VICTIM, HOP, 10, 1)])
    leaf = profiles[HOP.lower()]
    assert leaf.features["out_in_ratio"] == 0.0
    assert leaf.features["max_fanout"] == 0
    assert leaf.features["activity_volume"] > 0


def test_shipped_model_scores_and_explains() -> None:
    model = RiskModel.load(MODEL_PATH)
    probability, drivers = model.score({name: 0.0 for name in FEATURE_NAMES})
    assert 0.0 <= probability <= 1.0
    assert [abs(driver.contribution) for driver in drivers] == sorted(
        (abs(driver.contribution) for driver in drivers), reverse=True
    )
    logit = model.intercept + sum(driver.contribution for driver in drivers)
    assert 1.0 / (1.0 + pow(2.718281828459045, -logit)) == pytest.approx(probability, abs=1e-4)


def test_engine_ranks_wallets_downstream_of_the_exit_hop() -> None:
    events = peeling_case()
    graph = GraphConstructionFactory().build(events, max_depth=1)
    assessment = MlRiskEngine().assess(
        graph,
        events,
        [],
        target=VICTIM,
        exchange_addresses=frozenset({EXCHANGE}),
    )
    assert assessment is not None
    assert assessment.exit_hop is not None
    assert assessment.exit_hop.address == HOP
    ranked = [row.address for row in assessment.ranking]
    # The exit hop is reported once, at the top of the assessment, not ranked again.
    assert HOP.lower() not in ranked
    assert VICTIM not in ranked
    assert EXCHANGE.lower() not in ranked
    assert TOKEN.lower() not in ranked
    # Both leaves only receive inside this window, so neither carries a score.
    # Ranking them would put the same low number on both and read as clearance.
    assert ranked == []
    assert {row.address for row in assessment.recipients} == {LEAF_A.lower(), LEAF_B.lower()}
    assert "without a score" in assessment.note


def test_a_single_receipt_is_listed_but_never_scored() -> None:
    events = peeling_case()
    graph = GraphConstructionFactory().build(events, max_depth=1)
    assessment = MlRiskEngine().assess(
        graph, events, [], target=VICTIM, exchange_addresses=frozenset({EXCHANGE})
    )
    assert assessment is not None
    recipients = {row.address: row for row in assessment.recipients}
    assert LEAF_A.lower() in recipients
    leaf = recipients[LEAF_A.lower()]
    assert leaf.received_from.lower() == HOP
    assert leaf.amount == 95
    assert leaf.token_symbol == "USDT"
    assert leaf.block_number == 3
    assert leaf.hops_from_exit_hop == 1


def test_identical_scores_are_declared_in_the_note() -> None:
    # Two wallets with the same shape - one receipt in, one equal-value send out
    # - carry the same feature vector and therefore the same score. The note has
    # to say the order among them is alphabetical rather than a ranking.
    hop_a = "0x7777777777777777777777777777777777777777"
    hop_b = "0x8888888888888888888888888888888888888888"
    events = [
        event(VICTIM, HOP, 200, 1),
        event(HOP, hop_a, 100, 2),
        event(HOP, hop_b, 100, 2, log_index=1),
        event(hop_a, LEAF_A, 100, 3),
        event(hop_b, LEAF_B, 100, 3, log_index=1),
    ]
    graph = GraphConstructionFactory().build(events, max_depth=1)
    assessment = MlRiskEngine().assess(graph, events, [], target=VICTIM, profile="defi_audit")
    assert assessment is not None
    scores = [row.score for row in assessment.ranking]
    assert len(scores) >= 2
    assert len(set(scores)) < len(scores)
    assert "alphabetical" in assessment.note


def test_engine_survives_an_empty_case() -> None:
    assessment = MlRiskEngine().assess(GraphConstructionFactory().build([], max_depth=1), [], [], target=VICTIM)
    assert assessment is not None
    assert assessment.exit_hop is None
    assert assessment.ranking == []
    assert assessment.wallets_scored == 0


def test_root_is_scored_for_an_audit_profile_only() -> None:
    events = peeling_case()
    graph = GraphConstructionFactory().build(events, max_depth=1)
    engine = MlRiskEngine()

    incident = engine.assess(graph, events, [], target=VICTIM, profile="incident_response")
    audit = engine.assess(graph, events, [], target=VICTIM, profile="defi_audit")

    assert VICTIM.lower() not in [row.address for row in incident.ranking]
    assert VICTIM.lower() in [row.address for row in audit.ranking]


def test_the_recipient_list_is_capped_and_the_total_is_kept() -> None:
    # A depth-1 star on a busy chain is thousands of single-receipt wallets. The
    # response carries a readable slice of them and the true count, not the lot.
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MAX_RECIPIENTS, MlRiskEngine

    target = "0x" + "1" * 40
    events = [event(target, "0x" + f"{i:040x}", 1.0 + i, 5) for i in range(1, MAX_RECIPIENTS + 10)]
    graph = GraphConstructionFactory().build(events, max_depth=1)
    assessment = MlRiskEngine().assess(graph, events, [], target=target, profile="defi_audit")
    assert assessment is not None
    assert len(assessment.recipients) == MAX_RECIPIENTS
    # One of them is the exit hop, reported at the top rather than as a recipient.
    assert assessment.recipients_total == len(events) - 1
    assert "largest of" in assessment.note


def test_a_tie_reports_the_wallets_in_it_not_the_rows_beyond_the_first() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    siblings = ["0x" + c * 40 for c in ("7", "8", "9")]
    leaves = ["0x" + c * 40 for c in ("a", "b", "c")]
    events = [event(VICTIM, HOP, 200, 1)]
    for index, sibling in enumerate(siblings):
        events.append(event(HOP, sibling, 100, 2, log_index=index))
        events.append(event(sibling, leaves[index], 100, 3, log_index=index))
    graph = GraphConstructionFactory().build(events, max_depth=1)
    assessment = MlRiskEngine().assess(graph, events, [], target=VICTIM, profile="defi_audit")
    assert assessment is not None
    scores = [row.score for row in assessment.ranking]
    assert len(scores) == len(set(scores)) + 2, "three siblings must share one score"
    # Three wallets are tied, in one group: not two, which is what counting the
    # rows beyond the first of the group would give.
    assert "3 wallet(s), in one group, share an identical score" in assessment.note


def test_no_tie_means_no_tie_sentence() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    hop_a, hop_b = "0x" + "7" * 40, "0x" + "8" * 40
    events = [
        event(VICTIM, hop_a, 100, 1),
        event(VICTIM, hop_b, 37, 2),
        event(hop_a, LEAF_A, 100, 3),
        event(hop_b, LEAF_B, 37, 4),
    ]
    graph = GraphConstructionFactory().build(events, max_depth=1)
    assessment = MlRiskEngine().assess(graph, events, [], target=VICTIM, profile="defi_audit")
    assert assessment is not None
    assert "share an identical score" not in assessment.note
