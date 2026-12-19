# Published build rows

The rows a published metric was measured on, copied here by
`python scripts/ml/dataset.py --stage publish` after a build finishes.

- `positives.jsonl`, `negatives.jsonl`, `negatives-holders.jsonl` are the training and held-out rows.
- `external-*.jsonl` are the Etherscan hack-alert and OFAC sanction sets, which never enter training.
- `build-manifest.json` records the label files and their sha256, the sampling seed and budgets, the
  row and censored counts per stage, and the sha256 of every file here.

Each row carries its own `address`, `label`, `source`, `retrieved_at` and `censored` flag, so a
reviewer can trace any single wallet back to the source and the day it was fetched. Everything here
is public chain data: wallet addresses and the features computed from their transfer histories. No
account data, no case data, nothing personal.

Re-running the numbers needs no network and no copying. Point the scripts at these rows:

    CUPEL_ML_BUILD=app/data/ml/build python scripts/ml/evaluate.py
    CUPEL_ML_BUILD=app/data/ml/build python scripts/ml/diagnose.py
    CUPEL_ML_BUILD=app/data/ml/build python scripts/ml/compare_models.py
    CUPEL_ML_BUILD=app/data/ml/build python scripts/ml/train.py

On this 230-row build the shipped artifact scores 0.9498 ROC AUC on the held-out 68 rows
(0.9593 PR AUC, precision at 25 of 1.00), and a refit on the same rows scores 0.9403. Those are the
numbers to expect if the rows here are intact.
