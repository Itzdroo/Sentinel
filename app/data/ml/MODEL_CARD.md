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

## Held-out evaluation - PROVISIONAL, unvalidated

The holdout is split before any feature or hyper-parameter choice and scored once. **No figure on
this page is trustworthy yet.** Three findings, in the order they arrived:

1. **The first number was an artefact.** The first fit reported 0.835 ROC AUC. Ordinary wallets were
   sampled as block participants and their history was fetched with a page cap, so nearly every
   negative sat at exactly 100 transfers while the scam class had a median near 25. Adding 21
   negatives moved the figure to 0.736, which is what an artefact looks like.
2. **Censoring removes the artefact and most of the signal.** Histories that run past the page cap are
   now dropped from *both* classes, so neither class is "the one that got cut off". With that rule:
   147 scam wallets and 39 ordinary wallets survive, activity spreads overlap (median log transfer
   count 2.83 against 3.09), and holdout ROC AUC is **0.729** on 56 wallets - 44 scam, 12 ordinary.
3. **Most of what is left may still be activity.** `scripts/ml/diagnose.py` reports the transfer count
   on its own at 0.610 ROC AUC on the same holdout, and the full model inside activity bands averages
   0.801 across bands that hold 12-15 wallets each. That is a hint of behaviour signal beyond
   activity, and it is far too small a sample to call evidence.

| Metric | Holdout, provisional | Training half |
| --- | --- | --- |
| Wallets | 56 | 130 |
| ROC AUC | 0.729 | 0.856 |
| PR AUC | 0.880 | - |
| Precision at 25 | 0.880 | - |
| Recall at 1% FPR | 0.091 | - |
| Brier | 0.144 | - |

Precision at 25 is 0.880 against a holdout base rate of 0.786, so the lift is small. Treat the score
as a tie-breaker, not a verdict.

Bands: **high** at score >= 0.992, **medium** at score >= 0.985.

### What the next version needs

- A negative class that is not drawn from block participants: those wallets are active by construction.
  It needs a source of ordinary wallets that is independent of recent activity, at a size of several
  hundred, so a holdout has enough negatives to mean anything (12 is not enough).
- An equal fetch depth for both classes, with censoring reported per class.
- The within-activity analysis run on a sample large enough to distinguish 0.5 from 0.7.

Until then this model should not be quoted as validated, and the app's note says so.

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
