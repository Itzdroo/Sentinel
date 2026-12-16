"""The structural exit hop: where the money first left the victim wallet.

This is deliberately not learned. It is the first outgoing transfer from the
traced address that does not land on a known exchange, a protocol contract, a
token contract or a burn address. An investigator reads it first, then works
down the model's ranking of the wallets downstream of it.
"""

from __future__ import annotations

from app.models.schemas import DecodedTransferEvent, ExitHop


BURN_ADDRESSES = frozenset(
    {
        "0x0000000000000000000000000000000000000000",
        "0x000000000000000000000000000000000000dead",
    }
)


def resolve_exit_hop(
    events: list[DecodedTransferEvent],
    *,
    target: str,
    exchange_addresses: frozenset[str] = frozenset(),
    protocol_addresses: frozenset[str] = frozenset(),
    burn_addresses: frozenset[str] = frozenset(),
    max_skipped: int = 10,
) -> ExitHop | None:
    """Return the first non-infrastructure hop out of ``target``, or None."""

    if not events:
        return None

    target_key = target.lower()
    token_contracts = {event.contract_address.lower() for event in events}
    excluded = (
        set(exchange_addresses)
        | set(protocol_addresses)
        | token_contracts
        | BURN_ADDRESSES
        | {address.lower() for address in burn_addresses}
    )

    skipped: list[str] = []
    outgoing = sorted(
        (event for event in events if event.from_address.lower() == target_key),
        key=lambda event: (event.block_number, event.log_index),
    )
    for event in outgoing:
        recipient = event.to_address.lower()
        if recipient in excluded:
            if len(skipped) < max_skipped:
                skipped.append(recipient)
            continue
        return ExitHop(
            address=event.to_address,
            tx_hash=event.tx_hash,
            block_number=event.block_number,
            amount=event.amount,
            token_symbol=event.token_symbol,
            skipped_addresses=skipped,
        )
    return None
