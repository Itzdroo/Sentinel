from __future__ import annotations

from collections import defaultdict

import networkx as nx

from app.models.schemas import (
    AnomalyFinding,
    DecodedTransferEvent,
    HeuristicThresholds,
    RuleOutcome,
)


def restore_display_addresses(
    findings: list[AnomalyFinding],
    events: list[DecodedTransferEvent],
) -> list[AnomalyFinding]:
    """Report the address spelling the chain uses.

    Every detector matches on lowercased addresses. Hex survives that, base58
    does not: a lowercased TRON address is a different string. The finding is
    the part an investigator reads and clicks, so it is put back into the form
    the event carried.
    """

    display: dict[str, str] = {}
    for event in events:
        display.setdefault(event.from_address.lower(), event.from_address)
        display.setdefault(event.to_address.lower(), event.to_address)
    for finding in findings:
        if finding.node:
            finding.node = display.get(finding.node.lower(), finding.node)
        finding.path = [display.get(item.lower(), item) for item in finding.path]
    return findings


# The one sentence for partial data, used by the findings and by the report's
# value cards: a reader who quotes a number has to know it was computed over a
# transfer list that was cut.
PARTIAL_NOTE = "Computed from a transfer list cut at the page or row budget; the wallet's totals are partial."


class ForensicsHeuristicsEngine:
    def analyze(
        self,
        graph: nx.DiGraph,
        events: list[DecodedTransferEvent],
        *,
        narrow_block_window: int = 2,
        thresholds: HeuristicThresholds | None = None,
        partial_wallets: frozenset[str] = frozenset(),
        root: str | None = None,
    ) -> list[AnomalyFinding]:
        thresholds = thresholds or HeuristicThresholds()
        findings = []
        findings.extend(self.detect_peeling_chains(events, narrow_block_window=narrow_block_window, thresholds=thresholds))
        findings.extend(self.detect_splitter_mixers(events, narrow_block_window=narrow_block_window, thresholds=thresholds))
        findings.extend(self.detect_flash_loans(events, thresholds=thresholds))
        findings.extend(self.detect_liquidity_drains(events, narrow_block_window=narrow_block_window, thresholds=thresholds))
        findings.extend(self.detect_rug_pulls(graph, events, narrow_block_window=narrow_block_window, thresholds=thresholds))
        findings.extend(self.detect_bridge_activity(events, thresholds=thresholds, root=root))
        findings = restore_display_addresses(findings, events)
        return self._mark_partial(findings, partial_wallets)

    @staticmethod
    def _mark_partial(
        findings: list[AnomalyFinding], partial_wallets: frozenset[str]
    ) -> list[AnomalyFinding]:
        """Say on the finding when the wallet behind it had rows cut.

        The page budget keeps the largest rows and drops the rest, so a wallet's
        totals are partial. A drain or a splitter computed from that wallet is a
        weaker claim than one computed from its whole transfer list, and the
        reader has to see that on the finding itself rather than in a payload
        warning nobody opens.
        """

        if not partial_wallets:
            return findings
        for finding in findings:
            if finding.node and finding.node.lower() in partial_wallets:
                finding.partial = True
                finding.partial_note = (
                    PARTIAL_NOTE
                )
        return findings


    def diagnose(
        self,
        graph: nx.DiGraph,
        events: list[DecodedTransferEvent],
        *,
        narrow_block_window: int = 2,
        thresholds: HeuristicThresholds | None = None,
        findings: list[AnomalyFinding] | None = None,
        root: str | None = None,
    ) -> list[RuleOutcome]:
        """What each rule saw, and the one condition that excluded the rest.

        Mirrors the detectors' conditions with the same threshold values and
        reports counts rather than a verdict. It is a description of the run,
        not a second opinion: the findings it counts are the findings the
        detectors produced.
        """

        thresholds = thresholds or HeuristicThresholds()
        found = findings if findings is not None else self.analyze(
            graph, events, narrow_block_window=narrow_block_window, thresholds=thresholds, root=root
        )
        by_type: dict[str, int] = {}
        for finding in found:
            by_type[finding.type] = by_type.get(finding.type, 0) + 1
        window = narrow_block_window
        outcomes: list[RuleOutcome] = []

        # peeling: a >=peel_ratio forward transfer to a fresh address, inside the window
        ordered = sorted(events, key=lambda event: (event.block_number, event.log_index))
        last_in: dict[tuple[str, str], DecodedTransferEvent] = {}
        seen: set[str] = set()
        ratio_pass = 0
        window_pass = 0
        gaps: list[int] = []
        for event in ordered:
            key = (event.from_address.lower(), event.token_symbol)
            incoming = last_in.get(key)
            if incoming is not None and event.to_address.lower() not in seen:
                ratio = event.amount / incoming.amount if incoming.amount else 0.0
                if ratio >= thresholds.peel_ratio:
                    ratio_pass += 1
                    gap = event.block_number - incoming.block_number
                    gaps.append(gap)
                    if 0 <= gap <= window:
                        window_pass += 1
            seen.add(event.from_address.lower())
            seen.add(event.to_address.lower())
            last_in[(event.to_address.lower(), event.token_symbol)] = event
        outcomes.append(
            RuleOutcome(
                rule="peeling_chain",
                findings=by_type.get("peeling_chain", 0),
                candidates=ratio_pass,
                declined_by=None if window_pass else ("block window" if ratio_pass else "no qualifying transfer"),
                counts={"forward_at_or_above_ratio": ratio_pass, "inside_window": window_pass},
                note=(
                    f"{ratio_pass} forward transfer(s) moved at least {thresholds.peel_ratio:.0%} of what arrived "
                    f"to a fresh address; {window_pass} of them inside {window} block(s)"
                    + (f", smallest gap {min(gaps)} block(s)" if gaps else "")
                    + "."
                )
                if ratio_pass
                else "No forward transfer met the amount ratio, so the window was never the question.",
            )
        )

        # splitter: distinct recipients from one sender inside the window
        outgoing: dict[str, list[DecodedTransferEvent]] = defaultdict(list)
        for event in events:
            outgoing[event.from_address.lower()].append(event)
        best = 0
        senders_with_fanout = 0
        for rows in outgoing.values():
            rows = sorted(rows, key=lambda event: (event.block_number, event.log_index))
            top = 0
            for index, start in enumerate(rows):
                recipients = {
                    row.to_address.lower()
                    for row in rows[index:]
                    if 0 <= row.block_number - start.block_number <= window
                }
                top = max(top, len(recipients))
            best = max(best, top)
            if top >= 2:
                senders_with_fanout += 1
        outcomes.append(
            RuleOutcome(
                rule="splitter_mixer",
                findings=by_type.get("splitter_mixer", 0),
                candidates=senders_with_fanout,
                declined_by=None if best >= thresholds.splitter_min_recipients else "recipient count inside the window",
                counts={"senders_with_any_fanout": senders_with_fanout, "max_recipients_in_window": best},
                note=(
                    f"{senders_with_fanout} sender(s) paid more than one address inside {window} block(s); the "
                    f"widest reached {best} recipient(s), against a threshold of {thresholds.splitter_min_recipients}."
                ),
            )
        )

        # drain: both sides present, then the gap and the ratio
        in_by: dict[tuple[str, str], list[DecodedTransferEvent]] = defaultdict(list)
        out_by: dict[tuple[str, str], list[DecodedTransferEvent]] = defaultdict(list)
        for event in events:
            in_by[(event.to_address.lower(), event.token_symbol)].append(event)
            out_by[(event.from_address.lower(), event.token_symbol)].append(event)
        pairs = 0
        spent_first = 0
        gap_pass = 0
        ratio_pass = 0
        for key, ins in in_by.items():
            outs = out_by.get(key, [])
            if not outs:
                continue
            pairs += 1
            total_in = sum(event.amount for event in ins)
            if total_in <= 0:
                continue
            last_in = max(event.block_number for event in ins)
            # The same ordering the rule uses: only the outflow that follows the
            # inflow can be the drain, so a wallet that spent first is counted
            # apart instead of being described as inside the window.
            outs_after = [event for event in outs if event.block_number >= last_in]
            if not outs_after:
                spent_first += 1
                continue
            gap = min(event.block_number for event in outs_after) - last_in
            if 0 <= gap <= window:
                gap_pass += 1
                total_out = sum(
                    event.amount for event in outs_after if event.block_number - last_in <= window
                )
                if total_out >= total_in * thresholds.drain_ratio:
                    ratio_pass += 1
        outcomes.append(
            RuleOutcome(
                rule="liquidity_drain",
                findings=by_type.get("liquidity_drain", 0),
                candidates=pairs,
                declined_by=None if ratio_pass else ("block window" if pairs and not gap_pass else "value ratio"),
                counts={
                    "wallet_token_pairs": pairs,
                    "spent_before_receiving": spent_first,
                    "inside_window": gap_pass,
                    "also_value_ratio": ratio_pass,
                },
                note=(
                    f"{pairs} wallet/token pair(s) both received and sent; {spent_first} spent only before they were "
                    f"paid, which is not a drain; {gap_pass} sent inside {window} block(s) of receiving and "
                    f"{ratio_pass} of those moved at least {thresholds.drain_ratio:.0%} of what arrived."
                ),
            )
        )

        # flash loan: same block in and out
        batch: dict[tuple[str, int], list[DecodedTransferEvent]] = defaultdict(list)
        for event in events:
            batch[(event.from_address.lower(), event.block_number)].append(event)
        flash = 0
        for (address, block), rows in batch.items():
            if len(rows) < thresholds.flash_loan_min_batch:
                continue
            total_in = sum(
                event.amount
                for event in events
                if event.to_address.lower() == address and event.block_number == block
            )
            total_out = sum(event.amount for event in rows)
            if total_in <= 0 or total_out <= 0:
                continue
            ratio = min(total_in, total_out) / max(total_in, total_out)
            if ratio >= thresholds.flash_loan_in_out_ratio and len({row.to_address.lower() for row in rows}) >= 2:
                flash += 1
        outcomes.append(
            RuleOutcome(
                rule="flash_loan",
                findings=by_type.get("flash_loan", 0),
                candidates=flash,
                declined_by=None if flash else "no same-block in and out at the required ratio",
                counts={"same_block_in_out_candidates": flash},
                note=f"{flash} wallet(s) moved value in and out inside a single block at the required ratio.",
            )
        )

        # rug pull: needs a protocol role, and the role test needs two tokens
        tokens = {event.token_symbol for event in events}
        roles = 0
        for node in graph.nodes:
            role = graph.nodes[node].get("role")
            tags = set(graph.nodes[node].get("tags", []))
            if role in {"liquidity_pool_candidate", "swap_router_candidate"} or "liquidity_pool_candidate" in tags:
                roles += 1
        outcomes.append(
            RuleOutcome(
                rule="rug_pull",
                findings=by_type.get("rug_pull", 0),
                candidates=roles,
                declined_by=None if roles else "no protocol role in the case",
                counts={"protocol_role_candidates": roles, "distinct_tokens": len(tokens)},
                note=(
                    "No liquidity-pool or swap-router candidate: the role test needs two or more distinct tokens, "
                    f"and this case moved {len(tokens)}."
                )
                if not roles and len(tokens) < 2
                else f"{roles} wallet(s) carry a protocol role, which the rug-pull rule needs before it can look.",
            )
        )

        # bridge: event and counterparty counts
        per_wallet: dict[str, list[DecodedTransferEvent]] = defaultdict(list)
        for event in events:
            per_wallet[event.to_address.lower()].append(event)
            per_wallet[event.from_address.lower()].append(event)
        bridge = 0
        busiest = 0
        root_key = root.lower() if root else None
        for node, rows in per_wallet.items():
            if root_key is not None and node == root_key:
                continue
            parties = {event.from_address.lower() for event in rows} | {event.to_address.lower() for event in rows}
            if len(rows) >= thresholds.bridge_min_events:
                busiest = max(busiest, len(rows))
                if len(parties) >= thresholds.bridge_min_counterparties:
                    bridge += 1
        outcomes.append(
            RuleOutcome(
                rule="bridge_activity",
                findings=by_type.get("bridge_activity", 0),
                candidates=bridge,
                declined_by=None if bridge else "counterparty count",
                counts={"busiest_wallet_events": busiest, "wallets_meeting_both": bridge},
                note=(
                    f"{bridge} wallet(s) cleared {thresholds.bridge_min_events} events and "
                    f"{thresholds.bridge_min_counterparties} counterparties; the busiest wallet saw {busiest} events."
                    + (
                        " The traced address is excluded: it is where the case starts, not a handoff inside it."
                        if root_key is not None
                        else ""
                    )
                ),
            )
        )
        return outcomes

    def detect_peeling_chains(
        self,
        events: list[DecodedTransferEvent],
        *,
        narrow_block_window: int = 2,
        thresholds: HeuristicThresholds | None = None,
    ) -> list[AnomalyFinding]:
        thresholds = thresholds or HeuristicThresholds()
        ordered = sorted(events, key=lambda event: (event.block_number, event.log_index))
        last_incoming: dict[tuple[str, str], DecodedTransferEvent] = {}
        seen_addresses: set[str] = set()
        candidate_by_sender: dict[str, DecodedTransferEvent] = {}

        for event in ordered:
            sender_key = (event.from_address.lower(), event.token_symbol)
            incoming = last_incoming.get(sender_key)
            recipient_was_new = event.to_address.lower() not in seen_addresses
            if incoming and recipient_was_new:
                block_delta = event.block_number - incoming.block_number
                amount_ratio = event.amount / incoming.amount if incoming.amount else 0
                if 0 <= block_delta <= narrow_block_window and amount_ratio >= thresholds.peel_ratio:
                    candidate_by_sender[event.from_address.lower()] = event

            seen_addresses.add(event.from_address.lower())
            seen_addresses.add(event.to_address.lower())
            last_incoming[(event.to_address.lower(), event.token_symbol)] = event

        findings: list[AnomalyFinding] = []
        visited_roots: set[str] = set()
        for sender_key, first_event in candidate_by_sender.items():
            if sender_key in visited_roots:
                continue
            path = [first_event.from_address, first_event.to_address]
            tx_hashes = [first_event.tx_hash]
            current = first_event.to_address.lower()
            visited_chain = {sender_key}

            while current in candidate_by_sender and current not in visited_chain:
                visited_chain.add(current)
                next_event = candidate_by_sender[current]
                path.append(next_event.to_address)
                tx_hashes.append(next_event.tx_hash)
                current = next_event.to_address.lower()

            visited_roots.update(visited_chain)
            if len(path) >= thresholds.peel_min_path_length:
                findings.append(
                    AnomalyFinding(
                        type="peeling_chain",
                        severity="high" if len(path) >= thresholds.peel_min_path_length + 1 else "medium",
                        description="Sequential >90% forward transfers to new addresses detected",
                        node=path[0],
                        path=path,
                        tx_hashes=tx_hashes,
                        evidence={
                            "hop_count": len(path) - 1,
                            "narrow_block_window": narrow_block_window,
                        },
                    )
                )
        return findings

    def detect_flash_loans(
        self,
        events: list[DecodedTransferEvent],
        *,
        thresholds: HeuristicThresholds | None = None,
    ) -> list[AnomalyFinding]:
        thresholds = thresholds or HeuristicThresholds()
        grouped: dict[tuple[str, int], list[DecodedTransferEvent]] = defaultdict(list)
        # What arrived at each wallet in each block, accumulated once. Asking the
        # whole event list this question per batch made the rule quadratic: on
        # 8,000 transfers it spent 3.2s where every other detector spent under
        # 15ms, and it did so before the batch-size guard had ruled anything out.
        inflow: dict[tuple[str, int], float] = defaultdict(float)
        for event in events:
            grouped[(event.from_address.lower(), event.block_number)].append(event)
            inflow[(event.to_address.lower(), event.block_number)] += event.amount

        findings: list[AnomalyFinding] = []
        for (address, block_number), batch in grouped.items():
            total_in = inflow.get((address, block_number), 0.0)
            total_out = sum(event.amount for event in batch)
            counterparties = {event.to_address.lower() for event in batch}
            if len(batch) >= thresholds.flash_loan_min_batch and total_in > 0 and total_out > 0:
                ratio = min(total_in, total_out) / max(total_in, total_out)
                if ratio >= thresholds.flash_loan_in_out_ratio and len(counterparties) >= 2 and total_out >= total_in * thresholds.flash_loan_in_out_ratio:
                    findings.append(
                        AnomalyFinding(
                            type="flash_loan",
                            severity="high" if len(batch) >= thresholds.flash_loan_min_batch * 2 else "medium",
                            description="Large same-block in/out movement resembles a flash-loan style loop",
                            node=address,
                            path=[event.tx_hash for event in batch],
                            tx_hashes=[event.tx_hash for event in batch],
                            evidence={
                                "block_number": block_number,
                                "batch_size": len(batch),
                                "counterparty_count": len(counterparties),
                                "in_out_ratio": round(ratio, 4),
                            },
                        )
                    )
        return findings

    def detect_liquidity_drains(
        self,
        events: list[DecodedTransferEvent],
        *,
        narrow_block_window: int = 2,
        thresholds: HeuristicThresholds | None = None,
    ) -> list[AnomalyFinding]:
        thresholds = thresholds or HeuristicThresholds()
        incoming_by_node: dict[tuple[str, str], list[DecodedTransferEvent]] = defaultdict(list)
        outgoing_by_node: dict[tuple[str, str], list[DecodedTransferEvent]] = defaultdict(list)
        for event in events:
            incoming_by_node[(event.to_address.lower(), event.token_symbol)].append(event)
            outgoing_by_node[(event.from_address.lower(), event.token_symbol)].append(event)

        findings: list[AnomalyFinding] = []
        for (node, token), incoming_events in incoming_by_node.items():
            outgoing_events = outgoing_by_node.get((node, token), [])
            total_in = sum(event.amount for event in incoming_events)
            if total_in <= 0 or not outgoing_events:
                continue
            last_in_block = max(event.block_number for event in incoming_events)
            # A drain is money leaving after it arrived. Measuring from the last
            # inflow to the first outflow of any kind let a negative gap pass
            # the window test, so a wallet that spent 30,000 blocks before it
            # was paid was reported as draining within two. Only the outflow
            # that follows the inflow can be the drain, and only the part of it
            # inside the window counts toward the ratio.
            outflow_after = [event for event in outgoing_events if event.block_number >= last_in_block]
            if not outflow_after:
                continue
            first_out_block = min(event.block_number for event in outflow_after)
            if first_out_block - last_in_block > narrow_block_window:
                continue
            window_outflow = [
                event for event in outflow_after if event.block_number - last_in_block <= narrow_block_window
            ]
            total_out = sum(event.amount for event in window_outflow)
            if total_out >= total_in * thresholds.drain_ratio:
                findings.append(
                    AnomalyFinding(
                        type="liquidity_drain",
                        severity="high" if total_out >= total_in * thresholds.drain_high_severity_ratio else "medium",
                        description="Incoming value is rapidly drained from the same wallet within a narrow window",
                        node=node,
                        path=[event.tx_hash for event in incoming_events + outgoing_events],
                        tx_hashes=sorted({event.tx_hash for event in incoming_events + outgoing_events}),
                        evidence={
                            "token": token,
                            "total_in": round(total_in, 8),
                            "total_out": round(total_out, 8),
                            "last_in_block": last_in_block,
                            "first_out_block": first_out_block,
                            "outflow_before_inflow_events": len(outgoing_events) - len(outflow_after),
                            "window_outflow_events": len(window_outflow),
                        },
                    )
                )
        return findings

    def detect_rug_pulls(
        self,
        graph: nx.DiGraph,
        events: list[DecodedTransferEvent],
        *,
        narrow_block_window: int = 2,
        thresholds: HeuristicThresholds | None = None,
    ) -> list[AnomalyFinding]:
        thresholds = thresholds or HeuristicThresholds()
        findings: list[AnomalyFinding] = []
        for node in graph.nodes:
            role = graph.nodes[node].get("role")
            tags = set(graph.nodes[node].get("tags", []))
            if role not in {"liquidity_pool_candidate", "swap_router_candidate"} and "liquidity_pool_candidate" not in tags:
                continue
            incoming = [event for event in events if event.to_address.lower() == node.lower()]
            outgoing = [event for event in events if event.from_address.lower() == node.lower()]
            if not incoming or not outgoing:
                continue
            total_in = sum(event.amount for event in incoming)
            total_out = sum(event.amount for event in outgoing)
            if total_in <= 0:
                continue
            drain_ratio = total_out / total_in
            unique_recipients = {event.to_address.lower() for event in outgoing}
            if drain_ratio >= thresholds.rug_drain_ratio and len(unique_recipients) >= thresholds.rug_min_recipients:
                findings.append(
                    AnomalyFinding(
                        type="rug_pull",
                        severity="high",
                        description="Liquidity-style wallet shows sudden broad outflow consistent with a rug-pull pattern",
                        node=node,
                        path=[event.tx_hash for event in incoming[:3] + outgoing[:3]],
                        tx_hashes=sorted({event.tx_hash for event in incoming + outgoing}),
                        evidence={
                            "drain_ratio": round(drain_ratio, 4),
                            "total_in": round(total_in, 8),
                            "total_out": round(total_out, 8),
                            "unique_recipients": len(unique_recipients),
                            "window": narrow_block_window,
                        },
                    )
                )
        return findings

    def detect_bridge_activity(
        self,
        events: list[DecodedTransferEvent],
        *,
        thresholds: HeuristicThresholds | None = None,
        root: str | None = None,
    ) -> list[AnomalyFinding]:
        thresholds = thresholds or HeuristicThresholds()
        # A bridge handoff is a role a wallet plays between two other parties:
        # value comes in from somewhere and leaves for somewhere else. The
        # traced address is the start of the case, not a waypoint inside it, so
        # high volume on it is the case itself and cannot be a handoff. This is
        # a statement about what the role means, not an exception for one case.
        root_key = root.lower() if root else None
        bridge_like_nodes: dict[str, list[DecodedTransferEvent]] = defaultdict(list)
        for event in events:
            if event.asset_standard == "ERC721":
                continue
            if event.amount <= 0:
                continue
            bridge_like_nodes[event.to_address.lower()].append(event)
            bridge_like_nodes[event.from_address.lower()].append(event)

        findings: list[AnomalyFinding] = []
        for node, node_events in bridge_like_nodes.items():
            if root_key is not None and node == root_key:
                continue
            counterparties = {event.from_address.lower() for event in node_events} | {event.to_address.lower() for event in node_events}
            if len(node_events) >= thresholds.bridge_min_events and len(counterparties) >= thresholds.bridge_min_counterparties:
                findings.append(
                    AnomalyFinding(
                        type="bridge_activity",
                        severity="medium",
                        description="High-volume wallet movement suggests a bridge or cross-chain handoff point",
                        node=node,
                        path=[event.tx_hash for event in node_events[:6]],
                        tx_hashes=sorted({event.tx_hash for event in node_events}),
                        evidence={
                            "event_count": len(node_events),
                            "counterparty_count": len(counterparties),
                        },
                    )
                )
        return findings

    def detect_splitter_mixers(
        self,
        events: list[DecodedTransferEvent],
        *,
        narrow_block_window: int = 2,
        thresholds: HeuristicThresholds | None = None,
    ) -> list[AnomalyFinding]:
        thresholds = thresholds or HeuristicThresholds()
        outgoing: dict[str, list[DecodedTransferEvent]] = defaultdict(list)
        for event in events:
            outgoing[event.from_address.lower()].append(event)

        findings: list[AnomalyFinding] = []
        for sender_key, sender_events in outgoing.items():
            sorted_events = sorted(sender_events, key=lambda event: (event.block_number, event.log_index))
            for start_index, start_event in enumerate(sorted_events):
                window = [
                    event
                    for event in sorted_events[start_index:]
                    if 0 <= event.block_number - start_event.block_number <= narrow_block_window
                ]
                recipients = {event.to_address.lower() for event in window}
                if len(recipients) >= thresholds.splitter_min_recipients:
                    tx_hashes = sorted({event.tx_hash for event in window})
                    findings.append(
                        AnomalyFinding(
                            type="splitter_mixer",
                            severity="high" if len(recipients) >= thresholds.splitter_high_severity_recipients else "medium",
                            description="Fan-out to more than five distinct recipients in a narrow block window",
                            node=start_event.from_address,
                            path=[start_event.from_address] + sorted({event.to_address for event in window}),
                            tx_hashes=tx_hashes,
                            evidence={
                                "recipient_count": len(recipients),
                                "start_block": start_event.block_number,
                                "end_block": max(event.block_number for event in window),
                                "narrow_block_window": narrow_block_window,
                            },
                        )
                    )
                    break
        return findings
