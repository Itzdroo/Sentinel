from __future__ import annotations

from app.models.schemas import AnomalyFinding, DecodedTransferEvent
from app.services.graph_builder import GraphConstructionFactory
from app.services.reporting import UseCaseReportBuilder


VICTIM = "0x1111111111111111111111111111111111111111"
RECIPIENTS = [f"0x{index:040x}" for index in range(2, 9)]
TOKEN = "0x3333333333333333333333333333333333333333"


def event(sender: str, recipient: str, block: int) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address=TOKEN,
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=sender,
        to_address=recipient,
        value_raw=10_000_000,
        amount=10.0,
        token_symbol="USDT",
        decimals=6,
        block_number=block,
        block_timestamp=1_700_000_000 + block,
        tx_hash=f"0x{block:064x}",
        log_index=0,
    )


def fixture():
    events = [event(VICTIM, recipient, index + 1) for index, recipient in enumerate(RECIPIENTS)]
    return GraphConstructionFactory().build(events, max_depth=1), events


def test_incident_response_keeps_the_root_out_of_role_detection() -> None:
    graph, events = fixture()
    report = UseCaseReportBuilder().build(graph, events, [], profile="incident_response", root_target=VICTIM)
    assert all(role.address.lower() != VICTIM.lower() for role in report.protocol_roles)


def test_root_roles_are_detected_when_the_profile_does_not_exclude_it() -> None:
    graph, events = fixture()
    builder = UseCaseReportBuilder()
    roles = builder.detect_protocol_roles(graph, events)
    assert [role.role for role in roles if role.address.lower() == VICTIM.lower()] == ["dispersal_hub"]


# -- recommended actions follow the case, not a template -------------------
def test_thin_case_does_not_recommend_escalating_findings_it_does_not_have() -> None:
    graph, events = fixture()
    report = UseCaseReportBuilder().build(graph, events, [], profile="incident_response", root_target=VICTIM)
    actions = " ".join(report.recommended_actions).lower()
    assert "no rule finding fired" in actions
    assert "high-severity path" not in actions
    assert "no exchange candidate appeared" in actions
    # The procedural steps still stand on any case.
    assert any("export the report payload" in action.lower() for action in report.recommended_actions)


def test_high_severity_findings_are_named_with_their_count() -> None:
    graph, events = fixture()
    finding = AnomalyFinding(
        type="peeling_chain",
        severity="high",
        node=RECIPIENTS[0],
        description="peel",
        path=[VICTIM, RECIPIENTS[0]],
        evidence={},
    )
    report = UseCaseReportBuilder().build(
        graph, events, [finding], profile="incident_response", root_target=VICTIM
    )
    actions = " ".join(report.recommended_actions)
    assert "1 high-severity path(s)" in actions
    assert "No rule finding fired" not in actions


def test_medium_only_case_says_so_instead_of_escalating() -> None:
    graph, events = fixture()
    finding = AnomalyFinding(
        type="splitter_mixer",
        severity="medium",
        node=VICTIM,
        description="fan out",
        path=[VICTIM],
        evidence={},
    )
    report = UseCaseReportBuilder().build(
        graph, events, [finding], profile="incident_response", root_target=VICTIM
    )
    actions = " ".join(report.recommended_actions)
    assert "No high-severity finding fired" in actions
    assert "high-severity path(s) for exchange" not in actions


def test_a_case_with_no_transfers_says_what_to_check() -> None:
    graph = GraphConstructionFactory().build([], max_depth=1)
    for profile in ("incident_response", "defi_audit", "compliance_reporting"):
        report = UseCaseReportBuilder().build(graph, [], [], profile=profile)
        assert len(report.recommended_actions) == 1
        assert "No transfer was decoded" in report.recommended_actions[0]


def test_compliance_actions_do_not_flag_touchpoints_that_are_not_there() -> None:
    graph, events = fixture()
    report = UseCaseReportBuilder().build(graph, events, [], profile="compliance_reporting")
    actions = " ".join(report.recommended_actions).lower()
    assert "no heuristic finding fired" in actions
    assert "flag the" not in actions
