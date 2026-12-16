"""Superseded by the pipeline in ``scripts/ml/``.

This script used to build and fit the first version of the risk model. The
pipeline that replaced it is:

    python scripts/ml/sources.py
    python scripts/ml/dataset.py --stage positives
    python scripts/ml/dataset.py --stage negatives
    python scripts/ml/train.py

See ``app/data/ml/README.md``.
"""

from __future__ import annotations

import sys


def main() -> int:
    print(__doc__.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
