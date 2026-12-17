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

Re-running the numbers does not need the network:

    python scripts/ml/train.py            # reads /tmp/cupel-ml-build, so copy these files there first
    python scripts/ml/evaluate.py --write-card

The copy step is deliberate: the scripts read the build directory, and the published rows are the
pinned copy of what that directory held.
