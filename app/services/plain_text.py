"""Shared wording for every generated string in a case.

A report that writes "1,231 transfer(s)" reads as machine output, and the people this
is written for are compliance officers and lawyers, not engineers. Counts pluralise,
numbers carry thousands separators, and a block number is given with its date when a
timestamp is available, because a date is what a reader can place and a block is what
an auditor can check.
"""

from __future__ import annotations

from datetime import datetime, timezone


def count(value: int, noun: str, *, plural: str | None = None) -> str:
    """"1 transfer", "1,231 transfers", "3 wallets"."""

    if value == 1:
        return f"{value:,} {noun}"
    return f"{value:,} {plural or noun + 's'}"


def amount(value: float) -> str:
    """A token amount with separators and no false precision."""

    if value >= 100:
        return f"{value:,.0f}"
    if value >= 1:
        return f"{value:,.2f}"
    return f"{value:,.4f}".rstrip("0").rstrip(".")


def block(number: int) -> str:
    return f"{number:,}"


def when(timestamp: int | None) -> str | None:
    """A UTC date and time a reader can place, or None when there is no timestamp."""

    if not timestamp:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%d %b %Y at %H:%M UTC")


def at_block(number: int, timestamp: int | None = None) -> str:
    """The date first, the block in brackets for whoever has to verify it."""

    moment = when(timestamp)
    return f"on {moment} (block {block(number)})" if moment else f"at block {block(number)}"


def plural(value: int, noun: str, *, plural: str | None = None) -> str:
    """Just the noun, for sentences that already carry the number."""

    return noun if value == 1 else (plural or noun + "s")
