from __future__ import annotations

from app.models.schemas import (
    AnalysisMetadata,
    AnomalyFinding,
    GraphLink,
    GraphNode,
    SankeyPayload,
    UseCaseReport,
)
from app.services.complaint import ExchangeRegistry, build_complaint_package

from conftest import ADDR, address, tx

EXCHANGE = address("exch")
VICTIM = ADDR
HOP = address("hop1")


def payload_with_exchange() -> SankeyPayload:
    nodes = [
        GraphNode(id=VICTIM, label="Victim wallet"),
        GraphNode(id=HOP, label="Hop wallet"),
        GraphNode(id=EXCHANGE, label="Exchange hot wallet", role="exchange_candidate", tx_hashes=[tx("ev1"), tx("ev2")]),
    ]
    links = [
        GraphLink(source=0, target=1, value=10.0, tx_hash=tx("ev1"), token="USDT", timestamp=1_700_000_100),
        GraphLink(source=1, target=2, value=9.5, tx_hash=tx("ev2"), token="USDT", timestamp=1_700_000_200),
    ]
    anomalies = [
        AnomalyFinding(
            type="peeling_chain",
            severity="high",
            description="Sequential >90% forward transfers to new addresses detected",
            node=VICTIM,
            path=[VICTIM, HOP, EXCHANGE],
            tx_hashes=[tx("ev1"), tx("ev2")],
        )
    ]
    report = UseCaseReport(profile="incident_response", title="t", summary="s")
    metadata = AnalysisMetadata(
        chain="ethereum",
        target=VICTIM,
        target_type="address",
        analysis_profile="incident_response",
        from_block=100,
        to_block=200,
        max_depth=2,
        raw_log_count=2,
        decoded_event_count=2,
        graph_node_count=3,
        graph_link_count=2,
    )
    return SankeyPayload(nodes=nodes, links=links, anomalies=anomalies, report=report, metadata=metadata)


def test_package_contains_all_sections():
    package = build_complaint_package(
        payload_with_exchange(),
        complainant_name="Test Victim",
        complaint_reference="FIR-123",
        now=1_800_000_000,
    )
    assert package.chain == "ethereum"
    assert package.generated_at == 1_800_000_000
    # plain-language summary: multi-line narrative
    assert 5 <= len(package.plain_language_summary) <= 15
    assert any("Victim" not in line for line in package.plain_language_summary)
    # timeline sorted by time
    assert [e.timestamp for e in package.timeline] == [1_700_000_100, 1_700_000_200]
    # suspected wallets exclude the target itself
    assert package.suspected_wallets == [HOP, EXCHANGE]
    # exchange touchpoint + freeze draft
    assert len(package.exchange_touchpoints) == 1
    assert package.exchange_touchpoints[0].address == EXCHANGE
    assert len(package.freeze_requests) == 1
    draft = package.freeze_requests[0]
    assert "FIR-123" in draft.body
    assert "Test Victim" in draft.body
    assert draft.evidence_tx_hashes == [tx("ev1"), tx("ev2")]
    assert any("freeze request" in action for action in package.recommended_actions)
    assert package.findings_summary[0].startswith("peeling_chain (high)")


def test_registry_names_exchange(tmp_path):
    registry_file = tmp_path / "exchanges.json"
    registry_file.write_text(
        '{"exchanges": [{"name": "ExampleExchange", "chain": "ethereum", "addresses": ["' + EXCHANGE + '"]}]}'
    )
    registry = ExchangeRegistry(registry_file)
    package = build_complaint_package(payload_with_exchange(), registry=registry)
    assert package.exchange_touchpoints[0].exchange_name == "ExampleExchange"
    assert "ExampleExchange" in package.freeze_requests[0].body


def test_empty_registry_and_no_exchange(tmp_path):
    registry = ExchangeRegistry(tmp_path / "missing.json")
    assert registry.name_for("ethereum", EXCHANGE) is None
    payload = payload_with_exchange()
    payload.nodes[2].role = None  # no longer exchange-like
    package = build_complaint_package(payload, registry=registry)
    assert package.exchange_touchpoints == []
    assert package.freeze_requests == []
    assert any("No exchange" in line for line in package.plain_language_summary)
