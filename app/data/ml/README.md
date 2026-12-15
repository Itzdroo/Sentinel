# ML risk layer: model and data

The app scores every wallet a case already traced and ranks them for the
investigator. It does not fetch chain data and it does not re-implement a rule:
the inputs are the decoded events, the transfer graph and the heuristic
findings the rule engine produced for that case.

## How a case is read

1. **Exit hop (structural, not learned).** The first transfer out of the traced
   wallet that does not land on a known exchange, a token contract, a protocol
   contract or a burn address. See `app/services/ml/exit_hop.py`.
2. **Ranking (model).** Every wallet downstream of that hop is scored, and each
   entry lists the features that drove its score.

## The model

A logistic model over twelve wallet features: value out vs in, counterparty
breadth, fan-out inside a short block window, same-block in-and-out, transfer
volume, share of one-off counterparties, value kept vs moved, and boolean flags
for rule findings and exchange touchpoints. The features are computed in
`app/services/ml/features.py`, the same module used for training and scoring.

The score is the intercept plus one term per feature, so a wallet's score can
always be shown with the exact features that produced it. That is the point:
an investigator has to defend a flag, so a score that cannot explain itself is
not usable.

## What it is trained on

`labelled_addresses.json` holds 120 wallets sampled from the public ScamSniffer
scam/phishing blacklist, filtered to those with a real ERC-20 transfer history.
`scripts/build_ml_dataset.py` rebuilds the feature data from the public
Blockscout API and `scripts/train_risk_model.py` fits the model and writes
`risk_model.json`.

**v1 is fitted on the positive class only.** Each feature's mean and spread
across the labelled scam wallets defines the scam-wallet profile, and a wallet's
score says how far above that profile it sits. There is no matched benign
sample yet, so the weights are uniform and the score is a ranking signal, not a
calibrated probability. The next step is a matched benign sample - exchange hot
wallets and ordinary active wallets from the same block windows - so the model
can be fitted on both classes and validated with a proper holdout.

Nothing here is trained on Sentinel's own cases. There are no solved cases yet.

## Retraining

```bash
python scripts/build_ml_dataset.py --out /tmp/sentinel-ml-dataset.json
python scripts/train_risk_model.py /tmp/sentinel-ml-dataset.json
```

`build_ml_dataset.py` reads `labelled_addresses.json`; the dataset file is a
build artifact and is not committed.
