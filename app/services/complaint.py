from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from app.core.chains import get_chain_config
from app.services.plain_text import block as fmt_block
from app.services.plain_text import count as fmt_count
from app.models.schemas import (
    ComplaintPackage,
    ExchangeTouchpoint,
    FreezeRequestDraft,
    SankeyPayload,
    TimelineEntry,
)


logger = logging.getLogger(__name__)

EXCHANGE_ROLE_TAGS = {"exchange_candidate"}

TIMELINE_LIMIT = 25
EVIDENCE_TX_LIMIT = 10


class ExchangeRegistry:
    """Known exchange/custodian wallet addresses, loaded from a JSON file.

    File schema: {"exchanges": [{"name": str, "chain": str, "addresses": [str]}]}.
    Ships empty; investigators add addresses as they are confirmed.
    """

    def __init__(self, path: Path | None) -> None:
        self._names: dict[tuple[str, str], str] = {}
        if path is None or not path.exists():
            return
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("exchange_registry_unreadable", extra={"error": str(exc)})
            return
        for entry in data.get("exchanges", []):
            name = str(entry.get("name", "")).strip()
            chain = str(entry.get("chain", "ethereum")).strip().lower()
            if not name:
                continue
            for address in entry.get("addresses", []):
                self._names[(chain, str(address).lower())] = name

    def name_for(self, chain: str, address: str) -> str | None:
        return self._names.get((chain.lower(), address.lower()))

    def addresses(self, chain: str) -> frozenset[str]:
        """Every known exchange wallet on a chain, lowercased."""
        chain_key = chain.lower()
        return frozenset(address for (entry_chain, address) in self._names if entry_chain == chain_key)


def _node_is_exchange(role: str | None, tags: list[str]) -> bool:
    tagset = {role or ""} | set(tags)
    return bool(tagset & EXCHANGE_ROLE_TAGS)


def _fmt_ts(value: int | None) -> str:
    if value is None:
        return "unknown time"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(value))


def build_complaint_package(
    payload: SankeyPayload,
    *,
    complainant_name: str | None = None,
    complaint_reference: str | None = None,
    registry: ExchangeRegistry | None = None,
    now: int | None = None,
) -> ComplaintPackage:
    generated_at = now if now is not None else int(time.time())
    md = payload.metadata
    chain_key = md.chain
    chain_name = get_chain_config(chain_key).display_name
    nodes = {node.id.lower(): node for node in payload.nodes}

    # --- exchange touchpoints ---
    touchpoints: list[ExchangeTouchpoint] = []
    for node in payload.nodes:
        if not _node_is_exchange(node.role, node.tags):
            continue
        registry_name = registry.name_for(chain_key, node.id) if registry else None
        related = [
            link
            for link in payload.links
            if _endpoint_matches(payload, link, node.id)
        ]
        timestamps = [link.timestamp for link in related if link.timestamp is not None]
        touchpoints.append(
            ExchangeTouchpoint(
                address=node.id,
                exchange_name=registry_name or node.subtitle,
                transfer_count=len(related) or int(node.total_in + node.total_out > 0),
                total_value=round(sum(link.value for link in related), 8),
                first_seen_at=min(timestamps) if timestamps else None,
                last_seen_at=max(timestamps) if timestamps else None,
            )
        )

    # --- timeline ---
    ordered_links = sorted(payload.links, key=lambda link: (link.timestamp is None, link.timestamp or 0))
    timeline: list[TimelineEntry] = []
    for link in ordered_links[:TIMELINE_LIMIT]:
        source = _node_label(payload, link.source)
        target = _node_label(payload, link.target)
        token = link.token or "tokens"
        timeline.append(
            TimelineEntry(
                timestamp=link.timestamp,
                description=f"{source} sent {round(link.value, 6)} {token} to {target} (tx {link.tx_hash})",
            )
        )

    # --- suspected wallets from findings ---
    target_key = md.target.lower()
    suspected: list[str] = []
    for finding in payload.anomalies:
        for candidate in [finding.node, *finding.path]:
            if candidate and candidate.startswith("0x") and candidate.lower() != target_key and candidate not in suspected:
                suspected.append(candidate)

    findings_summary = [
        f"{finding.type} ({finding.severity}): {finding.description}" for finding in payload.anomalies
    ]

    # --- freeze requests ---
    freeze_requests = [
        _build_freeze_request(
            touchpoint=touchpoint,
            chain_name=chain_name,
            nodes=nodes,
            complaint_reference=complaint_reference,
            complainant_name=complainant_name,
        )
        for touchpoint in touchpoints
    ]

    # --- plain-language summary ---
    summary = _plain_language_summary(
        payload=payload,
        chain_name=chain_name,
        touchpoints=touchpoints,
        suspected=suspected,
    )

    recommended_actions = [
        "File or update the police/NCRP complaint with this report and the transaction list attached.",
    ]
    if freeze_requests:
        recommended_actions.append(
            "Send the attached freeze requests to the "
            f"{fmt_count(len(freeze_requests), 'exchange or custodian compliance team', plural='exchange and custodian compliance teams')} "
            "immediately; speed matters more than completeness."
        )
    if suspected:
        recommended_actions.append(
            "Add the suspected wallets to the watchlist to get alerts on any further movement."
        )
    recommended_actions.append("Preserve all evidence: export the JSON case package and store it unchanged.")

    return ComplaintPackage(
        title=f"Fund trace report for {md.target}",
        generated_at=generated_at,
        chain=chain_key,
        target=md.target,
        complainant_name=complainant_name,
        complaint_reference=complaint_reference,
        plain_language_summary=summary,
        timeline=timeline,
        suspected_wallets=suspected,
        exchange_touchpoints=touchpoints,
        freeze_requests=freeze_requests,
        findings_summary=findings_summary,
        recommended_actions=recommended_actions,
    )


def _endpoint_matches(payload: SankeyPayload, link, node_id: str) -> bool:
    source = _node_label(payload, link.source)
    target = _node_label(payload, link.target)
    return source.lower() == node_id.lower() or target.lower() == node_id.lower()


def _node_label(payload: SankeyPayload, index: int) -> str:
    if 0 <= index < len(payload.nodes):
        node = payload.nodes[index]
        return node.label or node.id
    return f"node-{index}"


def _build_freeze_request(
    *,
    touchpoint: ExchangeTouchpoint,
    chain_name: str,
    nodes: dict[str, object],
    complaint_reference: str | None,
    complainant_name: str | None,
) -> FreezeRequestDraft:
    node = nodes.get(touchpoint.address.lower())
    tx_hashes: list[str] = []
    if node is not None:
        tx_hashes = list(getattr(node, "tx_hashes", []) or [])[:EVIDENCE_TX_LIMIT]
    reference = complaint_reference or "[complaint/FIR reference]"
    complainant = complainant_name or "[complainant name]"
    platform = touchpoint.exchange_name or "your platform"
    subject = f"Urgent: freeze and KYC preservation request - suspected fraud proceeds ({reference})"
    body = (
        f"To the Compliance / Law Enforcement Response Team ({platform}),\n\n"
        f"We are investigating the movement of suspected criminal proceeds traced on {chain_name}.\n"
        f"The following wallet, associated with your platform, received funds linked to this case:\n\n"
        f"  Address: {touchpoint.address}\n"
        f"  First seen: {_fmt_ts(touchpoint.first_seen_at)}\n"
        f"  Last seen: {_fmt_ts(touchpoint.last_seen_at)}\n"
        f"  Transfers in scope: {touchpoint.transfer_count}"
        + (f", total value traced: {touchpoint.total_value}\n" if touchpoint.total_value else "\n")
        + "\nTransaction evidence:\n"
        + ("\n".join(f"  - {tx}" for tx in tx_hashes) if tx_hashes else "  - see attached case report")
        + "\n\nRequested actions:\n"
        "1. Immediately freeze funds in the accounts associated with the address above.\n"
        "2. Preserve KYC records, withdrawal logs and IP/device logs for those accounts, for disclosure upon lawful request.\n"
        "3. Confirm receipt of this request and assign a case number.\n\n"
        f"Reference: {reference}\nComplainant: {complainant}\n\n"
        "This request is generated from a blockchain tracing report; verify all details against your own records."
    )
    return FreezeRequestDraft(
        exchange_address=touchpoint.address,
        exchange_name=touchpoint.exchange_name,
        subject=subject,
        body=body,
        evidence_tx_hashes=tx_hashes,
    )


def _plain_language_summary(
    *,
    payload: SankeyPayload,
    chain_name: str,
    touchpoints: list[ExchangeTouchpoint],
    suspected: list[str],
) -> list[str]:
    md = payload.metadata
    lines = [
        f"This report traces the wallet {md.target} on {chain_name}, covering blocks "
        f"{fmt_block(md.from_block)} to {fmt_block(md.to_block)}.",
        f"The analysis decoded {fmt_count(md.decoded_event_count, 'token or NFT transfer')} and mapped "
        f"{fmt_count(md.graph_node_count, 'wallet')} and {fmt_count(md.graph_link_count, 'transfer')} between them.",
    ]
    if payload.anomalies:
        lines.append(f"{fmt_count(len(payload.anomalies), 'suspicious pattern')} were flagged:")
        for finding in payload.anomalies[:5]:
            lines.append(f"- {finding.type.replace('_', ' ')} ({finding.severity}): {finding.description}.")
    else:
        lines.append("No known suspicious patterns were flagged in this window.")
    if touchpoints:
        for touchpoint in touchpoints[:3]:
            name_part = f" ({touchpoint.exchange_name})" if touchpoint.exchange_name else ""
            lines.append(
                f"Funds reached {touchpoint.address}{name_part}, which looks like an exchange or custodian wallet, around {_fmt_ts(touchpoint.last_seen_at)}. A draft freeze request is attached."
            )
    else:
        lines.append("No exchange or custodian wallets were identified in this window; widen the block range or trace depth if funds are still moving.")
    if suspected:
        lines.append(
            f"{fmt_count(len(suspected), 'wallet')} listed as suspects should be watched for further movement."
        )
    lines.append(
        "Next step: attach this summary and the transaction timeline to the official complaint, and send "
        "the freeze requests without delay."
    )
    return lines
