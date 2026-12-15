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

## Held-out evaluation - PROVISIONAL, do not quote

The holdout set was split off before any feature or hyper-parameter choice was made and was
scored once. **The result is not trustworthy yet**, for two reasons found after it was first
written, and both are defects in the data rather than in the fit:

1. **The negative class is truncated.** Ordinary wallets were sampled as block participants and
   their transfer history was fetched with a two-page cap. Almost every negative therefore sits
   at exactly 100 transfers (log1p 4.62), while the scam class has a median around 25. The model
   can score well by learning "how much this wallet transacts", which says nothing about scam
   behaviour.
2. **The number moves with the sample.** Adding 21 negatives to the same procedure moved holdout
   ROC AUC from 0.835 to 0.736. A metric that unstable is a sample-size artefact, not a result.

Activity matching was added (`train.py --match-activity`) to select negatives whose transfer-count
spread matches the positives, but the pool barely contains low-activity wallets, so matching only
removed 18 of 120 negatives and the distributions still differ. It needs a negative source that
was never conditioned on recent activity, and an equal fetch depth for both classes.

| Metric | Holdout, provisional | Training half |
| --- | --- | --- |
| Wallets | 90 | 208 |
| ROC AUC | 0.784 | 0.774 |
| PR AUC | 0.871 | 0.838 |
| Precision at 25 | 0.880 | 0.800 |
| Recall at 1% FPR | 0.288 | - |
| Recall at 5% FPR | 0.322 | - |
| Brier | 0.192 | 0.187 |

Bands: **high** at score >= 0.823, **medium** at score >= 0.797 (set from the provisional holdout).

Until the negative sample is rebuilt, treat every figure above as a description of this run and
nothing more. The v1 positive-profile artifact is kept as `models/risk_model-0.1.0.json`.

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
