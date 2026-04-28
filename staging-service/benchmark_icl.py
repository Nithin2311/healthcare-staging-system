"""
ICL Retrieval Accuracy Benchmark — Leave-One-Out Evaluation.

Tests the FAISS-based ICL retrieval quality WITHOUT Claude API calls.
For each indexed case, the case is temporarily excluded and the nearest
neighbour is retrieved from the remaining index.  The predicted stage
(top-1 match) is compared to the ground-truth stage.

Index sizes: Breast 147 (15-dim), Lung 106 (9-dim), Uterine 366 (7-dim) = 619 total.

Usage (from inside the staging-service container or local venv):
    python benchmark_icl.py

Output:
    Per-cancer-type accuracy table + per-stage confusion summary.
    Results written to benchmark_results.txt alongside this script.

Requires: numpy, (optionally) faiss-cpu.
Falls back to brute-force cosine similarity if faiss-cpu is not installed.
"""

import csv
import logging
import math
import os
import re
import sys
from collections import defaultdict
from typing import Optional, Tuple

import numpy as np


# ── Clopper-Pearson exact 95% confidence interval ───────────────────────────

def _clopper_pearson(k: int, n: int, alpha: float = 0.05) -> Tuple[float, float]:
    """
    Exact (Clopper-Pearson) binomial confidence interval.

      Lower = Beta(alpha/2;   k,   n-k+1)   [0.0 when k=0]
      Upper = Beta(1-alpha/2; k+1, n-k  )   [1.0 when k=n]

    Uses scipy.stats.beta if available; otherwise falls back to a
    Newton-Raphson solver on the regularised incomplete beta function.
    Accurate to <0.5% for n >= 5.
    """
    if n == 0:
        return (0.0, 1.0)
    lower = 0.0 if k == 0 else _beta_ppf(alpha / 2,       k,     n - k + 1)
    upper = 1.0 if k == n else _beta_ppf(1 - alpha / 2,   k + 1, n - k)
    return (lower, upper)


def _beta_ppf(p: float, a: float, b: float) -> float:
    """Beta quantile: scipy preferred, Newton-Raphson fallback."""
    try:
        from scipy.stats import beta as _beta
        return float(_beta.ppf(p, a, b))
    except ImportError:
        pass
    # Newton-Raphson on regularised incomplete beta
    x = a / (a + b)
    for _ in range(300):
        lbab = math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)
        bpdf = math.exp(
            (a - 1) * math.log(max(x, 1e-300))
            + (b - 1) * math.log(max(1 - x, 1e-300))
            - lbab
        )
        cdf = _ibeta(x, a, b)
        dx = (cdf - p) / max(bpdf, 1e-300)
        x = min(max(x - dx, 1e-9), 1 - 1e-9)
        if abs(dx) < 1e-9:
            break
    return x


def _ibeta(x: float, a: float, b: float) -> float:
    """Regularised incomplete beta I_x(a,b) via Lentz continued fraction."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    if x > (a + 1) / (a + b + 2):          # symmetry for faster convergence
        return 1.0 - _ibeta(1 - x, b, a)
    lbab = math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)
    front = math.exp(a * math.log(x) + b * math.log(1 - x) - lbab) / a
    f = C = 1e-30
    D = 0.0
    for m in range(300):
        for s in (0, 1):
            if m == 0 and s == 0:
                num = 1.0
            elif s == 0:
                num = m * (b - m) * x / ((a + 2*m - 1) * (a + 2*m))
            else:
                num = -(a + m) * (a + b + m) * x / ((a + 2*m) * (a + 2*m + 1))
            D = 1.0 + num * D
            D = 1e-30 if abs(D) < 1e-30 else D
            C = 1.0 + num / C
            C = 1e-30 if abs(C) < 1e-30 else C
            D = 1.0 / D
            delta = C * D
            f *= delta
            if abs(delta - 1.0) < 1e-9:
                return front * (f - 1.0)
    return front * (f - 1.0)

# ── path setup ──────────────────────────────────────────────────────────────
sys.path.insert(0, os.path.dirname(__file__))
logging.basicConfig(level=logging.WARNING)

try:
    import faiss
    _FAISS = True
except ImportError:
    _FAISS = False

from faiss_retriever import (
    DATA_DIR,
    _load_breast, _load_lung, _load_uterine,
    _breast_vectorize, _lung_vectorize, _uterine_vectorize,
    BREAST_DIM, LUNG_DIM, UTERINE_DIM,
)


# ── normalise stage strings for comparison ──────────────────────────────────

def _norm_stage(s: str) -> str:
    """Lower-case, strip 'Stage ' prefix, collapse whitespace."""
    return re.sub(r"\s+", "", s.lower().replace("stage", "").strip())


def _stages_match(pred: str, truth: str) -> bool:
    """Exact match after normalisation."""
    return _norm_stage(pred) == _norm_stage(truth)


# ── brute-force cosine fallback ──────────────────────────────────────────────

def _cosine_nn(query: np.ndarray, matrix: np.ndarray) -> int:
    """Return index of nearest row in matrix (L2-normalised cosine sim)."""
    q = query / (np.linalg.norm(query) + 1e-9)
    m = matrix / (np.linalg.norm(matrix, axis=1, keepdims=True) + 1e-9)
    sims = m @ q
    return int(np.argmax(sims))


# ── leave-one-out evaluation ─────────────────────────────────────────────────

def loo_evaluate(
    examples: list,
    vectors: list,
    vectorize_fn,
    dim: int,
    cancer_type: str,
) -> dict:
    """
    Leave-one-out evaluation.

    For each case i:
      1. Build a temporary index over all cases except i.
      2. Query the index with the vector for case i.
      3. Compare the top-1 retrieved stage to ground-truth stage i.

    Returns a results dict with overall accuracy and per-stage breakdown.
    """
    n = len(examples)
    if n < 2:
        return {"cancer_type": cancer_type, "n": n, "skipped": True}

    mat = np.array(vectors, dtype=np.float32)

    correct = 0
    per_stage: dict = defaultdict(lambda: {"correct": 0, "total": 0})

    for i in range(n):
        truth = examples[i]["stage"]
        # Build index excluding case i
        idx_rows = [j for j in range(n) if j != i]
        sub_mat = mat[idx_rows]

        query = mat[i]

        if _FAISS:
            # Temporary FAISS index (n-1 vectors)
            sub_norm = sub_mat.copy()
            norms = np.linalg.norm(sub_norm, axis=1, keepdims=True)
            sub_norm = sub_norm / np.where(norms == 0, 1.0, norms)
            q_norm = query / (float(np.linalg.norm(query)) or 1.0)
            index = faiss.IndexFlatIP(dim)
            index.add(sub_norm)
            _, indices = index.search(q_norm.reshape(1, -1), 1)
            nn_idx = idx_rows[int(indices[0][0])]
        else:
            local_idx = _cosine_nn(query, sub_mat)
            nn_idx = idx_rows[local_idx]

        predicted = examples[nn_idx]["stage"]
        match = _stages_match(predicted, truth)

        if match:
            correct += 1
        per_stage[truth]["total"] += 1
        if match:
            per_stage[truth]["correct"] += 1

    accuracy = correct / n if n > 0 else 0.0
    return {
        "cancer_type": cancer_type,
        "n": n,
        "correct": correct,
        "accuracy": accuracy,
        "per_stage": dict(per_stage),
    }


# ── formatting helpers ────────────────────────────────────────────────────────

def _bar(frac: float, width: int = 20) -> str:
    filled = round(frac * width)
    return "█" * filled + "░" * (width - filled)


def _print_results(res: dict, out):
    ct = res["cancer_type"].capitalize()
    if res.get("skipped"):
        out.write(f"\n{ct}: skipped (fewer than 2 cases)\n")
        return

    n, correct = res["n"], res["correct"]
    acc = res["accuracy"]
    lo, hi = _clopper_pearson(correct, n)
    out.write(f"\n{'─'*70}\n")
    out.write(f"  {ct} cancer  —  Leave-One-Out Accuracy\n")
    out.write(f"{'─'*70}\n")
    out.write(f"  Cases evaluated : {n}\n")
    out.write(f"  Correct (top-1) : {correct}  ({acc*100:.1f}%)\n")
    out.write(f"  95% CI (C-P)    : [{lo*100:.1f}%, {hi*100:.1f}%]\n")
    out.write(f"  {'  '}{_bar(acc)}  {acc*100:.0f}%\n\n")

    # Per-stage breakdown sorted by stage name (with per-stage CIs)
    out.write(f"  {'Stage':<15} {'Corr':>6} {'Tot':>6} {'Acc':>8}  {'95% CI (C-P)':<22}  Bar\n")
    out.write(f"  {'─'*68}\n")
    for stage, d in sorted(res["per_stage"].items(), key=lambda x: x[0]):
        s_acc = d["correct"] / d["total"] if d["total"] else 0.0
        s_lo, s_hi = _clopper_pearson(d["correct"], d["total"])
        ci_str = f"[{s_lo*100:.1f}%, {s_hi*100:.1f}%]"
        out.write(
            f"  {stage:<15} {d['correct']:>6} {d['total']:>6} "
            f"{s_acc*100:>7.1f}%  {ci_str:<22}  {_bar(s_acc, 12)}\n"
        )
    out.write("\n")


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    print("Loading datasets …")
    breast_ex, breast_vec = _load_breast()
    lung_ex,   lung_vec   = _load_lung()
    uterine_ex, uterine_vec = _load_uterine()

    print(f"  Breast  : {len(breast_ex)} cases")
    print(f"  Lung    : {len(lung_ex)} cases")
    print(f"  Uterine : {len(uterine_ex)} cases")

    print("\nRunning leave-one-out evaluation …")
    results = [
        loo_evaluate(breast_ex,  breast_vec,  _breast_vectorize,  BREAST_DIM,  "breast"),
        loo_evaluate(lung_ex,    lung_vec,    _lung_vectorize,    LUNG_DIM,    "lung"),
        loo_evaluate(uterine_ex, uterine_vec, _uterine_vectorize, UTERINE_DIM, "uterine"),
    ]

    out_path = os.path.join(os.path.dirname(__file__), "benchmark_results.txt")
    lines = []
    lines.append("=" * 60)
    lines.append("  ICL Retrieval Accuracy — Leave-One-Out Benchmark")
    lines.append(f"  FAISS: {'available' if _FAISS else 'NOT installed — using brute-force cosine'}")
    lines.append("=" * 60)

    import io
    buf = io.StringIO()
    buf.write("\n".join(lines) + "\n")
    for r in results:
        _print_results(r, buf)

    # Summary table
    buf.write("=" * 60 + "\n")
    buf.write("  Summary\n")
    buf.write("=" * 60 + "\n")
    buf.write(f"  {'Cancer':<12} {'N':>6} {'Correct':>8} {'Accuracy':>10}  {'95% CI (Clopper-Pearson)'}\n")
    buf.write(f"  {'─'*60}\n")
    total_n = total_correct = 0
    for r in results:
        if not r.get("skipped"):
            lo, hi = _clopper_pearson(r["correct"], r["n"])
            buf.write(
                f"  {r['cancer_type'].capitalize():<12} {r['n']:>6} "
                f"{r['correct']:>8} {r['accuracy']*100:>9.1f}%"
                f"  [{lo*100:.1f}%, {hi*100:.1f}%]\n"
            )
            total_n += r["n"]
            total_correct += r["correct"]
    if total_n:
        lo_all, hi_all = _clopper_pearson(total_correct, total_n)
        buf.write(f"  {'─'*60}\n")
        buf.write(
            f"  {'Overall':<12} {total_n:>6} {total_correct:>8} "
            f"{total_correct/total_n*100:>9.1f}%"
            f"  [{lo_all*100:.1f}%, {hi_all*100:.1f}%]\n"
        )
    buf.write("=" * 60 + "\n")

    output = buf.getvalue()
    print(output)

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(output)
    print(f"Results written to {out_path}")


if __name__ == "__main__":
    main()
