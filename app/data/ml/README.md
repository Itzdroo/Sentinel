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

A logistic model over standardised wallet behaviour: value out vs in,
counterparty breadth, fan-out inside a short block window, same-block in and
out, transfer volume, share of one-off counterparties, value kept vs moved,
distinct tokens moved, active span, burst ratio, share of value sent to one
recipient, share of counterparties that sent and received, share that only sent.
The features are computed in `app/services/ml/features.py`, the same module used
for training and scoring.

The score is the intercept plus one term per feature, so a wallet's score can
always be shown with the exact features that produced it. That is the point:
an investigator has to defend a flag, so a score that cannot explain itself is
not usable.

Only behaviour measured on the wallet's own transfers enters the score. Rule
findings and exchange touchpoints are reported next to the score as separate
evidence, because folding a rule flag into the model would count one signal
twice.

## What it is trained on

Two classes, both rebuilt from public data by `scripts/ml/`:

- **Scam and phishing wallets.** Sampled from the ScamSniffer public address
  blacklist.
- **Ordinary wallets.** Externally owned accounts sampled from blocks inside the
  sampled scam wallets' own active periods, excluding contracts, named entities
  and anything on a known list. Era-matched, so the model cannot learn "old
  wallet" as a proxy for "scam wallet".

`scripts/ml/sources.py` downloads the label lists and records each one's URL,
checksum and retrieval date. `scripts/ml/dataset.py` fetches each wallet's
public ERC-20 transfer history from the Blockscout API, cached on disk, and
writes one feature row per wallet.

The label lists themselves are not committed: they are third-party data that
changes under us, and one command regenerates them.

**No Sentinel case has ever been used for training.** There are no solved cases
yet. When there are, they get a separate evaluation, not a silent retrain.

## Held-out evaluation and its limits

`app/data/ml/MODEL_CARD.md` carries the holdout figures, the band cut-offs and
the caveats that belong with them. Read it before quoting a number anywhere
public. Two of its caveats matter most: the negative class is *assumed* benign
rather than verified, and the model is fitted on an artificial 1:1 class
balance, so the score is relative risk, not case prevalence.

## Retraining

```bash
python scripts/ml/sources.py
python scripts/ml/dataset.py --stage positives
python scripts/ml/dataset.py --stage negatives
python scripts/ml/dataset.py --stage external   # held-out cross-provider sets
python scripts/ml/train.py
```

`train.py` writes a versioned artifact under `models/`, appends `models/manifest.json`,
updates the deployed copy at `app/data/ml/risk_model.json`, and prints the holdout
figures. Dataset and cache files are build artifacts and are not committed.
