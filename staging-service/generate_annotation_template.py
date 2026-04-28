"""
Annotation Template Generator — ICL Data Quality Improvement.

Produces two CSV templates for clinician annotation:

  data/uterine_annotation_template.csv
    — 366 uterine cases from figo_paths.csv, pre-filled with existing fields.
    — 6 new blank columns: myometrial_invasion_depth, lvsi,
      cervical_stromal_involvement, pelvic_ln_involved,
      paraaortic_ln_involved, peritoneal_cytology_positive.
    — Row 2 is an INSTRUCTIONS row listing valid values for each new column.
    — _priority column (HIGH/MEDIUM/LOW) shows which cases matter most.

  data/breast_annotation_template.csv
    — Rows from brca_features_master.csv where T or N code is ambiguous/missing.
    — 2 new blank columns: t_substage, n_substage.
    — Row 2 is an INSTRUCTIONS row listing valid values.
    — _priority column (HIGH/MEDIUM/LOW).

After clinicians return the filled CSV, run:
    python ingest_annotations.py

to validate entries and rebuild the FAISS index with augmented vectors.

Usage:
    python generate_annotation_template.py
"""

import csv
import os
import re
from collections import defaultdict

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


# ── helpers ──────────────────────────────────────────────────────────────────

def _write_csv(path: str, rows: list[dict], fieldnames: list[str]):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    print(f"  Written: {path}  ({len(rows) - 1} data rows + 1 instruction row)")


def _norm_t(raw: str) -> str:
    """Normalise messy pathologic_T values to standard codes."""
    s = re.sub(r"[^A-Z0-9]", "", str(raw).upper())
    # Handle numeric-only entries like '1' → T1, '2' → T2
    if re.fullmatch(r"\d", s):
        s = "T" + s
    # Strip leading P (pathologic prefix): pT2 → T2
    if s.startswith("PT"):
        s = s[1:]
    # Typo: TL → T1
    s = s.replace("TL", "T1")
    return s


def _t_is_ambiguous(raw: str) -> bool:
    """Return True if the T code lacks a substage or is missing entirely."""
    if not raw or not raw.strip():
        return True
    n = _norm_t(raw)
    # Ambiguous: exactly T1, T2, T3, T4 — no a/b/c suffix
    return bool(re.fullmatch(r"T[1-4]$", n))


def _n_is_ambiguous(raw: str) -> bool:
    """Return True if N code is missing or lacks substage distinction."""
    if not raw or not raw.strip():
        return True
    n = re.sub(r"[^A-Z0-9]", "", str(raw).upper())
    if n.startswith("PN"):
        n = n[1:]
    # N0 is always unambiguous (no substage)
    if n == "N0":
        return False
    # NX — completely unknown
    if "NX" in n:
        return True
    # N1 without MI qualifier is ambiguous (macro vs micro matters for IB vs IIA)
    if re.fullmatch(r"N1$", n):
        return True
    return False


# ── uterine template ─────────────────────────────────────────────────────────

# Stages where myometrial invasion depth changes the substage assignment
_UTERINE_INVASION_CRITICAL = {
    "1A1", "1A2", "1A3", "1B", "1C",
    "IA1", "IA2", "IA3", "IB", "IC",
    "IAmPOLEmut",
}

# Stages where LN status changes the substage (IIIC1 vs IIIC2)
_UTERINE_LN_CRITICAL = {
    "3C1", "3C2", "IIIC1", "IIIC2",
    "3A1", "3A2", "IIIA1", "IIIA2",
    "3B1", "3B2", "IIIB1", "IIIB2",
}


def _uterine_priority(stage: str) -> str:
    """Assign annotation priority to a uterine case."""
    if stage in _UTERINE_INVASION_CRITICAL:
        return "HIGH"      # invasion/LVSI determines substage entirely
    if stage in _UTERINE_LN_CRITICAL:
        return "HIGH"      # LN laterality determines substage
    if stage.startswith(("2", "II")):
        return "MEDIUM"    # cervical involvement
    return "LOW"


def generate_uterine_template():
    src = os.path.join(DATA_DIR, "figo_paths.csv")
    dst = os.path.join(DATA_DIR, "uterine_annotation_template.csv")

    with open(src, newline="", encoding="utf-8") as f:
        raw_rows = list(csv.DictReader(f))

    # New columns to be filled by clinician
    new_cols = [
        "myometrial_invasion_depth",
        "lvsi",
        "cervical_stromal_involvement",
        "pelvic_ln_involved",
        "paraaortic_ln_involved",
        "peritoneal_cytology_positive",
    ]

    # Instruction row — valid values for each new column
    instructions = {
        "Numerical identifer":        "[INSTRUCTIONS — do not edit this row]",
        "2023 FIGO stage postop":     "[existing — do not edit]",
        "FIGO Grade postop":          "[existing — do not edit]",
        "Final histology":            "[existing — do not edit]",
        "Molecular categorization (0=null, 1=p53, 2=MMRd, 3=NSMP, 4=POLE)":
                                      "[existing — do not edit]",
        "Lymph nodes sampled (1=yes, 0=no)":
                                      "[existing — do not edit]",
        "_priority":                  "[HIGH = must fill | MEDIUM = fill if known | LOW = optional]",
        "myometrial_invasion_depth":  "<50% | >=50% | unknown",
        "lvsi":                       "none | focal | substantial | unknown",
        "cervical_stromal_involvement": "yes | no | unknown",
        "pelvic_ln_involved":         "yes | no | not_sampled | unknown",
        "paraaortic_ln_involved":     "yes | no | not_sampled | unknown",
        "peritoneal_cytology_positive": "yes | no | not_assessed | unknown",
    }

    keep_cols = [
        "Numerical identifer",
        "2023 FIGO stage postop",
        "FIGO Grade postop",
        "Final histology",
        "Molecular categorization (0=null, 1=p53, 2=MMRd, 3=NSMP, 4=POLE)",
        "Lymph nodes sampled (1=yes, 0=no)",
        "_priority",
    ]
    fieldnames = keep_cols + new_cols

    # Filter to only staged rows (same as FAISS loader)
    staged = [r for r in raw_rows if r.get("2023 FIGO stage postop", "").strip()]

    rows_out = [instructions]  # row 2 = instructions
    priority_counts = defaultdict(int)

    for r in staged:
        stage = r.get("2023 FIGO stage postop", "").strip()
        priority = _uterine_priority(stage)
        priority_counts[priority] += 1
        row = {col: r.get(col, "").strip() for col in keep_cols}
        row["_priority"] = priority
        for col in new_cols:
            row[col] = ""   # blank — to be filled
        rows_out.append(row)

    _write_csv(dst, rows_out, fieldnames)

    # Coverage summary
    print(f"\n  Uterine annotation priority breakdown:")
    for p in ("HIGH", "MEDIUM", "LOW"):
        print(f"    {p:8s}: {priority_counts[p]} rows")
    print(f"    Stages where annotation changes retrieval accuracy most:")
    print(f"      HIGH  → IA1/IA2/IA3/IB (invasion depth) + IIIC1/C2 (LN laterality)")
    print(f"      MEDIUM → IIA/IIB/IIC (cervical involvement)")


# ── breast template ──────────────────────────────────────────────────────────

def _breast_priority(t_ambig: bool, n_ambig: bool, stage: str) -> str:
    """Assign annotation priority to a breast case."""
    # IIB is the most mis-retrieved stage (10% accuracy)
    if "IIB" in stage or "IIIA" in stage or "IIIC" in stage:
        return "HIGH"
    if t_ambig and n_ambig:
        return "HIGH"
    if t_ambig or n_ambig:
        return "MEDIUM"
    return "LOW"


def generate_breast_template():
    src = os.path.join(DATA_DIR, "brca_features_master.csv")
    dst = os.path.join(DATA_DIR, "breast_annotation_template.csv")

    with open(src, newline="", encoding="utf-8") as f:
        raw_rows = list(csv.DictReader(f))

    new_cols = ["t_substage", "n_substage"]

    keep_cols = [
        "_pdf_name",
        "derived_anatomic_stage",
        "pathologic_T",
        "pathologic_N",
        "pathologic_M",
        "tumor_size_cm",
        "lymph_nodes_positive",
        "_t_ambiguous",
        "_n_ambiguous",
        "_priority",
    ]
    fieldnames = keep_cols + new_cols

    instructions = {
        "_pdf_name":              "[INSTRUCTIONS — do not edit this row]",
        "derived_anatomic_stage": "[existing — do not edit]",
        "pathologic_T":           "[existing — do not edit]",
        "pathologic_N":           "[existing — do not edit]",
        "pathologic_M":           "[existing — do not edit]",
        "tumor_size_cm":          "[existing — do not edit]",
        "lymph_nodes_positive":   "[existing — do not edit]",
        "_t_ambiguous":           "[TRUE = T code missing/no substage]",
        "_n_ambiguous":           "[TRUE = N code missing/no substage qualifier]",
        "_priority":              "[HIGH = must fill | MEDIUM = fill if known | LOW = optional]",
        "t_substage":             "T1a | T1b | T1c | T2a | T2b | T3 | T4a | T4b | T4d | unknown",
        "n_substage":             "N0 | N1mi | N1a | N1b | N1c | N2a | N2b | N3a | N3b | N3c | unknown",
    }

    # Include ALL rows but flag which need annotation — clinician can skip LOW priority
    rows_out = [instructions]
    priority_counts = defaultdict(int)
    needs_annotation = 0

    for r in raw_rows:
        t_raw = r.get("pathologic_T", "")
        n_raw = r.get("pathologic_N", "")
        stage = r.get("derived_anatomic_stage", "").replace("Stage ", "")

        t_ambig = _t_is_ambiguous(t_raw)
        n_ambig = _n_is_ambiguous(n_raw)
        priority = _breast_priority(t_ambig, n_ambig, stage)
        priority_counts[priority] += 1
        if t_ambig or n_ambig:
            needs_annotation += 1

        row = {
            "_pdf_name":              r.get("_pdf_name", ""),
            "derived_anatomic_stage": r.get("derived_anatomic_stage", ""),
            "pathologic_T":           t_raw,
            "pathologic_N":           n_raw,
            "pathologic_M":           r.get("pathologic_M", ""),
            "tumor_size_cm":          r.get("tumor_size_cm", ""),
            "lymph_nodes_positive":   r.get("lymph_nodes_positive", ""),
            "_t_ambiguous":           "TRUE" if t_ambig else "FALSE",
            "_n_ambiguous":           "TRUE" if n_ambig else "FALSE",
            "_priority":              priority,
            "t_substage":             "",   # blank — fill in
            "n_substage":             "",   # blank — fill in
        }
        rows_out.append(row)

    _write_csv(dst, rows_out, fieldnames)

    print(f"\n  Breast annotation priority breakdown:")
    for p in ("HIGH", "MEDIUM", "LOW"):
        print(f"    {p:8s}: {priority_counts[p]} rows")
    print(f"    Rows needing at least one annotation: {needs_annotation}/149")
    print(f"    Focus: IIB (20 cases, 25% accuracy) + IIIA (23 cases, 30%) are highest value")


# ── projected accuracy improvement ──────────────────────────────────────────

def print_accuracy_projection():
    print("""
  ── Projected accuracy improvement after full annotation ──────────────────
  Uterine:
    Current  : 24.3%  (7-dim vector, only grade/histology/mol)
    After    : ~60–70% projected (adding invasion_depth + LVSI breaks the
               IA1/IA2/IA3/IB cluster; 4 vectors that are currently identical
               become separable)
    Key gain : IA1 (0% → ~80%), IA2 (9.9% → ~65%), IB (0% → ~70%)

  Breast:
    Current  : 45.6%  (15-dim, includes T-category ordinal + MOLEC_WEIGHT)
    After    : ~60–65% projected (precise T substage eliminates IIA/IIB/IIIA
               boundary overlap; IIB expected 25% → ~50%+)
    Key gain : IIB (25% → ~50%), IIIA (30% → ~60%), IIIC (0% → ~40%)

  Note: these are retrieval accuracy estimates. Pipeline staging accuracy
  (Claude's final decision) will be higher because Claude reasons over the
  full clinical JSON — ICL examples calibrate it, not determine it.
""")


# ── main ─────────────────────────────────────────────────────────────────────

def main():
    print("=" * 60)
    print("  Annotation Template Generator")
    print("=" * 60)

    print("\n[1/2] Generating uterine annotation template …")
    generate_uterine_template()

    print("\n[2/2] Generating breast annotation template …")
    generate_breast_template()

    print_accuracy_projection()

    print("=" * 60)
    print("  Next steps:")
    print("  1. Open data/uterine_annotation_template.csv in Excel/Sheets")
    print("     — Focus on HIGH priority rows first")
    print("     — Use the INSTRUCTIONS row (row 2) for valid values")
    print("     — Delete the INSTRUCTIONS row before returning the file")
    print()
    print("  2. Open data/breast_annotation_template.csv in Excel/Sheets")
    print("     — Filter _t_ambiguous=TRUE or _n_ambiguous=TRUE")
    print("     — Fill t_substage / n_substage for those rows")
    print("     — Delete the INSTRUCTIONS row before returning the file")
    print()
    print("  3. Return completed CSVs and run:")
    print("     python ingest_annotations.py")
    print("     to validate entries and rebuild the FAISS index.")
    print("=" * 60)


if __name__ == "__main__":
    main()
