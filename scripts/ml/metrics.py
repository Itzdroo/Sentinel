"""Evaluation helpers: logistic fit, ranking metrics, honest splits.

Everything here is plain numpy so the pipeline has no heavy dependency and the
shipped artifact stays a JSON file of weights. A gradient-boosting comparison
lives in ``scripts/ml/compare_models.py`` and needs scikit-learn; the pipeline
that produces the shipped model does not.
"""

from __future__ import annotations

import numpy as np


# -- fitting ---------------------------------------------------------------
def fit_logistic(X: np.ndarray, y: np.ndarray, *, l2: float = 1.0, iters: int = 100) -> tuple[np.ndarray, float]:
    """Newton/IRLS logistic regression with an L2 penalty on the weights.

    The intercept is not penalised, so class balance is absorbed there rather
    than by shrinking every weight towards zero.
    """

    n, d = X.shape
    design = np.hstack([np.ones((n, 1)), X])
    theta = np.zeros(d + 1)
    penalty = np.eye(d + 1) * l2
    penalty[0, 0] = 0.0
    for _ in range(iters):
        logits = design @ theta
        p = 1.0 / (1.0 + np.exp(-np.clip(logits, -60, 60)))
        gradient = design.T @ (p - y) + penalty @ theta
        weights = p * (1 - p)
        hessian = (design * weights[:, None]).T @ design + penalty
        try:
            step = np.linalg.solve(hessian + np.eye(d + 1) * 1e-8, gradient)
        except np.linalg.LinAlgError:
            break
        theta -= step
        if np.max(np.abs(step)) < 1e-9:
            break
    return theta[1:], float(theta[0])


def standardise(X: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    means = X.mean(axis=0)
    scales = X.std(axis=0)
    scales[scales < 1e-9] = 1.0
    return (X - means) / scales, means, scales


def predict(weights: np.ndarray, intercept: float, X: np.ndarray) -> np.ndarray:
    logits = X @ weights + intercept
    return 1.0 / (1.0 + np.exp(-np.clip(logits, -60, 60)))


# -- ranking metrics -------------------------------------------------------
def auc(y: np.ndarray, scores: np.ndarray) -> float:
    """ROC AUC via the rank-sum identity (ties get their average rank)."""

    y = np.asarray(y, dtype=float)
    positives = y.sum()
    negatives = len(y) - positives
    if positives == 0 or negatives == 0:
        return float("nan")
    order = np.argsort(scores, kind="mergesort")
    ranks = np.empty(len(scores), dtype=float)
    sorted_scores = scores[order]
    index = 0
    while index < len(sorted_scores):
        end = index
        while end + 1 < len(sorted_scores) and sorted_scores[end + 1] == sorted_scores[index]:
            end += 1
        ranks[order[index : end + 1]] = (index + end) / 2.0 + 1.0
        index = end + 1
    return float((ranks[y == 1].sum() - positives * (positives + 1) / 2.0) / (positives * negatives))


def average_precision(y: np.ndarray, scores: np.ndarray) -> float:
    y = np.asarray(y, dtype=float)
    order = np.argsort(-scores, kind="mergesort")
    y_sorted = y[order]
    if y_sorted.sum() == 0:
        return float("nan")
    cumulative = np.cumsum(y_sorted)
    precision = cumulative / np.arange(1, len(y_sorted) + 1)
    return float((precision * y_sorted).sum() / y_sorted.sum())


def precision_at_k(y: np.ndarray, scores: np.ndarray, k: int) -> float:
    order = np.argsort(-scores, kind="mergesort")[:k]
    return float(np.asarray(y)[order].mean())


def recall_at_fpr(y: np.ndarray, scores: np.ndarray, fpr: float) -> float:
    """Recall when the threshold is set so that ``fpr`` of negatives are flagged."""

    y = np.asarray(y, dtype=float)
    negatives = scores[y == 0]
    positives = scores[y == 1]
    if len(negatives) == 0 or len(positives) == 0:
        return float("nan")
    threshold = np.quantile(negatives, 1.0 - fpr)
    return float((positives >= threshold).mean())


def threshold_at_fpr(y: np.ndarray, scores: np.ndarray, fpr: float) -> float:
    y = np.asarray(y, dtype=float)
    negatives = scores[y == 0]
    if len(negatives) == 0:
        return 0.5
    return float(np.quantile(negatives, 1.0 - fpr))


def brier(y: np.ndarray, scores: np.ndarray) -> float:
    return float(np.mean((scores - np.asarray(y, dtype=float)) ** 2))


def log_loss(y: np.ndarray, scores: np.ndarray) -> float:
    y = np.asarray(y, dtype=float)
    clipped = np.clip(scores, 1e-9, 1 - 1e-9)
    return float(-np.mean(y * np.log(clipped) + (1 - y) * np.log(1 - clipped)))


def summarise(y: np.ndarray, scores: np.ndarray, *, k: int = 25) -> dict:
    return {
        "n": int(len(y)),
        "positives": int(np.asarray(y).sum()),
        "roc_auc": round(auc(y, scores), 4),
        "pr_auc": round(average_precision(y, scores), 4),
        "precision_at_25": round(precision_at_k(y, scores, min(k, len(y))), 4),
        "recall_at_1pct_fpr": round(recall_at_fpr(y, scores, 0.01), 4),
        "recall_at_5pct_fpr": round(recall_at_fpr(y, scores, 0.05), 4),
        "brier": round(brier(y, scores), 4),
        "log_loss": round(log_loss(y, scores), 4),
    }


# -- splits ----------------------------------------------------------------
def stratified_split(y: np.ndarray, test_fraction: float, seed: int) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    train_idx: list[int] = []
    test_idx: list[int] = []
    for label in (0, 1):
        indices = np.flatnonzero(np.asarray(y) == label)
        rng.shuffle(indices)
        cut = int(round(len(indices) * test_fraction))
        test_idx.extend(indices[:cut].tolist())
        train_idx.extend(indices[cut:].tolist())
    return np.array(sorted(train_idx)), np.array(sorted(test_idx))


def stratified_folds(y: np.ndarray, k: int, seed: int) -> list[np.ndarray]:
    rng = np.random.default_rng(seed)
    folds: list[list[int]] = [[] for _ in range(k)]
    for label in (0, 1):
        indices = np.flatnonzero(np.asarray(y) == label)
        rng.shuffle(indices)
        for position, index in enumerate(indices):
            folds[position % k].append(int(index))
    return [np.array(sorted(fold)) for fold in folds]
