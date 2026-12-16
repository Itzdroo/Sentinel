"""Loading and applying the risk model.

The shipped model is a logistic regression over standardised wallet features,
fitted on a labelled scam class and a matched ordinary-wallet class. That is the
whole reason the layer is explainable: a score is the intercept plus one term
per feature, so each wallet's score can be reported together with the exact
features that produced it. Scoring is plain arithmetic on the model JSON, so
the runtime carries no ML dependency.

The artifact also carries the band cut-offs the score is read against and the
caveat that belongs with it, so a deployed model cannot drift away from the
words used to describe it.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

from app.services.ml.features import FEATURE_LABELS, FEATURE_NAMES, FEATURE_SCHEMA_VERSION


@dataclass(frozen=True)
class Driver:
    """One feature's push on a wallet's score, in log-odds."""

    feature: str
    label: str
    value: float
    weight: float
    contribution: float

    @property
    def raises(self) -> bool:
        return self.contribution > 0


@dataclass(frozen=True)
class RiskModel:
    name: str
    version: str
    trained_on: str
    trained_at: str
    feature_schema_version: str
    decision_threshold: float
    intercept: float
    means: dict[str, float]
    scales: dict[str, float]
    weights: dict[str, float]
    metrics: dict[str, float]
    bands: dict[str, float]
    caveat: str
    dataset: dict

    @classmethod
    def load(cls, path: Path) -> "RiskModel":
        return cls.from_dict(json.loads(Path(path).read_text()))

    @classmethod
    def from_dict(cls, payload: dict) -> "RiskModel":
        schema = str(payload.get("feature_schema_version", ""))
        if schema != FEATURE_SCHEMA_VERSION:
            raise ValueError(
                f"risk model expects feature schema {schema!r}, app computes {FEATURE_SCHEMA_VERSION!r}"
            )
        rows = payload.get("features") or []
        means: dict[str, float] = {}
        scales: dict[str, float] = {}
        weights: dict[str, float] = {}
        for row in rows:
            name = str(row["name"])
            if name not in FEATURE_NAMES:
                raise ValueError(f"risk model has unknown feature {name!r}")
            means[name] = float(row["mean"])
            scales[name] = float(row["scale"]) or 1.0
            weights[name] = float(row["weight"])
        missing = set(FEATURE_NAMES) - set(weights)
        if missing:
            raise ValueError(f"risk model is missing features: {', '.join(sorted(missing))}")
        return cls(
            name=str(payload.get("name", "sentinel-ml-risk")),
            version=str(payload.get("version", "0")),
            trained_on=str(payload.get("trained_on", "")),
            trained_at=str(payload.get("trained_at", "")),
            feature_schema_version=schema,
            decision_threshold=float(payload.get("decision_threshold", 0.5)),
            intercept=float(payload.get("intercept", 0.0)),
            means=means,
            scales=scales,
            weights=weights,
            metrics={str(key): float(value) for key, value in (payload.get("metrics") or {}).items()},
            bands={
                str(key): float(value)
                for key, value in (payload.get("bands") or {"high": 0.75, "medium": 0.5}).items()
            },
            caveat=str(payload.get("caveat", "")),
            dataset=dict(payload.get("dataset") or {}),
        )

    @property
    def high_band(self) -> float:
        return self.bands.get("high", 0.75)

    @property
    def medium_band(self) -> float:
        return self.bands.get("medium", 0.5)

    def score(self, features: dict[str, float]) -> tuple[float, list[Driver]]:
        """Return (probability, drivers sorted by absolute contribution)."""

        logit = self.intercept
        drivers: list[Driver] = []
        for name in FEATURE_NAMES:
            value = float(features.get(name, 0.0))
            standardised = (value - self.means[name]) / self.scales[name]
            contribution = self.weights[name] * standardised
            logit += contribution
            drivers.append(
                Driver(
                    feature=name,
                    label=FEATURE_LABELS[name],
                    value=value,
                    weight=self.weights[name],
                    contribution=contribution,
                )
            )
        probability = 1.0 / (1.0 + math.exp(-max(-60.0, min(60.0, logit))))
        drivers.sort(key=lambda driver: abs(driver.contribution), reverse=True)
        return round(probability, 6), drivers
