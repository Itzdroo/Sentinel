# Risk model card

Model `sentinel-ml-risk` version **0.2.0**, feature schema `sentinel.ml.v2`,
trained 2026-12-15. The artifact that ships is `risk_model.json`; every version is kept
under `models/` with its metrics in `models/manifest.json`.

## What it does

Ranks the wallets a case already traced, so an investigator reads the likeliest
intermediaries first instead of working through every address in the graph. It is a
ranking and triage aid attached to one case; it is not an accusation, and it does not
see any chain data the rule engine has not already fetched.

## How the score is built

A logistic model over standardised wallet behaviour. The score is the intercept plus one
term per feature, so every score can be decomposed exactly into the features that
produced it (the API returns the top drivers per wallet).

| Feature | Weight |
| --- | --- |
| number of transfers (`activity_volume`) | -0.901 |
| share of counterparties that sent and received (`roundtrip_ratio`) | -1.420 |
| share of counterparties that only sent (`sender_only_share`) | -0.582 |

Intercept +0.936. Features the selection step rejected carry weight 0 and are
kept in the artifact only so the vector stays aligned with the app.

## What it was trained on

196 wallets from the ScamSniffer public scam/phishing address blacklist against 99 ordinary externally owned wallets sampled from Ethereum blocks inside those scam wallets' own active periods, with public transfer histories read from the Blockscout API.

- 196 scam/phishing wallets (ScamSniffer public blacklist, sampled with a fixed seed)
- 99 ordinary externally owned wallets, era-matched: each one taken from
  a block inside a sampled scam wallet's own active period, excluding contracts, named entities
  and anything on a known list.
- Every feature is rebuilt from the wallet's public ERC-20 transfer history (Blockscout API), so
  anyone can rerun the pipeline.

## Held-out evaluation

The holdout set was split off before any feature or hyper-parameter choice was made and was
scored once.

| Metric | Holdout | Training half |
| --- | --- | --- |
| Wallets | 89 | 206 |
| ROC AUC | 0.835 | 0.853 |
| PR AUC | 0.884 | - |
| Precision at 25 | 0.840 | - |
| Recall at 1% FPR | 0.220 | - |
| Recall at 5% FPR | 0.254 | - |
| Brier | 0.138 | - |

Cross-validated ROC AUC on the training half while choosing features and L2: 0.852.

Bands: **high** at score >= 0.878 (the 1% false-positive point on the holdout),
**medium** at score >= 0.867.

## What this number does not say

- **The negative class is assumed benign, not verified.** An ordinary wallet sampled from a
  block is only "not on any list we hold". Some of them will be unreported scam wallets, which
  makes the measured separation pessimistic rather than optimistic, but it is not a clean label.
- **The sample is small.** 295 wallets, 89 of them held out. A confidence
  interval on a holdout of that size is wide; treat differences smaller than a few points as noise.
- **Class balance is artificial.** The model was fitted on roughly one scam wallet per ordinary
  wallet. Real cases are overwhelmingly ordinary wallets, so the raw score overstates risk.
  Read it as relative risk and use the bands, which are set from the holdout distribution.
- **The training view is a wallet's own history; a case is a short window.** Features are ratios
  and log counts, which keeps them comparable, but a five-block case window is not a 100-transfer
  history. Before these scores are used to compare wallets across cases, the features need
  recomputing inside a short block window and the ranking re-checked there.
- **No Sentinel case has ever been used for training.** There are no solved cases yet. When there
  are, they get a separate evaluation, not a silent retrain.

## Retraining

```bash
python scripts/ml/sources.py                       # refresh the public label lists
python scripts/ml/dataset.py --stage positives
python scripts/ml/dataset.py --stage negatives
python scripts/ml/train.py                         # writes the artifact, manifest and this card
```
