"""Adversarial synthetic wallet graphs, built from documented typologies.

Why this exists: the real labelled data can only show the patterns that already
happened to be in it. The model has no benign examples of a payment processor
or a bridge, and no examples at all of most laundering shapes. This module
generates those shapes so the model can be trained against them, and it is
explicit that they are simulations, not evidence.

What grounds it: Elliptic's Typologies Reports (2024, 2025) describe the
behaviours modelled here - chain peeling, mixers and privacy wallets, DeFi
mixers, cross-chain bridges, money-mule activity - and their behavioural
detection work names "peel-chain" behaviours, automated layering and
mixer-first funding among the typologies it screens for. Each generator below
names the behaviour it simulates.

What it is not: ground truth. A wallet generated here is not a scam wallet; it
is a shape that someone documented. Training on it teaches the model the shape,
which is useful, and it can never substitute for a case. The model card and the
API note say so, because a customer who finds it out later is worse than the gap.

Parameters are drawn from the real labelled rows where a parameter exists in the
feature schema (fan-out, breadth, retention, burst, activity), so the
simulations sit in the same range as real wallets rather than in a range
invented here.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

import sys

sys.path.insert(0, str(ROOT))

from app.models.schemas import DecodedTransferEvent  # noqa: E402
from app.services.ml.features import build_profiles  # noqa: E402
from scripts.ml.dataset import busiest_window  # noqa: E402

TOKEN = "0x" + "d" * 40
OTHER_TOKEN = "0x" + "e" * 40
SEED = 20261216


@dataclass(frozen=True)
class Typology:
    """One documented behaviour, the shape it produces, and its label."""

    name: str
    label: int
    source: str
    behaviour: str


TYPOLOGIES: tuple[Typology, ...] = (
    Typology(
        "peel_chain",
        1,
        "Elliptic Typologies Report 2024, section 6.1 Chain Peeling",
        "Proceeds move through a chain of wallets, each forwarding most of what it received "
        "and peeling a slice off to a cash-out point.",
    ),
    Typology(
        "mixer_passthrough",
        1,
        "Elliptic Typologies Report 2024, section 2 Mixers and Privacy Wallets",
        "Many deposits are pooled and withdrawn as re-split amounts, so value in and value out "
        "match but counterparties never repeat.",
    ),
    Typology(
        "collection_wallet",
        1,
        "Elliptic Typologies Report 2025, pig butchering money flows",
        "Victim deposits collect into one wallet in a short window, then leave in a few large "
        "transfers.",
    ),
    Typology(
        "airdrop_fanout",
        1,
        "Elliptic Typologies Report 2025, automated layering",
        "One wallet sends dust to many fresh addresses inside a block or two.",
    ),
    Typology(
        "dispersal_dust",
        1,
        "Elliptic Typologies Report 2024, section 3.1 laundering through DEXs",
        "A large deposit is broken into many small outbound transfers immediately.",
    ),
    Typology(
        "roundtrip_funding",
        1,
        "Elliptic Typologies Report 2024, section 1.3 money mules",
        "Value returns to where it started after passing through an intermediary, with side "
        "legs to other wallets.",
    ),
    Typology(
        "payment_processor",
        0,
        "Benign lookalike: pass-through in bulk",
        "Steady in and out across many counterparties over a long span, with value retained "
        "close to zero and no burst.",
    ),
    Typology(
        "bridge",
        0,
        "Benign lookalike: cross-chain bridge user",
        "Large deposits followed by large withdrawals to a small set of contract addresses.",
    ),
    Typology(
        "exchange_hot_wallet",
        0,
        "Benign lookalike: exchange hot wallet",
        "Very high fan-in and fan-out with many unique counterparties and no narrow burst.",
    ),
    Typology(
        "retail_trader",
        0,
        "Benign lookalike: ordinary trader",
        "Frequent small transfers with repeat counterparties and a high two-way share.",
    ),
)


def _event(sender: str, recipient: str, amount: float, block: int, log_index: int, token: str = TOKEN) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address=token,
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=sender,
        to_address=recipient,
        value_raw=int(amount * 10**6),
        amount=amount,
        token_symbol="USDT",
        decimals=6,
        block_number=block,
        block_timestamp=1_700_000_000 + block,
        tx_hash=f"0x{block:056x}{log_index:08x}",
        log_index=log_index,
    )


def _address(rng: random.Random, tag: str) -> str:
    return "0x" + f"{rng.getrandbits(160):040x}"[:34] + tag[:6].ljust(6, "0")


def _sample_int(rng: random.Random, low: int, high: int) -> int:
    return rng.randint(low, high)


# Each generator returns (events, target_address). The target is the wallet whose
# features the row represents: the one an investigator would be looking at.
def peel_chain(rng: random.Random, params: dict) -> tuple[list[DecodedTransferEvent], str]:
    victim = _address(rng, "victim")
    depth = _sample_int(rng, params["peel_depth"][0], params["peel_depth"][1])
    peel_share = rng.uniform(0.02, 0.15)
    block = rng.randint(1_000_000, 20_000_000)
    events: list[DecodedTransferEvent] = []
    current = victim
    amount = rng.uniform(1000, 100_000)
    hop = None
    first_hop = None
    for step in range(depth):
        hop = _address(rng, f"hop{step}")
        events.append(_event(current, hop, amount, block + step, step))
        events.append(_event(hop, _address(rng, "cash"), amount * peel_share, block + step, step + 100))
        if first_hop is None:
            first_hop = hop
        current = hop
        amount *= 1 - peel_share
    return events, first_hop or victim


def mixer_passthrough(rng: random.Random, params: dict) -> tuple[list[DecodedTransferEvent], str]:
    mixer = _address(rng, "mixer")
    senders = _sample_int(rng, params["fanin"][0], params["fanin"][1])
    block = rng.randint(1_000_000, 20_000_000)
    events: list[DecodedTransferEvent] = []
    total = 0.0
    for index in range(senders):
        amount = rng.uniform(50, 500)
        total += amount
        events.append(_event(_address(rng, "dep"), mixer, amount, block, index))
    for index in range(senders):
        events.append(
            _event(mixer, _address(rng, "wdr"), total / senders * rng.uniform(0.5, 1.5), block + 1, index)
        )
    return events, mixer


def collection_wallet(rng: random.Random, params: dict) -> tuple[list[DecodedTransferEvent], str]:
    collector = _address(rng, "coll")
    victims = _sample_int(rng, params["fanin"][0], params["fanin"][1])
    block = rng.randint(1_000_000, 20_000_000)
    events = [
        _event(_address(rng, f"vic{i}"), collector, rng.uniform(100, 5_000), block + i // 5, i)
        for i in range(victims)
    ]
    for index in range(3):
        events.append(_event(collector, _address(rng, "cash"), rng.uniform(5_000, 40_000), block + 40, index))
    return events, collector


def airdrop_fanout(rng: random.Random, params: dict) -> tuple[list[DecodedTransferEvent], str]:
    sender = _address(rng, "drop")
    recipients = _sample_int(rng, params["fanout"][0], params["fanout"][1])
    block = rng.randint(1_000_000, 20_000_000)
    events = [_event(sender, _address(rng, f"rcv{i}"), rng.uniform(0.01, 2), block, i) for i in range(recipients)]
    events.append(_event(_address(rng, "fund"), sender, 10_000, block - 5, 0))
    return events, sender


def dispersal_dust(rng: random.Random, params: dict) -> tuple[list[DecodedTransferEvent], str]:
    wallet = _address(rng, "disp")
    outs = _sample_int(rng, params["fanout"][0], params["fanout"][1])
    block = rng.randint(1_000_000, 20_000_000)
    events = [_event(_address(rng, "src"), wallet, 50_000, block - 1, 0)]
    events += [_event(wallet, _address(rng, f"out{i}"), rng.uniform(5, 90), block, i) for i in range(outs)]
    return events, wallet


def roundtrip_funding(rng: random.Random, params: dict) -> tuple[list[DecodedTransferEvent], str]:
    a = _address(rng, "rtA")
    b = _address(rng, "rtB")
    block = rng.randint(1_000_000, 20_000_000)
    events = [
        _event(a, b, 20_000, block, 0),
        _event(b, _address(rng, "side1"), 3_000, block + 2, 0),
        _event(b, a, 16_000, block + 9, 0),
        _event(a, _address(rng, "side2"), 15_000, block + 12, 0),
    ]
    return events, b


def payment_processor(rng: random.Random, params: dict) -> tuple[list[DecodedTransferEvent], str]:
    wallet = _address(rng, "proc")
    span = _sample_int(rng, 200, 800)
    count = _sample_int(rng, params["activity"][0], params["activity"][1])
    base = rng.randint(1_000_000, 20_000_000)
    events: list[DecodedTransferEvent] = []
    for index in range(count):
        block = base + index * max(1, span // max(1, count))
        if index % 2 == 0:
            events.append(_event(_address(rng, f"cust{index}"), wallet, rng.uniform(10, 200), block, index))
        else:
            events.append(_event(wallet, _address(rng, f"cust{index}"), rng.uniform(10, 200), block, index))
    return events, wallet


def bridge(rng: random.Random, params: dict) -> tuple[list[DecodedTransferEvent], str]:
    wallet = _address(rng, "brdg")
    bridge_contract = _address(rng, "brgc")
    base = rng.randint(1_000_000, 20_000_000)
    events: list[DecodedTransferEvent] = []
    for index in range(4):
        events.append(_event(_address(rng, "dep"), wallet, rng.uniform(5_000, 50_000), base + index * 30, index))
        events.append(
            _event(wallet, bridge_contract, rng.uniform(4_000, 40_000), base + index * 30 + 5, index, OTHER_TOKEN)
        )
    return events, wallet


def exchange_hot_wallet(rng: random.Random, params: dict) -> tuple[list[DecodedTransferEvent], str]:
    wallet = _address(rng, "hotw")
    count = _sample_int(rng, params["activity"][1], params["activity"][1] * 2)
    base = rng.randint(1_000_000, 20_000_000)
    events: list[DecodedTransferEvent] = []
    for index in range(count):
        block = base + index // 10
        if index % 2 == 0:
            events.append(_event(_address(rng, f"u{index}"), wallet, rng.uniform(1, 100), block, index))
        else:
            events.append(_event(wallet, _address(rng, f"v{index}"), rng.uniform(1, 100), block, index))
    return events, wallet


def retail_trader(rng: random.Random, params: dict) -> tuple[list[DecodedTransferEvent], str]:
    wallet = _address(rng, "trdr")
    peers = [_address(rng, f"pair{i}") for i in range(_sample_int(rng, 3, 12))]
    count = _sample_int(rng, params["activity"][0], params["activity"][1])
    base = rng.randint(1_000_000, 20_000_000)
    events: list[DecodedTransferEvent] = []
    for index in range(count):
        peer = rng.choice(peers)
        block = base + index * 3
        if index % 2 == 0:
            events.append(_event(peer, wallet, rng.uniform(5, 60), block, index))
        else:
            events.append(_event(wallet, peer, rng.uniform(5, 60), block, index))
    return events, wallet


GENERATORS = {
    "peel_chain": peel_chain,
    "mixer_passthrough": mixer_passthrough,
    "collection_wallet": collection_wallet,
    "airdrop_fanout": airdrop_fanout,
    "dispersal_dust": dispersal_dust,
    "roundtrip_funding": roundtrip_funding,
    "payment_processor": payment_processor,
    "bridge": bridge,
    "exchange_hot_wallet": exchange_hot_wallet,
    "retail_trader": retail_trader,
}


def parameters_from(real_rows: list[dict]) -> dict:
    """Ranges taken from the real labelled rows, so shapes stay in a real range."""

    def quantiles(name: str, low: float = 0.1, high: float = 0.9) -> tuple[float, float]:
        values = sorted(float(row["features"][name]) for row in real_rows)
        if not values:
            return (1.0, 10.0)
        return (
            values[int(low * (len(values) - 1))],
            values[int(high * (len(values) - 1))],
        )

    fanout_low, fanout_high = quantiles("max_fanout")
    activity_low, activity_high = quantiles("activity_volume")
    breadth_low, breadth_high = quantiles("counterparty_breadth")
    return {
        "peel_depth": (2, max(3, int(fanout_high))),
        "fanin": (max(3, int(breadth_low) + 1), max(6, int(breadth_high * 2))),
        "fanout": (max(2, int(fanout_low)), max(4, int(fanout_high))),
        "activity": (max(6, int(activity_low * 3)), max(20, int(activity_high * 6))),
    }


# How much history a simulated wallet has lived through, against how much of it
# the window sees. A processor's 400 transfers are a sliver of 400,000; an
# ordinary wallet's 40 are all of them. Absolute counts cannot say that; the
# ratio can.
LIFETIME = {
    "payment_processor": 400_000,
    "exchange_hot_wallet": 1_000_000,
    "bridge": 50_000,
    "retail_trader": 600,
}


def generate(real_rows: list[dict], *, per_typology: int = 40, seed: int = SEED, window_blocks: int = 5) -> list[dict]:
    """Build synthetic feature rows: one row per simulated wallet."""

    params = parameters_from(real_rows)
    rng = random.Random(seed)
    rows: list[dict] = []
    for typology in TYPOLOGIES:
        generator = GENERATORS[typology.name]
        for index in range(per_typology):
            events, target = generator(rng, params)
            observed = len([event for event in events if event.from_address == target or event.to_address == target])
            lifetime = LIFETIME.get(typology.name, max(observed, int(observed * rng.uniform(1.0, 2.0))))
            span = [event.block_number for event in events]
            full_age = (max(span) - min(span)) * 12.0 / 86_400.0 if span else 0.0
            events = busiest_window(events, window_blocks)
            profiles = build_profiles(
                events,
                lifetime_transfers={target.lower(): lifetime},
                account_age_days={target.lower(): full_age},
            )
            profile = profiles.get(target.lower())
            if profile is None or profile.event_count < 3:
                continue
            rows.append(
                {
                    "address": target.lower(),
                    "label": typology.label,
                    "source": f"synthetic:{typology.name}",
                    "transfers": profile.event_count,
                    "first_block": profile.first_block,
                    "last_block": profile.last_block,
                    "features": profile.features,
                    "censored": False,
                    "synthetic": True,
                    "typology": typology.name,
                }
            )
    return rows


if __name__ == "__main__":
    import json

    from scripts.ml.train import BUILD_DIR, load_rows

    real = [row for row in load_rows([BUILD_DIR / "positives.jsonl", BUILD_DIR / "negatives-holders.jsonl"]) if not row.get("censored")]
    rows = generate(real)
    out = Path("/tmp/sentinel-ml-build/synthetic.jsonl")
    out.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["typology"]] = counts.get(row["typology"], 0) + 1
    print(json.dumps({"rows": len(rows), "per_typology": counts}, indent=2))
