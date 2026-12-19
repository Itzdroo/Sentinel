# Risk model card

Model `cupel-ml-risk` version **0.2.0**, feature schema `cupel.ml.v2`,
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

## Held-out evaluation - first version that survives an activity control

The holdout is split before any feature or hyper-parameter choice and scored once.

**How the negative class was rebuilt.** The first attempt sampled ordinary wallets from block
transactions, which are wallets caught transacting: nearly all of them ran past the fetch page cap
and the model learned activity level instead of behaviour. Ordinary wallets are now sampled from
token holder lists, away from the exchange-heavy top of each list, and any history that runs past
the page cap is dropped from **both** classes. That gives 147 scam wallets and 162 ordinary wallets,
matched down to 135 so their activity spread matches the scam class.

| Metric | Holdout (84 wallets: 44 scam, 40 ordinary) |
| --- | --- |
| ROC AUC | 0.872 |
| PR AUC | 0.904 |
| Precision at 25 | 0.920 |
| Recall at 1% FPR | 0.432 |
| Recall at 5% FPR | 0.591 |
| Brier | 0.140 |

**Every number in that table is an upper bound, not an estimate.** They were measured on wallets whose
transfer history fit inside the fetch page cap. A wallet busier than the cap was dropped from both
classes, and in this sample that removed the busiest ordinary wallets: 51 of the 177 ordinary wallets
in the evaluation population. Busy wallets are what the activity features rank highest, so restoring
them can only add high-scoring non-scam wallets to the top of the ranking. Three of them inside the top
25 would take precision at 25 from 0.920 to 0.80. The ROC AUC, PR AUC, recall at fixed FPR and Brier
figures carry the same bias for the same reason, and none of them should be quoted without this
paragraph.

**Two different 0.92s, which agree by coincidence.** The 0.920 precision at 25 above is this holdout:
84 wallets, 44 scam and 40 ordinary, from the training build. The frozen evaluation set in
`app/data/ml/frozen_set.json` also reports precision at 25 of 0.92, on 284 wallets after its own
censoring. They are separate measurements on separate samples. The frozen set's number is the one that
moves only when the model or the data source changes, and its censored rows are the same busy
population described above, so the same caveat applies to it for the same reason.

Cross-validated ROC AUC on the training half while choosing features and L2: 0.944.
Bands: **high** at score >= 0.948, **medium** at score >= 0.856.

**The activity control is the point.** `scripts/ml/diagnose.py` scores the transfer count on its own
at 0.455 ROC AUC on the same holdout, and the model inside four activity bands averages 0.868
(0.795 / 0.848 / 0.929 / 0.900). So the separation is not activity level wearing a different name,
which is what the two earlier versions were.

**What is still wrong with it.** The negative class is one population: wallets that hold a token. The
strongest feature is value retained versus value moved, and a legitimate wallet that moves value
straight through - a trader, a payment processor, a bridge user - will look like a scam wallet to
this model. That is a false-positive risk stated plainly, not a caveat to bury. The score ranks
wallets for a human to look at; it does not decide anything.

**Not yet done.** No external source has been used to test it (Etherscan hack tags and OFAC sanctions
are fetched and waiting), and 40 ordinary wallets in a holdout is still a small sample.

## External validation: two sources the model never saw

`scripts/ml/evaluate.py` scores the shipped artifact on label sets that were never in training and
that were produced by other processes entirely. This is the test a claim has to survive, because a
model can separate its own holdout and still know nothing transferable.

| Set | Wallets | Mean score | Share in high band | Share in medium band |
| --- | --- | --- | --- | --- |
| Holdout scam wallets | 44 | 0.753 | 0.432 | 0.591 |
| Holdout ordinary wallets | 40 | 0.253 | 0.025 | 0.050 |
| Etherscan "Hack Alert" tags | 78 | 0.772 | 0.282 | 0.500 |
| OFAC sanctioned addresses | 61 | 0.576 | 0.230 | 0.344 |

Read against the ordinary-wallet column, the model puts Etherscan's hack-tagged wallets in its high
band about eleven times as often as it puts ordinary wallets there, and OFAC-sanctioned addresses
about nine times as often. Neither list was used in training, and sanctions are labelled by a
government process rather than by a scam detector, so the behaviour it learned is not specific to one
provider's definition of a scam.

The two external sets score below the model's own scam class (0.28 and 0.23 against 0.43). That is
what transfer looks like: the lists overlap but are not the same thing, and Etherscan does not say
whether a hack-tagged address is the attacker, an intermediary or a loss address. A model that scored
them as high as its training positives would be suspicious, not impressive.

## Why a logistic model ships when the trees score higher

`scripts/ml/compare_models.py` fits the same rows with the same split and reports the alternatives.
Holdout of 84 wallets:

| Model | ROC AUC | PR AUC | Precision at 25 | Per-wallet explanation |
| --- | --- | --- | --- | --- |
| Logistic (shipped) | 0.872 | 0.905 | 0.920 | exact: intercept plus one term per feature |
| LightGBM, depth 2 | 0.921 | 0.927 | 0.960 | SHAP additive, exact for the trees |
| LightGBM, depth 3 | 0.923 | 0.928 | 0.960 | SHAP additive, exact for the trees |
| Random forest | 0.910 | 0.913 | 0.920 | feature importances only, nothing per wallet |

The boosted trees are ahead by about 0.05 ROC AUC, which on a holdout of 84 wallets is a couple of
wallets either way, not a settled difference. The shipped model stays logistic for one reason: an
investigator has to defend a flag, and "the intercept plus one term per feature" is a sentence
someone can say in a charge sheet, while "SHAP values from a 200-tree ensemble" is not.

If the gap holds when the sample is several times larger, the honest move is to revisit it with SHAP
values and a written explanation of what a SHAP contribution means to a non-specialist. That decision
belongs to Dhruv, not to a pipeline default.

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
- **No Cupel case has ever been used for training.** There are no solved cases yet. When there
  are, they get a separate evaluation, not a silent retrain.

## Retraining

```bash
python scripts/ml/sources.py                       # refresh the public label lists
python scripts/ml/dataset.py --stage positives
python scripts/ml/dataset.py --stage negatives
python scripts/ml/train.py                         # writes the artifact, manifest and this card
```

## Widening the scoring view: what it buys, measured

Production clamps every analysis to `MAX_BLOCK_RANGE` blocks (5 by default), so the model has been
scoring a five-block slice of each wallet a case traces. The shipped artifact scored at several slice
widths, on identical wallets and an identical holdout (147 wallets, 69 scam), only the width changing:

| Scoring view | ROC AUC | PR AUC | scam in high band | ordinary in high band |
| --- | --- | --- | --- | --- |
| 5 blocks (deployed default) | 0.5543 | 0.5755 | 42.0% | 17.9% |
| 20 blocks | 0.6661 | 0.6784 | 36.2% | 12.8% |
| 100 blocks | 0.7755 | 0.7760 | 36.2% | 3.8% |
| 30,000 blocks | 0.9014 | 0.8399 | 39.1% | 3.8% |
| widened history (2 pages) | 0.9469 | 0.9217 | 44.9% | 1.3% |

At the deployed cap the ranking is barely better than chance, the high band fires on 17.9% of ordinary
wallets, and more than half of scam wallets never reach it. At the widened view the same artifact ranks
at 0.947 and the high band fires on 1.3% of ordinary wallets. The recovery is monotone in the width,
which is why this is a serving change rather than a model change: the artifact was never the problem,
the slice it was shown was.

**How the window was constructed.** There are no Cupel cases with labelled outcomes, so the window here
is synthetic: the busiest contiguous slice of a wallet's own history at the chosen width. That is the
most favourable slice a real case could show, so the five-block figure is an upper bound on deployed
performance rather than an estimate of it. A real trace's `from_block` is chosen by the user, usually
the incident window, and has no reason to land on a wallet's busiest moment.

**What these rows are not.** They were measured by rebuilding features offline from fetched
histories, not by running the engine on a case, so they describe the artifact at several scoring widths
rather than the deployed path. The deployed path scores differently: before 19 December it merged the
case window with the fetched history without deduplicating, so every transfer in both was counted twice
and widened scores were depressed by an amount that grew the more of a wallet's history the case window
covered. That is fixed, but no end-to-end measurement of the deployed path exists yet, and until one
does these numbers should not be quoted as what a deployed case scores.

**Limits on the numbers.** Fetches cap at two pages, so the 30,000-block row holds a median of 19
transfers; a real 30,000-block trace sees more events and its features would not be identical, so that
row is directional. The widened column means "the wallet's whole fetched history", not its whole life,
for the same reason. All rows were scored with the shipped v0.2.0 artifact; the retrained artifacts and
their own comparison live on the research branches.

**What it costs.** Widening runs only for wallets that can appear in the ranking, up to `ML_HISTORY_PAGES`
pages each (default 2), and everything fetched is cached for 24 hours, so a second trace of the same case
costs nothing. On Ethereum the fetch is Blockscout, which needs no key but is rate-limited, which is why
the depth is a setting. Setting `ML_HISTORY_PAGES=0` turns widening off and returns the model to
case-window scoring, which the table above says is close to chance.
