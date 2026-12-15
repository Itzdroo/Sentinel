"""Fit the ML risk layer's model from labelled public wallet data.

v1 is fitted on the positive class only: a public list of labelled scam and
phishing wallets. Each feature's location (mean) and spread (scale) across
those wallets defines the scam-wallet profile, and a wallet's score is how far
above that profile it sits, feature by feature. Weights are uniform because
there is no matched benign sample to fit them against yet; that is the next
training step, and it is called out in the model file and the docs.

Input is the JSON produced by ``scripts/build_ml_dataset.py``:
    [{"address": "0x...", "label": 1, "transfers": [...blockscout items...]}]

Usage:
    python scripts/train_risk_model.py app/data/ml/dataset.json
"""

from __future__ import annotations

import json
import statistics
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.models.schemas import DecodedTransferEvent  # noqa: E402
from app.services.graph_builder import GraphConstructionFactory  # noqa: E402
from app.services.heuristics import ForensicsHeuristicsEngine  # noqa: E402
from app.services.ml.features import FEATURE_NAMES, FEATURE_SCHEMA_VERSION, build_profiles  # noqa: E402


MODEL_PATH = ROOT / "app" / "data" / "ml" / "risk_model.json"
MIN_SCALE = 1e-6


def to_event(item: dict) -> DecodedTransferEvent | None:
    """Map one Blockscout token-transfer row onto the app's event model."""

    token = item.get("token") or {}
    total = item.get("total") or {}
    sender = (item.get("from") or {}).get("hash")
    recipient = (item.get("to") or {}).get("hash")
    if not (sender and recipient and total.get("value") is not None):
        return None
    decimals = int(token.get("decimals") or 0)
    raw_value = int(total["value"])
    return DecodedTransferEvent(
        contract_address=str(token.get("address_hash") or "0x" + "0" * 40),
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=sender,
        to_address=recipient,
        value_raw=max(raw_value, 0),
        amount=raw_value / (10**decimals) if decimals else float(raw_value),
        token_symbol=str(token.get("symbol") or "UNKNOWN"),
        decimals=decimals,
        block_number=int(item["block_number"]),
        block_timestamp=_epoch(item.get("timestamp")),
        tx_hash=str(item.get("transaction_hash") or ""),
        log_index=int(item.get("log_index") or 0),
    )


def _epoch(value: str | None) -> int:
    if not value:
        return 0
    from datetime import datetime, timezone

    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return int(parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp())


def address_features(rows: list[dict], address: str) -> dict[str, float] | None:
    events = [event for event in (to_event(row) for row in rows) if event is not None]
    if not events:
        return None
    graph = GraphConstructionFactory().build(events, max_depth=1)
    findings = ForensicsHeuristicsEngine().analyze(graph, events)
    profiles = build_profiles(events, findings=findings)
    profile = profiles.get(address.lower())
    return profile.features if profile else None


def main() -> None:
    source = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "app" / "data" / "ml" / "dataset.json")
    dataset = json.loads(source.read_text())
    positives = [row for row in dataset if row.get("label") == 1]

    vectors = [features for row in positives if (features := address_features(row["transfers"], row["address"]))]
    if len(vectors) < 20:
        raise SystemExit(f"need at least 20 usable labelled wallets, got {len(vectors)}")

    # Temperature folded into the weights: a wallet sitting three standard
    # deviations above the labelled profile on every feature reaches the
    # high band, while an average scam wallet stays at the 0.5 threshold.
    weight = round(3.0 / len(FEATURE_NAMES), 6)
    features = []
    for name in FEATURE_NAMES:
        values = [vector[name] for vector in vectors]
        features.append(
            {
                "name": name,
                "mean": round(statistics.fmean(values), 6),
                "scale": round(max(statistics.pstdev(values), MIN_SCALE), 6),
                "weight": weight,
            }
        )

    scores = [_score(vector, features) for vector in vectors]
    model = {
        "name": "sentinel-ml-risk",
        "version": "0.1.0",
        "trained_at": date.today().isoformat(),
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "decision_threshold": 0.5,
        "intercept": 0.0,
        "trained_on": (
            "Public labelled scam and phishing wallet list (ScamSniffer address blacklist); "
            "features computed from each wallet's public ERC-20 transfer history. "
            "Positive-class profile only: no matched benign sample yet."
        ),
        "features": features,
        "metrics": {
            "labelled_wallets": len(vectors),
            "mean_score_on_labelled_set": round(statistics.fmean(scores), 4),
            "p10_score_on_labelled_set": round(sorted(scores)[len(scores) // 10], 4),
            "p90_score_on_labelled_set": round(sorted(scores)[9 * len(scores) // 10], 4),
        },
    }
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    MODEL_PATH.write_text(json.dumps(model, indent=2) + "\n")
    print(f"wrote {MODEL_PATH} from {len(vectors)} labelled wallets")
    print(json.dumps(model["metrics"], indent=2))


def _score(vector: dict[str, float], features: list[dict]) -> float:
    import math

    total = sum(
        item["weight"] * (vector[item["name"]] - item["mean"]) / item["scale"] for item in features
    )
    return round(1.0 / (1.0 + math.exp(-max(-60.0, min(60.0, total)))), 6)


if __name__ == "__main__":
    main()
