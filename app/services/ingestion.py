from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.models.schemas import AnalyzeRequest
from app.services.web3_client import EthereumClient


@dataclass
class IngestionResult:
    raw_logs: list[dict[str, Any]]
    warnings: list[str] = field(default_factory=list)
    # Coverage bookkeeping: who we asked the chain about, who we merely saw.
    queried_addresses: set[str] = field(default_factory=set)
    discovered_addresses: set[str] = field(default_factory=set)
    depth_reached: int = 0
    requested_depth: int = 0
    from_block: int = 0
    to_block: int = 0
    to_block_is_head: bool = False
    truncations: list[Any] = field(default_factory=list)


class IngestionEngine:
    def fetch(self, request: AnalyzeRequest, client: EthereumClient) -> IngestionResult:
        requested_to_block = request.to_block
        from_block, to_block = client.resolve_block_range(request.from_block, requested_to_block)
        range_warnings: list[str] = []
        cap = client.max_block_range
        requested = to_block - from_block + 1
        to_block_is_head = requested_to_block == "latest"
        if requested > cap:
            # Wide ranges make free-tier RPC providers reject the log fetch.
            # Clamp to a safe window and tell the user instead of failing.
            range_warnings.append(
                f"Block range capped to {cap} blocks per analysis on this deployment "
                f"(requested {requested}). Adjust From/To block to scan a different window."
            )
            to_block = from_block + cap - 1
            # A clamped window stops short of the head block, which matters for
            # conservation: a balance read now would include later transfers.
            to_block_is_head = False
        if request.target_type == "transaction":
            logs = client.get_transfer_logs_for_transaction(request.target)
            for log in logs:
                log["analysisDepth"] = 0
            target_key = _address_key(client, request.target)
            return IngestionResult(
                raw_logs=logs,
                warnings=_client_warnings(client),
                queried_addresses={target_key},
                discovered_addresses={target_key},
                from_block=from_block,
                to_block=to_block,
                to_block_is_head=to_block_is_head,
                truncations=_client_truncations(client),
            )
        result = self._trace_address(
            client=client,
            root_address=request.target,
            from_block=from_block,
            to_block=to_block,
            max_depth=min(request.max_depth, 4),
            max_logs=request.max_total_logs or client.settings.max_total_logs,
        )
        result.warnings = range_warnings + result.warnings + _client_warnings(client)
        result.from_block = from_block
        result.to_block = to_block
        result.requested_depth = min(request.max_depth, 4)
        result.to_block_is_head = to_block_is_head
        result.truncations = _client_truncations(client)
        return result

    def _trace_address(
        self,
        *,
        client: EthereumClient,
        root_address: str,
        from_block: int,
        to_block: int,
        max_depth: int,
        max_logs: int,
    ) -> IngestionResult:
        """Breadth-first walk out from the root, one depth level at a time.

        Each level is fetched in full, then the next level is chosen by value:
        when the address budget cannot cover every counterparty, the wallets
        carrying the most value are the ones kept. The previous version walked a
        plain queue and stopped wherever the budget ran out, which dropped the
        branch that mattered whenever it happened to be queued last.
        """

        root = client.normalize_address(root_address)
        budget = max(1, int(client.max_trace_addresses))
        seen_addresses: set[str] = set()
        queued: set[str] = {_address_key(client, root)}
        discovered: set[str] = {_address_key(client, root)}
        seen_logs: dict[tuple[str, int], dict[str, Any]] = {}
        warnings: list[str] = []
        depth_reached = 0

        contract_logs = client.get_transfer_logs_for_contract(root, from_block, to_block)
        for log in contract_logs:
            log["analysisDepth"] = 0
            remember_log(seen_logs, client.log_tx_hash(log), int(log["logIndex"]), log)

        frontier: list[tuple[str, int]] = [(root, 0)]
        while frontier:
            next_level: dict[str, tuple[str, int, float]] = {}
            for address, depth in frontier:
                key = _address_key(client, address)
                if key in seen_addresses:
                    continue
                if len(seen_addresses) >= budget:
                    warnings.append(
                        f"trace address cap of {budget} reached at depth {depth}; the wallets below this line were not fetched"
                    )
                    break
                seen_addresses.add(key)
                depth_reached = max(depth_reached, depth)

                participant_logs = client.get_transfer_logs_for_participant(address, from_block, to_block)
                for log in participant_logs:
                    log["analysisDepth"] = depth
                    remember_log(seen_logs, client.log_tx_hash(log), int(log["logIndex"]), log)
                    for neighbor in extract_transfer_neighbors(log):
                        neighbor_key = _address_key(client, neighbor)
                        discovered.add(neighbor_key)
                        if depth >= max_depth:
                            continue
                        if neighbor_key in seen_addresses or neighbor_key in queued:
                            continue
                        existing = next_level.get(neighbor_key)
                        value = transfer_value(log)
                        if existing is None:
                            next_level[neighbor_key] = (neighbor, depth + 1, value)
                        else:
                            next_level[neighbor_key] = (existing[0], existing[1], existing[2] + value)

            remaining = budget - len(seen_addresses)
            if remaining <= 0:
                if next_level:
                    warnings.append(
                        f"{len(next_level)} counterparties at depth {depth_reached + 1} were not fetched: the trace address cap is {budget}"
                    )
                break
            ordered = sorted(next_level.values(), key=lambda item: item[2], reverse=True)
            if len(ordered) > remaining:
                warnings.append(
                    f"kept the {remaining} highest-value of {len(ordered)} counterparties at depth {depth_reached + 1}; "
                    f"the other {len(ordered) - remaining} were not fetched"
                )
                ordered = ordered[:remaining]
            frontier = [(address, depth) for address, depth, _ in ordered]
            for address, depth, _ in ordered:
                queued.add(_address_key(client, address))

        logs = sorted(seen_logs.values(), key=lambda item: (int(item["blockNumber"]), int(item["logIndex"])))
        if len(logs) > max_logs:
            # Same rule as the per-address cap: keep the largest transfers, and
            # say how much was left out rather than silently cutting the tail.
            kept = _largest_by_transfer_value(logs, max_logs)
            dropped = len(logs) - len(kept)
            warnings.append(
                f"log cap of {max_logs} reached: kept the largest {max_logs} transfers and dropped {dropped} of {len(logs)}"
            )
            logs = sorted(kept, key=lambda item: (int(item["blockNumber"]), int(item["logIndex"])))
        return IngestionResult(
            raw_logs=logs,
            warnings=warnings,
            queried_addresses=set(seen_addresses),
            discovered_addresses=set(discovered),
            depth_reached=depth_reached,
        )


def _address_key(client: object, address: str) -> str:
    """One canonical key per wallet, whichever form the address arrived in.

    Neighbours come off a Transfer topic as 20-byte hex while the root arrives
    as a TRON ``T...`` address, so without this the same wallet is queued and
    queried twice under two keys.
    """

    normalize = getattr(client, "normalize_address", None)
    if callable(normalize):
        try:
            return str(normalize(address)).lower()
        except Exception:  # a malformed topic should not stop the trace
            pass
    return str(address).lower()


def _client_warnings(client: object) -> list[str]:
    take = getattr(client, "take_warnings", None)
    return list(take()) if callable(take) else []


def _client_truncations(client: object) -> list[Any]:
    take = getattr(client, "take_truncations", None)
    return list(take()) if callable(take) else []


def transfer_value(log: dict[str, Any]) -> int:
    try:
        return int(str(log.get("data", "0x0")), 16)
    except (TypeError, ValueError):
        return 0


def _largest_by_transfer_value(logs: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    ordered = sorted(logs, key=transfer_value, reverse=True)
    return ordered[:limit]


def _client_warnings(client: object) -> list[str]:
    take = getattr(client, "take_warnings", None)
    return list(take()) if callable(take) else []


def remember_log(seen_logs: dict[tuple[str, int], dict[str, Any]], tx_hash: str, log_index: int, log: dict[str, Any]) -> None:
    key = (tx_hash, log_index)
    existing = seen_logs.get(key)
    if existing is None or int(log.get("analysisDepth", 0)) < int(existing.get("analysisDepth", 0)):
        seen_logs[key] = log


def extract_transfer_neighbors(log: dict[str, Any]) -> list[str]:
    topics = log.get("topics", [])
    if len(topics) < 3:
        return []
    neighbors = []
    for topic in (topics[1], topics[2]):
        normalized = str(topic).removeprefix("0x")
        if len(normalized) == 64:
            neighbors.append("0x" + normalized[-40:])
    return neighbors
