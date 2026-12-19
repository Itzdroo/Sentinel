"""How much of a case the fetch actually reached.

Every provenance claim depends on this. If half a case's value enters from
wallets whose own inflow was never fetched, then no statement below that depth
can be made, and a report that omits the number is overstating what it knows.

Two things are reported:

* the wallets that were seen but never queried, and how much of the root's
  inflow comes from them;
* every address whose transfer list was cut short, with what the cut left out.

The transfer lists are cut by value, not by time, so a big exit is never the
row that gets dropped. What remains is a partial total, and it is reported as
partial rather than passed off as complete.
"""

from __future__ import annotations

from typing import Any, Iterable

from app.models.schemas import DecodedTransferEvent, TraceCoverage, TransferCoverage

_REASONS = {"value_cap", "page_budget"}


def build_coverage(
    result: Any,
    events: Iterable[DecodedTransferEvent],
    *,
    root: str,
) -> TraceCoverage:
    """Coverage for one trace, from the ingestion result and its decoded events."""

    events = list(events)
    queried = {str(address).lower() for address in getattr(result, "queried_addresses", set())}
    discovered = {str(address).lower() for address in getattr(result, "discovered_addresses", set())}
    root_key = root.lower()

    root_inflow = 0.0
    unproven_inflow = 0.0
    for event in events:
        if event.to_address.lower() != root_key:
            continue
        root_inflow += event.amount
        if event.from_address.lower() not in queried:
            unproven_inflow += event.amount

    truncated: list[TransferCoverage] = []
    for item in getattr(result, "truncations", []) or []:
        reason = str(getattr(item, "reason", "value_cap"))
        truncated.append(
            TransferCoverage(
                address=str(getattr(item, "address", "")),
                reason=reason if reason in _REASONS else "value_cap",
                total_rows=int(getattr(item, "total_rows", 0) or 0),
                kept_rows=int(getattr(item, "kept_rows", 0) or 0),
                dropped_rows=int(getattr(item, "dropped_rows", 0) or 0),
                dropped_value=getattr(item, "dropped_value", None),
                largest_dropped_value=getattr(item, "largest_dropped_value", None),
                token_symbol=getattr(item, "token_symbol", None),
            )
        )

    not_queried = max(0, len(discovered - queried))
    return TraceCoverage(
        requested_depth=int(getattr(result, "requested_depth", 0) or 0),
        depth_reached=int(getattr(result, "depth_reached", 0) or 0),
        wallets_discovered=len(discovered),
        wallets_queried=len(queried),
        wallets_not_queried=not_queried,
        inflow_from_unqueried_wallets=round(unproven_inflow, 6),
        inflow_from_unqueried_share=round(min(1.0, unproven_inflow / root_inflow), 6) if root_inflow else 0.0,
        truncated=truncated,
    )
