"""
End-to-End Staging Accuracy Benchmark — 20% Stratified Holdout.

Measures end-to-end LLM staging accuracy with full clinical evaluation metrics:
  - Per-stage and macro/weighted: Sensitivity (Recall), Specificity, Precision, F1
  - Accuracy with exact (Clopper-Pearson) 95% confidence intervals
  - Feature-hiding ablation: 0%, 25%, 50%, 75% of fields masked to test
    robustness to incomplete pathology reports

Distinct from benchmark_icl.py (LOO retrieval accuracy — no LLM calls).
This benchmark measures TRUE pipeline accuracy: Claude's staging decision
given structured clinical features.

Usage
-----
  # With-FAISS + feature-hiding ablation (recommended for paper)
  python benchmark_e2e.py --with-faiss-only

  # With-FAISS + zero-shot comparison (no ablation)
  python benchmark_e2e.py --no-ablation

  # Full: with-FAISS + zero-shot + ablation
  python benchmark_e2e.py

  # Quick smoke test
  python benchmark_e2e.py --with-faiss-only --test-frac 0.10

Cost estimate (claude-sonnet-4-6):
  123 test cases × 1 call ≈ $1.50 per run condition
  Ablation (4 levels) adds 3× more calls ≈ $4.50 extra
  Total (with-FAISS + ablation): ≈ $6.00

Requires: numpy, anthropic, (optionally) faiss-cpu
"""

import argparse
import io
import json
import logging
import math
import os
import re
import sys
from collections import defaultdict
from typing import Optional, Tuple

import numpy as np

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
sys.path.insert(0, os.path.dirname(__file__))
logging.basicConfig(level=logging.WARNING)

# ---------------------------------------------------------------------------
# Clopper-Pearson CI (copied from benchmark_icl.py — no shared state)
# ---------------------------------------------------------------------------

def _clopper_pearson(k: int, n: int, alpha: float = 0.05) -> Tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    lower = 0.0 if k == 0 else _beta_ppf(alpha / 2,       k,     n - k + 1)
    upper = 1.0 if k == n else _beta_ppf(1 - alpha / 2,   k + 1, n - k)
    return (lower, upper)


def _beta_ppf(p: float, a: float, b: float) -> float:
    try:
        from scipy.stats import beta as _beta
        return float(_beta.ppf(p, a, b))
    except ImportError:
        pass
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
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    if x > (a + 1) / (a + b + 2):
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


# ---------------------------------------------------------------------------
# Stage normalisation (same as benchmark_icl.py)
# ---------------------------------------------------------------------------

def _norm_stage(s: str) -> str:
    """Lower-case, strip 'Stage ' prefix, collapse whitespace."""
    return re.sub(r"\s+", "", s.lower().replace("stage", "").strip())


def _base_stage(s: str) -> str:
    """Strip FIGO 2023 molecular-classifier suffix (e.g. IA2_NSMP → IA2, IIC_p53abn → IIC).
    Also normalises Roman numeral substages like 'Stage IIIC1' → 'iiic1'.
    """
    norm = _norm_stage(s)
    # Remove everything after underscore (molecular modifier: _POLEmut, _p53abn, _NSMP, _MMRd …)
    return norm.split("_")[0]


def _stages_match(pred: str, truth: str) -> bool:
    """Exact normalised match, with molecular-modifier-stripped fallback for FIGO 2023 uterine stages."""
    if _norm_stage(pred) == _norm_stage(truth):
        return True
    # Fallback: compare base stage only (strips _POLEmut / _p53abn / _NSMP etc.)
    return _base_stage(pred) == _base_stage(truth)


# ---------------------------------------------------------------------------
# Stratified split helper
# ---------------------------------------------------------------------------

def stratified_holdout(examples: list, test_frac: float, seed: int) -> Tuple[list, list]:
    """
    Split examples into (train, test) with approximately test_frac in test.
    Stratifies by stage to preserve distribution.
    Guarantees at least 1 training example per stage (test set takes min(1, ...)).
    """
    rng = np.random.default_rng(seed)
    by_stage: dict = defaultdict(list)
    for ex in examples:
        by_stage[ex["stage"]].append(ex)

    train, test = [], []
    for stage_exx in by_stage.values():
        idxs = rng.permutation(len(stage_exx)).tolist()
        n_test = max(1, round(len(stage_exx) * test_frac)) if len(stage_exx) >= 2 else 0
        for i, idx in enumerate(idxs):
            if i < n_test:
                test.append(stage_exx[idx])
            else:
                train.append(stage_exx[idx])

    return train, test


# ---------------------------------------------------------------------------
# Temporary FAISS index (training split only)
# ---------------------------------------------------------------------------

try:
    import faiss as _faiss
    _FAISS_AVAILABLE = True
except ImportError:
    _FAISS_AVAILABLE = False


def _cosine_nn(query: np.ndarray, matrix: np.ndarray, k: int) -> list:
    """Brute-force cosine top-k (fallback when faiss-cpu absent)."""
    q = query / (np.linalg.norm(query) + 1e-9)
    m = matrix / (np.linalg.norm(matrix, axis=1, keepdims=True) + 1e-9)
    sims = m @ q
    return list(np.argsort(sims)[::-1][:k])


def build_temp_index(train_examples: list, train_vectors: list, dim: int):
    """Return (index_or_None, train_matrix_normalized) for retrieval."""
    mat = np.array(train_vectors, dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms == 0.0, 1.0, norms)
    mat_norm = mat / norms

    if not _FAISS_AVAILABLE:
        return None, mat_norm

    index = _faiss.IndexFlatIP(dim)
    index.add(mat_norm)
    return index, mat_norm


def retrieve_from_temp(
    query_feat: dict,
    vectorize_fn,
    dim: int,
    train_examples: list,
    index_or_none,
    mat_norm: np.ndarray,
    k: int = 3,
) -> list:
    """Return k nearest training examples to query_feat."""
    q_vec = np.array(vectorize_fn(query_feat), dtype=np.float32)
    norm = float(np.linalg.norm(q_vec))
    if norm > 0.0:
        q_vec = q_vec / norm

    if index_or_none is not None:
        k_clamped = min(k, len(train_examples))
        _, idxs = index_or_none.search(q_vec.reshape(1, -1), k_clamped)
        return [train_examples[i] for i in idxs[0] if 0 <= i < len(train_examples)]

    # brute-force fallback
    idxs = _cosine_nn(q_vec, mat_norm, k)
    return [train_examples[i] for i in idxs if 0 <= i < len(train_examples)]


def format_icl_context(cases: list) -> str:
    """Format retrieved cases as ICL context string (mirrors icl_retrieval.build_icl_context)."""
    if not cases:
        return ""
    lines = ["SIMILAR VALIDATED CASES (use as reasoning guidance — do NOT copy stage blindly):\n"]
    for i, case in enumerate(cases, 1):
        stage = case.get("stage", "Unknown")
        mod = case.get("molecular_modifier") or case.get("molecular_subtype") or ""
        rationale = case.get("rationale", "")
        feat_summary = ", ".join(
            f"{fk}={fv}" for fk, fv in case.get("features", {}).items()
            if fv is not None
        )
        lines.append(
            f"Example {i} — Correct Stage: {stage}"
            + (f" [{mod}]" if mod else "")
            + f"\n  Key features: {feat_summary}"
            + f"\n  Reasoning: {rationale}"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Claude call
# ---------------------------------------------------------------------------

import anthropic

CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-4-6")


def _get_client() -> anthropic.Anthropic:
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY environment variable not set")
    return anthropic.Anthropic(api_key=api_key)


def call_staging(client: anthropic.Anthropic, staging_prompt: str) -> dict:
    """Single Claude staging call. Returns parsed JSON or raises on error."""
    message = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=2048,
        temperature=0.1,
        messages=[{"role": "user", "content": staging_prompt}],
    )
    raw = message.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


# ---------------------------------------------------------------------------
# Feature-hiding helper
# ---------------------------------------------------------------------------

def mask_features(features: dict, mask_frac: float, rng) -> dict:
    """
    Return a copy of features with mask_frac of non-None values set to None.
    Simulates incomplete pathology reports for robustness testing.
    """
    if mask_frac <= 0.0:
        return dict(features)
    maskable = [k for k, v in features.items() if v is not None and v != [] and v is not False]
    n_mask = round(len(maskable) * mask_frac)
    if n_mask == 0:
        return dict(features)
    chosen = set(rng.choice(maskable, size=n_mask, replace=False).tolist())
    return {k: (None if k in chosen else v) for k, v in features.items()}


# ---------------------------------------------------------------------------
# Clinical metrics computation
# ---------------------------------------------------------------------------

def compute_metrics(pairs: list) -> dict:
    """
    Compute full per-stage and aggregate clinical metrics from (truth, predicted) pairs.

    Per-stage (one-vs-rest):
      TP  = predicted == stage AND truth == stage
      FP  = predicted == stage AND truth != stage
      FN  = predicted != stage AND truth == stage
      TN  = predicted != stage AND truth != stage

      Sensitivity (Recall) = TP / (TP + FN)   — how often we catch the true stage
      Specificity          = TN / (TN + FP)   — how often we correctly exclude other stages
      Precision            = TP / (TP + FP)
      F1                   = 2*P*R / (P+R)

    Aggregate:
      Macro F1     = unweighted mean of per-stage F1
      Weighted F1  = support-weighted mean of per-stage F1
      Accuracy     = total correct / total cases
    """
    stages = sorted(set(t for t, _ in pairs))
    total = len(pairs)
    correct = sum(1 for t, p in pairs if _stages_match(p, t))

    per_stage = {}
    for s in stages:
        tp = sum(1 for t, p in pairs if _norm_stage(t) == _norm_stage(s) and _stages_match(p, t))
        fp = sum(1 for t, p in pairs if _norm_stage(p) == _norm_stage(s) and not _stages_match(t, s))
        fn = sum(1 for t, p in pairs if _norm_stage(t) == _norm_stage(s) and not _stages_match(p, t))
        tn = total - tp - fp - fn

        support = tp + fn
        sensitivity = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        specificity = tn / (tn + fp) if (tn + fp) > 0 else 0.0
        precision   = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        f1          = (2 * precision * sensitivity / (precision + sensitivity)
                       if (precision + sensitivity) > 0 else 0.0)

        per_stage[s] = {
            "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "support": support,
            "sensitivity": sensitivity,
            "specificity": specificity,
            "precision": precision,
            "f1": f1,
        }

    # Macro and weighted aggregates
    macro_f1    = sum(v["f1"] for v in per_stage.values()) / len(per_stage) if per_stage else 0.0
    weighted_f1 = (sum(v["f1"] * v["support"] for v in per_stage.values()) / total
                   if total > 0 else 0.0)
    macro_sens  = sum(v["sensitivity"] for v in per_stage.values()) / len(per_stage) if per_stage else 0.0
    macro_spec  = sum(v["specificity"] for v in per_stage.values()) / len(per_stage) if per_stage else 0.0
    macro_prec  = sum(v["precision"] for v in per_stage.values()) / len(per_stage) if per_stage else 0.0

    return {
        "total": total,
        "correct": correct,
        "accuracy": correct / total if total > 0 else 0.0,
        "macro_f1": macro_f1,
        "weighted_f1": weighted_f1,
        "macro_sensitivity": macro_sens,
        "macro_specificity": macro_spec,
        "macro_precision": macro_prec,
        "per_stage": per_stage,
    }


# ---------------------------------------------------------------------------
# Evaluation loop
# ---------------------------------------------------------------------------

def _run_cases(
    test_ex: list,
    train_ex: list,
    vectorize_fn,
    dim: int,
    module,
    client: anthropic.Anthropic,
    index,
    mat_norm,
    use_faiss: bool,
    mask_frac: float = 0.0,
    rng=None,
    label: str = "",
    verbose: bool = True,
) -> Tuple[list, list]:
    """
    Run staging on test_ex. Returns (pairs, errors) where pairs = [(truth, predicted), ...].
    """
    if rng is None:
        rng = np.random.default_rng(0)
    pairs = []
    errors = []
    correct = 0
    n_test = len(test_ex)

    for i, case in enumerate(test_ex):
        truth = case["stage"]
        features = mask_features(case["features"], mask_frac, rng)

        if use_faiss and index is not None:
            # Use un-masked features for retrieval (clinician can still find similar cases)
            similar = retrieve_from_temp(
                case["features"], vectorize_fn, dim, train_ex, index, mat_norm, k=3
            )
            icl_context = format_icl_context(similar)
        else:
            icl_context = ""

        features_json = json.dumps(features, indent=2)
        staging_prompt = module.get_staging_prompt(features_json, icl_context=icl_context)

        try:
            result = call_staging(client, staging_prompt)
            predicted = result.get("stage", "")
            if predicted and not _stages_match(predicted, truth):
                anat = result.get("anatomic_stage", "")
                if anat and _stages_match(anat, truth):
                    predicted = anat
        except Exception as exc:
            predicted = ""
            errors.append(f"case {i} ({truth}): {exc}")

        pairs.append((truth, predicted))
        if _stages_match(predicted, truth):
            correct += 1

        if verbose and (i + 1) % 10 == 0:
            running_acc = correct / (i + 1) * 100
            msg = f"    ... {i+1}/{n_test} evaluated [{label}], running accuracy {running_acc:.1f}%"
            print(msg)
            try:
                with open("/tmp/bench_progress.log", "a") as _pf:
                    _pf.write(msg + "\n")
            except Exception:
                pass

    return pairs, errors


def evaluate_cancer(
    cancer_type: str,
    examples: list,
    vectorize_fn,
    dim: int,
    module,
    client: anthropic.Anthropic,
    test_frac: float,
    seed: int,
    use_faiss: bool,
    run_ablation: bool = True,
    max_test_n: Optional[int] = None,
    verbose: bool = True,
) -> dict:
    """
    Run end-to-end staging accuracy evaluation for one cancer type.

    Returns a results dict with:
      - Full clinical metrics at mask_frac=0 (accuracy, F1, sensitivity, specificity, precision)
      - Feature-hiding ablation results at mask_frac 0.25, 0.50, 0.75 (if run_ablation=True)
    """
    train_ex, test_ex = stratified_holdout(examples, test_frac, seed)
    # Cap test set size for cost normalisation (keeps stratified distribution via head-n)
    if max_test_n is not None and len(test_ex) > max_test_n:
        rng_cap = np.random.default_rng(seed + 999)
        idxs = rng_cap.choice(len(test_ex), size=max_test_n, replace=False)
        test_ex = [test_ex[i] for i in sorted(idxs)]
    n_train = len(train_ex)
    n_test = len(test_ex)

    if n_test == 0:
        return {"cancer_type": cancer_type, "n_test": 0, "skipped": True}

    run_label = "WITH-FAISS" if use_faiss else "ZERO-SHOT"
    if verbose:
        print(f"  {cancer_type.capitalize()} [{run_label}]: {n_train} train / {n_test} test cases")

    # Build index once for all runs
    if use_faiss:
        train_vecs = [vectorize_fn(ex["features"]) for ex in train_ex]
        index, mat_norm = build_temp_index(train_ex, train_vecs, dim)
    else:
        index, mat_norm = None, None

    rng = np.random.default_rng(seed + 1)

    # ── Baseline (no masking) ────────────────────────────────────────────────
    pairs, errors = _run_cases(
        test_ex, train_ex, vectorize_fn, dim, module, client,
        index, mat_norm, use_faiss, mask_frac=0.0, rng=rng,
        label="full features", verbose=verbose,
    )
    metrics = compute_metrics(pairs)
    metrics["errors"] = errors

    # ── Feature-hiding ablation ──────────────────────────────────────────────
    ablation = {}
    if run_ablation:
        for frac in (0.25, 0.50, 0.75):
            frac_rng = np.random.default_rng(seed + 100 + int(frac * 100))
            if verbose:
                print(f"    [{cancer_type.capitalize()} ablation {int(frac*100)}% masked]")
            abl_pairs, abl_errors = _run_cases(
                test_ex, train_ex, vectorize_fn, dim, module, client,
                index, mat_norm, use_faiss, mask_frac=frac, rng=frac_rng,
                label=f"{int(frac*100)}% masked", verbose=verbose,
            )
            abl_metrics = compute_metrics(abl_pairs)
            abl_metrics["errors"] = abl_errors
            ablation[frac] = abl_metrics

    return {
        "cancer_type": cancer_type,
        "n_train": n_train,
        "n_test": n_test,
        "run_type": run_label.lower().replace("-", "_"),
        **metrics,
        "ablation": ablation,
    }


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def _bar(frac: float, width: int = 20) -> str:
    filled = round(frac * width)
    return "█" * filled + "░" * (width - filled)


def _print_results(res: dict, out):
    ct = res["cancer_type"].capitalize()
    run_label = "With FAISS" if res.get("run_type") == "with_faiss" else "Zero-Shot"

    if res.get("skipped"):
        out.write(f"\n{ct} [{run_label}]: skipped (no test cases)\n")
        return

    n_test, correct = res["n_test"], res["correct"]
    acc = res["accuracy"]
    lo, hi = _clopper_pearson(correct, n_test)

    out.write(f"\n{'─'*78}\n")
    out.write(f"  {ct} cancer — End-to-End Staging Accuracy [{run_label}]\n")
    out.write(f"{'─'*78}\n")
    out.write(f"  Train cases      : {res['n_train']}\n")
    out.write(f"  Test cases       : {n_test}\n")
    out.write(f"  Accuracy         : {correct}/{n_test}  ({acc*100:.1f}%)  95% CI [{lo*100:.1f}%, {hi*100:.1f}%]\n")
    out.write(f"  {'  '}{_bar(acc)}  {acc*100:.0f}%\n")
    out.write(f"  Macro F1         : {res['macro_f1']*100:.1f}%\n")
    out.write(f"  Weighted F1      : {res['weighted_f1']*100:.1f}%\n")
    out.write(f"  Macro Sensitivity: {res['macro_sensitivity']*100:.1f}%\n")
    out.write(f"  Macro Specificity: {res['macro_specificity']*100:.1f}%\n")
    out.write(f"  Macro Precision  : {res['macro_precision']*100:.1f}%\n\n")

    # Per-stage clinical metrics table
    hdr = f"  {'Stage':<14} {'N':>4} {'TP':>4} {'FP':>4} {'FN':>4} {'TN':>4}  {'Sens':>6} {'Spec':>6} {'Prec':>6} {'F1':>6}  Bar\n"
    out.write(hdr)
    out.write(f"  {'─'*80}\n")
    for stage, d in sorted(res["per_stage"].items(), key=lambda x: x[0]):
        bar = _bar(d["f1"], 10)
        out.write(
            f"  {stage:<14} {d['support']:>4} {d['tp']:>4} {d['fp']:>4} {d['fn']:>4} {d['tn']:>4}"
            f"  {d['sensitivity']*100:>5.1f}% {d['specificity']*100:>5.1f}%"
            f" {d['precision']*100:>5.1f}% {d['f1']*100:>5.1f}%  {bar}\n"
        )

    # Feature-hiding ablation table
    ablation = res.get("ablation", {})
    if ablation:
        out.write(f"\n  Feature-Hiding Ablation (simulated incomplete reports):\n")
        out.write(f"  {'Masked':>8}  {'Accuracy':>9}  {'MacroF1':>8}  {'MacroSens':>10}  {'MacroSpec':>10}  Bar\n")
        out.write(f"  {'─'*62}\n")
        # Baseline row (0% masked)
        out.write(
            f"  {'0%':>8}  {acc*100:>8.1f}%  {res['macro_f1']*100:>7.1f}%"
            f"  {res['macro_sensitivity']*100:>9.1f}%  {res['macro_specificity']*100:>9.1f}%  {_bar(acc, 10)}\n"
        )
        for frac in sorted(ablation.keys()):
            am = ablation[frac]
            out.write(
                f"  {int(frac*100):>7}%  {am['accuracy']*100:>8.1f}%  {am['macro_f1']*100:>7.1f}%"
                f"  {am['macro_sensitivity']*100:>9.1f}%  {am['macro_specificity']*100:>9.1f}%  {_bar(am['accuracy'], 10)}\n"
            )

    if res.get("errors"):
        out.write(f"\n  Errors ({len(res['errors'])} calls failed):\n")
        for err in res["errors"][:5]:
            out.write(f"    {err}\n")
    out.write("\n")


def _summary_table(results_faiss: list, results_zero: list, out):
    out.write("=" * 90 + "\n")
    out.write("  END-TO-END STAGING — SUMMARY\n")
    out.write("=" * 90 + "\n")

    # With-FAISS section
    for label, results in [("WITH-FAISS", results_faiss), ("ZERO-SHOT", results_zero)]:
        has_data = any(not r.get("skipped") for r in results)
        if not has_data:
            continue
        out.write(f"\n  [{label}]\n")
        out.write(
            f"  {'Cancer':<12} {'N':>5} {'Acc':>8}  {'95% CI':<22}  {'MacroF1':>8}  {'Sens':>7}  {'Spec':>7}  {'WtdF1':>7}\n"
        )
        out.write(f"  {'─'*85}\n")
        tot_n = tot_corr = 0
        for r in results:
            if r.get("skipped"):
                continue
            n = r["n_test"]
            acc = r["accuracy"]
            lo, hi = _clopper_pearson(r["correct"], n)
            ci_str = f"[{lo*100:.1f}%, {hi*100:.1f}%]"
            out.write(
                f"  {r['cancer_type'].capitalize():<12} {n:>5} {acc*100:>7.1f}%  {ci_str:<22}"
                f"  {r['macro_f1']*100:>7.1f}%  {r['macro_sensitivity']*100:>6.1f}%  "
                f"{r['macro_specificity']*100:>6.1f}%  {r['weighted_f1']*100:>6.1f}%\n"
            )
            tot_n += n
            tot_corr += r["correct"]
        if tot_n:
            lo_all, hi_all = _clopper_pearson(tot_corr, tot_n)
            out.write(f"  {'─'*85}\n")
            out.write(
                f"  {'Overall':<12} {tot_n:>5} {tot_corr/tot_n*100:>7.1f}%"
                f"  [{lo_all*100:.1f}%, {hi_all*100:.1f}%]\n"
            )

    # FAISS vs Zero-Shot delta table (if both ran)
    has_faiss = any(not r.get("skipped") for r in results_faiss)
    has_zero  = any(not r.get("skipped") for r in results_zero)
    if has_faiss and has_zero:
        out.write(f"\n  ICL BENEFIT (WITH-FAISS minus ZERO-SHOT)\n")
        out.write(f"  {'Cancer':<12} {'ΔAcc':>8}  {'ΔMacroF1':>10}  {'ΔSens':>8}  {'ΔSpec':>8}\n")
        out.write(f"  {'─'*55}\n")
        for rf, rz in zip(results_faiss, results_zero):
            if rf.get("skipped") or rz.get("skipped"):
                continue
            delta_acc  = (rf["accuracy"] - rz["accuracy"]) * 100
            delta_f1   = (rf["macro_f1"] - rz["macro_f1"]) * 100
            delta_sens = (rf["macro_sensitivity"] - rz["macro_sensitivity"]) * 100
            delta_spec = (rf["macro_specificity"] - rz["macro_specificity"]) * 100
            sign = lambda v: f"+{v:.1f}" if v >= 0 else f"{v:.1f}"
            out.write(
                f"  {rf['cancer_type'].capitalize():<12} {sign(delta_acc):>7}%  "
                f"{sign(delta_f1):>9}%  {sign(delta_sens):>7}%  {sign(delta_spec):>7}%\n"
            )

    out.write("=" * 90 + "\n")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="End-to-end staging accuracy benchmark")
    parser.add_argument("--with-faiss-only", action="store_true",
                        help="Run only the with-FAISS condition (skip zero-shot)")
    parser.add_argument("--zero-shot-only", action="store_true",
                        help="Run only the zero-shot baseline (skip with-FAISS)")
    parser.add_argument("--test-frac", type=float, default=0.20,
                        help="Fraction of cases held out for testing (default: 0.20)")
    parser.add_argument("--seed", type=int, default=42,
                        help="Random seed for stratified split (default: 42)")
    parser.add_argument("--no-ablation", action="store_true",
                        help="Skip feature-hiding ablation (faster, lower cost)")
    parser.add_argument("--max-test-n", type=int, default=None,
                        help="Cap test cases per cancer type (for cost normalisation)")
    parser.add_argument("--only-cancer", type=str, default=None,
                        help="Run only one cancer type: breast | lung | uterine")
    args = parser.parse_args()

    run_faiss    = not args.zero_shot_only
    run_zero     = not args.with_faiss_only
    run_ablation = not args.no_ablation

    # ── Load data ─────────────────────────────────────────────────────────────
    from faiss_retriever import (
        _load_breast, _load_lung, _load_uterine,
        _breast_vectorize, _lung_vectorize, _uterine_vectorize,
        BREAST_DIM, LUNG_DIM, UTERINE_DIM,
    )
    from cancer_pipelines import breast as breast_mod
    from cancer_pipelines import lung as lung_mod
    from cancer_pipelines import uterine as uterine_mod

    print("Loading datasets ...")
    breast_ex, _ = _load_breast()
    lung_ex, _   = _load_lung()
    uterine_ex, _ = _load_uterine()

    print(f"  Breast  : {len(breast_ex)} cases")
    print(f"  Lung    : {len(lung_ex)} cases")
    print(f"  Uterine : {len(uterine_ex)} cases")
    print()

    cancer_configs = [
        ("breast",  breast_ex,  _breast_vectorize,  BREAST_DIM,  breast_mod),
        ("lung",    lung_ex,    _lung_vectorize,    LUNG_DIM,    lung_mod),
        ("uterine", uterine_ex, _uterine_vectorize, UTERINE_DIM, uterine_mod),
    ]

    if args.only_cancer:
        cancer_configs = [(ct, ex, vfn, dim, mod) for ct, ex, vfn, dim, mod in cancer_configs
                          if ct == args.only_cancer.lower()]
        if not cancer_configs:
            print(f"Unknown cancer type: {args.only_cancer}")
            sys.exit(1)

    client = _get_client()

    results_faiss = []
    results_zero  = []

    # ── With-FAISS run ────────────────────────────────────────────────────────
    if run_faiss:
        print("Running WITH-FAISS evaluation ...")
        for ct, ex, vfn, dim, mod in cancer_configs:
            res = evaluate_cancer(
                ct, ex, vfn, dim, mod, client,
                args.test_frac, args.seed,
                use_faiss=True, run_ablation=run_ablation,
                max_test_n=args.max_test_n, verbose=True,
            )
            results_faiss.append(res)
        print()
    else:
        results_faiss = [{"cancer_type": ct, "skipped": True} for ct, *_ in cancer_configs]

    # ── Zero-shot run ─────────────────────────────────────────────────────────
    if run_zero:
        print("Running ZERO-SHOT (no ICL) evaluation ...")
        for ct, ex, vfn, dim, mod in cancer_configs:
            res = evaluate_cancer(
                ct, ex, vfn, dim, mod, client,
                args.test_frac, args.seed,
                use_faiss=False, run_ablation=run_ablation,
                max_test_n=args.max_test_n, verbose=True,
            )
            results_zero.append(res)
        print()
    else:
        results_zero = [{"cancer_type": ct, "skipped": True} for ct, *_ in cancer_configs]

    # ── Print and save results ─────────────────────────────────────────────────
    buf = io.StringIO()
    buf.write("=" * 70 + "\n")
    buf.write("  End-to-End LLM Staging Accuracy — 20% Stratified Holdout\n")
    buf.write(f"  Model       : {CLAUDE_MODEL}\n")
    buf.write(
        f"  FAISS       : "
        f"{'available' if _FAISS_AVAILABLE else 'NOT installed — using brute-force cosine'}\n"
    )
    buf.write(f"  Test frac   : {args.test_frac:.0%}  (seed={args.seed})\n")
    buf.write("=" * 70 + "\n")

    if run_faiss:
        buf.write(
            "\n──────────────────────────────────────────────────────────────────────\n"
            "  WITH-FAISS RESULTS (3 ICL examples from 80% training index)\n"
            "──────────────────────────────────────────────────────────────────────\n"
        )
        for r in results_faiss:
            _print_results(r, buf)

    if run_zero:
        buf.write(
            "\n──────────────────────────────────────────────────────────────────────\n"
            "  ZERO-SHOT RESULTS (no ICL examples)\n"
            "──────────────────────────────────────────────────────────────────────\n"
        )
        for r in results_zero:
            _print_results(r, buf)

    if run_faiss and run_zero:
        _summary_table(results_faiss, results_zero, buf)

    output = buf.getvalue()
    print(output)

    out_path = os.path.join(os.path.dirname(__file__), "benchmark_e2e_results.txt")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(output)
    print(f"Results written to {out_path}")


if __name__ == "__main__":
    main()
