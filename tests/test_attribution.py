from __future__ import annotations

import pytest

from app.models.schemas import DecodedTransferEvent
from app.services.attribution import build_trail

USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
ROOT = "TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe"
HOP = "TQwTswa4rQ4noJQtEdxCrZAAxKHFvBw5Bi"
FRESH = "TU4vEruvZwLLkSfV9bNw12EJTPvNr7Pvaa"
OTHER = "TMSCnygyxP8bBmMbmW9nsQ1WzTWGKd6q7P"
DUSTY = "TGLmnE4vi4tJh6u1y1Gg9YzHh2yW2fK4cA"

BASE_TS = 1_796_000_000


def event(
    frm: str,
    to: str,
    amount: float,
    *,
    second: int,
    log_index: int = 0,
    symbol: str = "USDT",
) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address=USDT,
        event_type="trc20_transfer",
        asset_standard="TRC20",
        from_address=frm,
        to_address=to,
        value_raw=int(amount * 10**6),
        amount=amount,
        token_symbol=symbol,
        decimals=6,
        block_number=88668674 + second // 3,
        block_timestamp=BASE_TS + second,
        tx_hash="0x" + f"{second:04x}".rjust(64, "0"),
        log_index=log_index,
    )


def test_a_peel_is_linked_by_its_lag_not_its_amount() -> None:
    """150.00 out 156 seconds after it arrived, to a wallet with one transfer."""

    events = [
        event(HOP, ROOT, 150.0, second=1_000),
        event(ROOT, FRESH, 150.0, second=1_156),
    ]
    trail = build_trail(events, root=ROOT, max_hops=1)
    assert len(trail.hops) == 1
    hop = trail.hops[0]
    assert hop.method == "time_adjacent_peel"
    assert hop.lag_seconds == 156
    assert hop.recipient_fresh is True
    assert hop.recipient_transfer_count == 1


def test_equal_amounts_are_separated_by_who_was_paid_first() -> None:
    """Four transfers of 150.00: only the timing says which funded which."""

    events = [
        event(HOP, ROOT, 150.0, second=1_000),
        event(ROOT, OTHER, 150.0, second=1_005),
        event(FRESH, ROOT, 150.0, second=1_800),
        event(ROOT, DUSTY, 150.0, second=1_900),
    ]
    trail = build_trail(events, root=ROOT, max_hops=1)
    by_recipient = {hop.to_address: hop for hop in trail.hops}
    assert by_recipient[OTHER].lag_seconds == 5
    assert by_recipient[DUSTY].lag_seconds == 100
    assert {hop.method for hop in trail.hops} == {"time_fifo"} or "time_adjacent_peel" in {
        hop.method for hop in trail.hops
    }


def test_dust_goes_to_its_own_pass_and_tags_the_address() -> None:
    """Ten dust transfers within seconds of a large payout, ten links."""

    dust_amounts = [3.07, 3.31, 3.55, 3.79, 4.03, 4.27, 4.51, 4.63, 4.71, 4.79]
    events = [event(ROOT, HOP, 191_509.0, second=2_000)]
    events += [
        event(ROOT, DUSTY, amount, second=2_000 + offset, log_index=index + 1)
        for index, (amount, offset) in enumerate(zip(dust_amounts, [0, 0, 1, 1, 2, 2, 3, 3, 3, 3]))
    ]
    trail = build_trail(events, root=ROOT, max_hops=1)

    assert [hop.amount for hop in trail.hops] == [191_509.0], "dust must not be on the main trail"
    assert len(trail.dust_links) == 10
    assert all(link.tagged_address == DUSTY for link in trail.dust_links)
    assert all(link.anchor_amount == pytest.approx(191_509.0) for link in trail.dust_links)
    assert max(link.lag_seconds for link in trail.dust_links) <= 3
    assert trail.notes and any("dust transfer" in note for note in trail.notes)


def test_dust_far_from_any_payout_is_not_linked() -> None:
    events = [
        event(ROOT, HOP, 5_000.0, second=2_000),
        event(ROOT, DUSTY, 1.0, second=2_600),
    ]
    trail = build_trail(events, root=ROOT, max_hops=1)
    assert trail.dust_links == []


def test_the_walk_stops_at_the_hop_limit() -> None:
    events = [
        event(HOP, ROOT, 500.0, second=1_000),
        event(ROOT, HOP, 400.0, second=1_100),
        event(HOP, FRESH, 300.0, second=1_200),
    ]
    one_hop = build_trail(events, root=ROOT, max_hops=1)
    assert {hop.to_address for hop in one_hop.hops} == {HOP}

    two_hops = build_trail(events, root=ROOT, max_hops=2)
    assert FRESH in {hop.to_address for hop in two_hops.hops}
    assert max(hop.depth for hop in two_hops.hops) == 2


def test_value_share_is_measured_against_the_whole_case() -> None:
    events = [
        event(HOP, ROOT, 500.0, second=1_000),
        event(ROOT, HOP, 400.0, second=1_100),
        event(OTHER, DUSTY, 100.0, second=1_500),
    ]
    trail = build_trail(events, root=ROOT, max_hops=1)
    assert trail.case_value == pytest.approx(1_000.0)
    assert trail.value_on_trail == pytest.approx(400.0)
    assert trail.value_share == pytest.approx(0.4)


def test_a_payout_with_no_funding_inflow_is_marked_direct() -> None:
    """A balance held before the window looks like this, and it is not hidden."""

    events = [event(ROOT, HOP, 900.0, second=1_000)]
    trail = build_trail(events, root=ROOT, max_hops=1)
    assert trail.hops[0].method == "direct"
    assert trail.hops[0].lag_seconds is None
    assert trail.unattributed_outflows == 1
    assert trail.notes


def test_a_hub_is_credited_only_with_what_arrived_from_the_trail() -> None:
    """A wallet that moves a million is not credited with a million."""

    events = [
        event(HOP, ROOT, 500.0, second=1_000),
        event(ROOT, HOP, 400.0, second=1_100),
        event(HOP, OTHER, 900_000.0, second=1_200),
        event(HOP, FRESH, 100.0, second=1_300),
    ]
    trail = build_trail(events, root=ROOT, max_hops=2)
    deep = [hop for hop in trail.hops if hop.depth == 2]
    assert deep, "the second hop must be walked"
    assert sum(hop.attributed_amount for hop in deep) == pytest.approx(400.0)
    assert trail.root_outflow == pytest.approx(400.0)
    assert trail.attributed_value == pytest.approx(400.0)
    assert trail.attributed_share_of_root == pytest.approx(1.0)
    assert trail.value_share == pytest.approx(400.0 / 900_600.0, abs=1e-6)


def test_the_trail_names_the_token_it_followed() -> None:
    """A per-token walk has to say which token it walked.

    The walk only steps on transfers denominated in the token it was given, so a
    case that moved other tokens, or NFTs, has no trail for them. Without the
    token on the report, a reader takes "nothing was placed on a trail" as a
    statement about the wallet, which is how the page came to say a wallet with
    twelve NFT transfers had sent nothing.
    """

    events = [event(ROOT, HOP, 150.0, second=0), event(HOP, FRESH, 149.0, second=156)]

    trail = build_trail(events, root=ROOT, token_symbol="USDT")

    assert trail.token_symbol == "USDT"


def test_a_trail_that_followed_no_token_says_so_rather_than_guessing() -> None:
    """No token given means every token was walked, and the report says None."""

    events = [event(ROOT, HOP, 150.0, second=0)]

    trail = build_trail(events, root=ROOT, token_symbol=None)

    assert trail.token_symbol is None


def test_what_left_the_root_in_other_tokens_is_counted_from_the_events() -> None:
    """A per-token walk has to report what it could not see, from the transfers.

    The count comes from the decoded events of the whole case, not from the drawn
    graph: the picture keeps only the wallets that matter to the reader, and a
    count taken from it is a count of what was drawn. On the live case the block
    said 12 NFT transfers while the traced wallet had sent 15.
    """

    events = [
        event(ROOT, HOP, 150.0, second=0),
        event(ROOT, OTHER, 1.0, second=3, symbol="BSIDE"),
        event(ROOT, OTHER, 1.0, second=6, symbol="BSIDE"),
        event(ROOT, FRESH, 1.0, second=9, symbol="BSIDE"),
    ]

    trail = build_trail(events, root=ROOT, token_symbol="USDT")

    assert len(trail.other_outflows) == 1
    row = trail.other_outflows[0]
    assert row.token_symbol == "BSIDE"
    assert row.transfer_count == 3
    assert row.total_amount == pytest.approx(3.0)


def test_the_followed_token_is_not_listed_as_something_the_walk_missed() -> None:
    """The walk's own token belongs to the trail, not to the list of what it missed."""

    events = [
        event(ROOT, HOP, 150.0, second=0),
        event(ROOT, OTHER, 40.0, second=3, symbol="BSIDE"),
    ]

    trail = build_trail(events, root=ROOT, token_symbol="USDT")

    assert [row.token_symbol for row in trail.other_outflows] == ["BSIDE"]
