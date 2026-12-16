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

## Window-relative features: what share of a wallet's life this window sees

Absolute transfer counts cannot tell a payment processor from a scam wallet: 400 transfers in a case
window is a sliver of a processor's 400,000 and the whole life of a wallet opened last week. The
model now measures the ratio instead.

Three features, schema `sentinel.ml.v3`:

| Feature | Definition | Why |
| --- | --- | --- |
| `window_share` | transfers in this window / lifetime transfers | 0.001 for a processor, 1.0 for a young wallet |
| `account_age_days` | days between the wallet's first and last observed transfer | a wallet opened for one job is young |
| `activity_rate` | lifetime transfers per day of age | separates a burst from a habit |

Lifetime counts come from Blockscout's per-address counters, floored at what was actually fetched so
a missing counter can never make a wallet look quieter than it is. Features are now computed on the
busiest five-block slice of a wallet's history, which is what a case actually shows the model, rather
than on its whole history.

**What it did to the numbers.** On the real holdout, with the window features and capped wallets kept
in the sample: ROC AUC 0.778, PR AUC 0.777, precision at 25 0.760, recall at 1% FPR 0.211, on 114
holdout wallets from 378 labelled. `window_share` is the first feature the selection step picks, so
it carries real signal.

**Two things this does not yet do.** The windowed model scores *lower* than the previous v2 model
(0.872), which measured a wallet's whole history rather than a five-block slice, so the windowing is
not yet a win on its own and needs a larger sample before it can be called one. And synthetic
training still degrades the real holdout: with the window features the damage fell from -0.088 to
-0.036 ROC AUC, which is progress and still not good enough to ship. The v2 artifact remains the
deployed model until a v3 run beats it on the real holdout.

## Widening the scoring view: what it buys, measured

A case shows the model a handful of blocks. The shipped artifact was scored on labelled wallets twice -
once on a five-block slice of each wallet, once on its wider fetched history - with identical wallets
and an identical holdout (147 wallets, 69 scam):

| Scoring view | ROC AUC | PR AUC | Precision at 25 | Recall at 1% FPR |
| --- | --- | --- | --- | --- |
| Case window only (5 blocks) | 0.505 | 0.520 | 0.52 | 0.362 |
| Widened history | 0.979 | 0.972 | 0.96 | 0.812 |

On this holdout, scoring inside the case window is indistinguishable from chance. Widening the view
restores the model to what it was trained to do. This is the number that justifies the serving change,
and it is the number to quote rather than the sweep.

**What it costs.** Widening runs only for wallets that can appear in the ranking, up to a configured
depth (`ML_HISTORY_PAGES`, default 2 pages), and everything fetched is cached for 24 hours, so a
second trace of the same case costs nothing. On TRON, a TRC-20 transfer lookup is 200 TronGrid credits
and the free tier is 3M credits a day: at the default depth a wallet costs 400 credits, a 25-wallet
case costs 10,000 credits (0.3% of the daily allowance), and the ceiling is about 7,500 widened wallets
per day. At the maximum depth of 10 pages the ceiling falls to about 1,500 wallets a day. On Ethereum
the same widening goes to Blockscout, which has no key but is rate-limited, which is the other reason
the depth is a setting rather than a constant.

## Same-rows comparison: v0.2.0 against v0.3.0

Two numbers from two samples are not a comparison, so both artifacts were scored on identical rows
with an identical holdout (401 wallets, 225 scam, 121 held out):

| Model | ROC AUC | PR AUC | Precision at 25 | Recall at 1% FPR | Brier |
| --- | --- | --- | --- | --- | --- |
| v0.2.0 (previous) | 0.9734 | 0.9726 | 0.96 | 0.397 | 0.0736 |
| v0.3.0 | 0.9770 | 0.9798 | 1.00 | 0.574 | 0.0459 |

The AUC difference is inside the noise of a 121-wallet holdout. What is not noise: recall at a 1%
false-positive rate rises from 0.397 to 0.574, precision at 25 reaches 1.00, and the Brier score
improves from 0.074 to 0.046, which means the scores are better calibrated as well as better ranked.

Note what this also shows: v0.2.0 scores 0.973 here against the 0.872 it reported on its own sample.
Most of the apparent improvement between releases is the sample, not the model. The same-rows table is
the only honest before-and-after, and it is the one to quote.

## Window width, not the ratio: what the ablation and the sweep say

Two experiments, run separately, because changing both at once is what produced the earlier confusing
result.

**Ablation.** Same rows, same split, v2's thirteen features only versus those plus `window_share`,
versus those plus all three window features:

| Feature set | ROC AUC | PR AUC | Precision at 25 | Selected |
| --- | --- | --- | --- | --- |
| v2 features | 0.933 | 0.947 | 0.96 | value retention, send-only share, same-block, out/in |
| v2 + window_share | 0.933 | 0.947 | 0.96 | identical |
| v2 + all three window features | 0.933 | 0.947 | 0.96 | identical |

`window_share` adds nothing there, and the reason is structural: on wallets whose history was fetched
completely, the window is the whole life, so the ratio is 1.0 for every row and carries no information.
It only means something once capped wallets are in the sample, which is the point of having it.

**Window sweep.** Same features, same sample, only the number of blocks each feature is computed over
changes:

| Window | ROC AUC | PR AUC | Precision at 25 | Recall at 1% FPR |
| --- | --- | --- | --- | --- |
| whole history | 0.952 | 0.963 | 1.00 | 0.677 |
| 100 blocks | 0.864 | 0.877 | 0.92 | 0.349 |
| 20 blocks | 0.698 | 0.730 | 0.80 | 0.219 |
| 5 blocks | 0.765 | 0.731 | 0.68 | 0.108 |

The window is the cost, and it is far larger than the 0.09 the earlier run suggested. Narrowing to five
blocks throws away most of the shape the features describe. The 20-versus-5 wobble is noise on a
holdout this size.

**What that means for the product.** The app traces a short block range and scores inside it. These
numbers say a model scored on that slice is much weaker than the same model scored on a wallet's wider
history. The fix is to score on a wider view than the case itself - fetch more of each ranked wallet's
history, cache it - rather than to narrow the features to suit the window. That is a serving change, not
a modelling one, and it is the next thing to build.

**The v0.3.0 artifact** uses the whole fetched history and keeps capped wallets, which the counters now
make safe. On the real holdout: ROC AUC 0.977, PR AUC 0.980, precision at 25 1.00, recall at 1% FPR
0.574, on 121 holdout wallets from 401 labelled. Cross-checked against the external sets it has never
seen: Etherscan hack-tagged wallets land in the high band 69.1% of the time, OFAC-sanctioned 42.6%,
and holdout ordinary wallets 0.0%. The transfer improved along with the holdout, which is the check that
matters; a fit that gained on its own sample and lost on outside lists would have been the negative-class
artefact again.

This sample is not comparable to the 0.872 quoted earlier: the negative pool changed (token holders
only, capped wallets kept) and the scam sample grew to 225. Treat the 0.977 as the number for this
sample, not as an improvement in the model until it is measured on the same rows.

## Adversarial synthetic training: tried, measured, and it did not help

The real labels can only show the shapes that happened to occur in them, and the model has no benign
example of a payment processor or a bridge at all. `scripts/ml/synthetic.py` generates simulated
wallet graphs for ten documented behaviours, each named against the source that describes it:

| Simulated behaviour | Label | Source |
| --- | --- | --- |
| Chain peeling | illicit | Elliptic Typologies Report 2024, 6.1 |
| Mixer pass-through | illicit | Elliptic Typologies Report 2024, 2 |
| Collection wallet | illicit | Elliptic Typologies Report 2025 (pig butchering flows) |
| Airdrop fan-out | illicit | Elliptic Typologies Report 2025 (automated layering) |
| Dispersal dust | illicit | Elliptic Typologies Report 2024, 3.1 |
| Round-trip funding | illicit | Elliptic Typologies Report 2024, 1.3 |
| Payment processor, bridge, exchange hot wallet, retail trader | benign lookalike | the false-positive cases the real data has none of |

Counts, ratios and depths are drawn from the quantiles of the real labelled rows, not chosen by hand.

**The result, on the real holdout, is negative.** Synthetic rows go into the training half only; the
holdout is real data and never touched:

| Training set | ROC AUC | PR AUC | Precision at 25 | Recall at 1% FPR |
| --- | --- | --- | --- | --- |
| Real only (shipped) | 0.872 | 0.905 | 0.920 | 0.432 |
| Real + all 400 simulated | 0.784 | 0.784 | 0.800 | 0.136 |
| Real + 160 benign lookalikes | 0.769 | 0.778 | 0.760 | 0.091 |
| Real + 240 simulated illicit | 0.871 | 0.889 | 0.880 | 0.386 |

Adding simulated data made the model worse on real wallets, and the benign lookalikes did most of the
damage. The likely reason is that the simulated benign wallets are far busier than real ordinary
wallets (a payment processor or an exchange hot wallet in the generator runs to hundreds of
transfers), so the model learns "very high activity means safe" and then mis-ranks the ordinary
wallets that actually appear in a case.

**So the shipped model is still trained on real data only**, and this section exists so the next
person does not repeat the experiment blind. What would make it worth retrying: generate shapes, then
first check that a model trained on simulated data alone *cannot* separate the real holdout. If it
can, the simulation is leaking real structure; if it cannot, the shapes are too far from real wallets
to teach anything. Only a generator that passes that test is worth adding to training.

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
