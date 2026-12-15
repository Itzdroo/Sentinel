from __future__ import annotations

from app.models.schemas import DecodedTransferEvent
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
