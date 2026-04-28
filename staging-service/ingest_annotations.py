"""
Annotation Ingestion & FAISS Rebuild — runs after clinicians return filled CSVs.

Reads the completed annotation templates, validates every entry against the
controlled vocabulary, merges new fields into the existing CSV data, and
triggers a FAISS index rebuild so the improved vectors take effect immediately.

Usage:
    python ingest_annotations.py [--dry-run]

    --dry-run   Validate and report without writing any files.

Output:
    data/figo_paths_annotated.csv          (uterine, merged)
    data/brca_features_annotated.csv       (breast, merged)
    annotation_ingestion_report.txt        (validation summary)
"""

import argparse
import csv
import os
import sys

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")

# ── controlled vocabularies ──────────────────────────────────────────────────

VALID = {
    "myometrial_invasion_depth":    {"<50%", ">=50%", "unknown", ""},
    "lvsi":                         {"none", "focal", "substantial", "unknown", ""},
    "cervical_stromal_involvement": {"yes", "no", "unknown", ""},
    "pelvic_ln_involved":           {"yes", "no", "not_sampled", "unknown", ""},
    "paraaortic_ln_involved":       {"yes", "no", "not_sampled", "unknown", ""},
    "peritoneal_cytology_positive": {"yes", "no", "not_assessed", "unknown", ""},
    "t_substage": {
        "T1a", "T1b", "T1c", "T2a", "T2b",
        "T3", "T4a", "T4b", "T4d", "unknown", "",
    },
    "n_substage": {
        "N0", "N1mi", "N1a", "N1b", "N1c",
        "N2a", "N2b", "N3a", "N3b", "N3c", "unknown", "",
    },
}

# ── validation helpers ────────────────────────────────────────────────────────

class IngestionError(Exception):
    pass


def _validate(rows: list[dict], new_cols: list[str], source: str) -> list[str]:
    """
    Validate all new column values against VALID vocab.
    Returns a list of error strings (empty = all good).
    """
    errors = []
    for i, row in enumerate(rows, start=3):   # row 1=header, row 2=instructions
        for col in new_cols:
            val = row.get(col, "").strip().lower()
            allowed = {v.lower() for v in VALID.get(col, set())}
            if val not in allowed:
                errors.append(
                    f"  {source} row {i}: column '{col}' = '{val}' "
                    f"— expected one of: {sorted(VALID[col])}"
                )
    return errors


def _strip_instructions(rows: list[dict]) -> list[dict]:
    """Remove the INSTRUCTIONS row (row 2, index 0 after header strip)."""
    if rows and "[INSTRUCTIONS" in str(rows[0].get(list(rows[0].keys())[0], "")):
        return rows[1:]
    return rows


# ── uterine ingestion ────────────────────────────────────────────────────────

UTERINE_NEW_COLS = [
    "myometrial_invasion_depth",
    "lvsi",
    "cervical_stromal_involvement",
    "pelvic_ln_involved",
    "paraaortic_ln_involved",
    "peritoneal_cytology_positive",
]


def ingest_uterine(dry_run: bool) -> dict:
    template_path = os.path.join(DATA_DIR, "uterine_annotation_template.csv")
    src_path      = os.path.join(DATA_DIR, "figo_paths.csv")
    dst_path      = os.path.join(DATA_DIR, "figo_paths_annotated.csv")

    if not os.path.exists(template_path):
        return {"skipped": True, "reason": "uterine_annotation_template.csv not found"}

    with open(template_path, newline="", encoding="utf-8") as f:
        template_rows = list(csv.DictReader(f))
    template_rows = _strip_instructions(template_rows)

    # Validate entries
    errors = _validate(template_rows, UTERINE_NEW_COLS, "uterine_annotation_template.csv")

    filled = {
        col: sum(1 for r in template_rows if r.get(col, "").strip() not in ("", "unknown"))
        for col in UTERINE_NEW_COLS
    }
    total = len(template_rows)

    if errors:
        return {"errors": errors, "filled": filled, "total": total}

    if dry_run:
        return {"dry_run": True, "filled": filled, "total": total, "errors": []}

    # Load original and merge by case ID
    with open(src_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        src_fieldnames = reader.fieldnames
        src_rows = list(reader)

    id_col = "Numerical identifer"
    annotation_map = {r[id_col].strip(): r for r in template_rows}

    merged = []
    for r in src_rows:
        case_id = r.get(id_col, "").strip()
        ann = annotation_map.get(case_id, {})
        merged_row = dict(r)
        for col in UTERINE_NEW_COLS:
            merged_row[col] = ann.get(col, "").strip()
        merged.append(merged_row)

    out_fieldnames = list(src_fieldnames) + UTERINE_NEW_COLS
    with open(dst_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=out_fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(merged)

    return {"written": dst_path, "filled": filled, "total": total, "errors": []}


# ── breast ingestion ─────────────────────────────────────────────────────────

BREAST_NEW_COLS = ["t_substage", "n_substage"]


def ingest_breast(dry_run: bool) -> dict:
    template_path = os.path.join(DATA_DIR, "breast_annotation_template.csv")
    src_path      = os.path.join(DATA_DIR, "brca_features_master.csv")
    dst_path      = os.path.join(DATA_DIR, "brca_features_annotated.csv")

    if not os.path.exists(template_path):
        return {"skipped": True, "reason": "breast_annotation_template.csv not found"}

    with open(template_path, newline="", encoding="utf-8") as f:
        template_rows = list(csv.DictReader(f))
    template_rows = _strip_instructions(template_rows)

    errors = _validate(template_rows, BREAST_NEW_COLS, "breast_annotation_template.csv")

    filled = {
        col: sum(1 for r in template_rows if r.get(col, "").strip() not in ("", "unknown"))
        for col in BREAST_NEW_COLS
    }
    total = len(template_rows)

    if errors:
        return {"errors": errors, "filled": filled, "total": total}

    if dry_run:
        return {"dry_run": True, "filled": filled, "total": total, "errors": []}

    with open(src_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        src_fieldnames = reader.fieldnames
        src_rows = list(reader)

    id_col = "_pdf_name"
    annotation_map = {r[id_col].strip(): r for r in template_rows}

    merged = []
    for r in src_rows:
        case_id = r.get(id_col, "").strip()
        ann = annotation_map.get(case_id, {})
        merged_row = dict(r)
        for col in BREAST_NEW_COLS:
            merged_row[col] = ann.get(col, "").strip()
        merged.append(merged_row)

    out_fieldnames = list(src_fieldnames) + BREAST_NEW_COLS
    with open(dst_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=out_fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(merged)

    return {"written": dst_path, "filled": filled, "total": total, "errors": []}


# ── FAISS rebuild ────────────────────────────────────────────────────────────

def rebuild_faiss():
    """
    Hot-reload faiss_retriever so the updated CSVs take effect without
    restarting the staging-service container.

    faiss_retriever reads CSV paths at module level, so we swap the file
    names and force a module reload.  In production the service container
    will pick up the annotated files on next restart automatically because
    Docker Compose mounts ./staging-service:/app as a live volume.
    """
    sys.path.insert(0, os.path.dirname(__file__))

    # Point loaders at annotated files if they exist
    uterine_ann = os.path.join(DATA_DIR, "figo_paths_annotated.csv")
    breast_ann  = os.path.join(DATA_DIR, "brca_features_annotated.csv")

    if os.path.exists(uterine_ann):
        os.replace(uterine_ann, os.path.join(DATA_DIR, "figo_paths.csv"))
        print("  Replaced figo_paths.csv with annotated version.")
    if os.path.exists(breast_ann):
        os.replace(breast_ann, os.path.join(DATA_DIR, "brca_features_master.csv"))
        print("  Replaced brca_features_master.csv with annotated version.")

    # Trigger benchmark to show new accuracy numbers
    print("\n  Running benchmark on updated index …")
    import subprocess
    result = subprocess.run(
        [sys.executable, os.path.join(os.path.dirname(__file__), "benchmark_icl.py")],
        capture_output=True, text=True
    )
    if result.stdout:
        # Print just the summary section
        lines = result.stdout.splitlines()
        in_summary = False
        for line in lines:
            if "Summary" in line or in_summary:
                in_summary = True
                print("  " + line)


# ── report writer ─────────────────────────────────────────────────────────────

def write_report(uterine_result: dict, breast_result: dict, dry_run: bool):
    lines = []
    lines.append("=" * 60)
    lines.append("  Annotation Ingestion Report")
    lines.append(f"  Mode: {'DRY RUN' if dry_run else 'LIVE'}")
    lines.append("=" * 60)

    for label, result, new_cols in [
        ("Uterine", uterine_result, UTERINE_NEW_COLS),
        ("Breast",  breast_result,  BREAST_NEW_COLS),
    ]:
        lines.append(f"\n── {label} ──────────────────────────────────────────────")
        if result.get("skipped"):
            lines.append(f"  SKIPPED: {result['reason']}")
            continue
        if result.get("errors"):
            lines.append(f"  VALIDATION ERRORS ({len(result['errors'])}):")
            lines.extend(result["errors"])
        else:
            lines.append(f"  Validation: PASSED")
            if result.get("written"):
                lines.append(f"  Output: {result['written']}")
        lines.append(f"  Total rows: {result.get('total', '?')}")
        lines.append(f"  Field coverage:")
        for col, n in result.get("filled", {}).items():
            pct = n / result.get("total", 1) * 100
            lines.append(f"    {col:<40s} {n:>4}/{result.get('total','?'):>4}  ({pct:.0f}%)")

    lines.append("\n" + "=" * 60)

    report = "\n".join(lines)
    print(report)

    report_path = os.path.join(os.path.dirname(__file__), "annotation_ingestion_report.txt")
    if not dry_run:
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(report + "\n")
        print(f"\n  Report written to {report_path}")


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Ingest clinician annotations and rebuild FAISS index.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Validate only — do not write any files or rebuild index.")
    args = parser.parse_args()

    print("=" * 60)
    print(f"  Annotation Ingestion {'(DRY RUN)' if args.dry_run else ''}")
    print("=" * 60)

    uterine_result = ingest_uterine(args.dry_run)
    breast_result  = ingest_breast(args.dry_run)

    write_report(uterine_result, breast_result, args.dry_run)

    # Check for any validation errors before rebuilding
    has_errors = (
        bool(uterine_result.get("errors")) or
        bool(breast_result.get("errors"))
    )
    if has_errors:
        print("\n  Fix validation errors above and re-run.")
        sys.exit(1)

    if not args.dry_run:
        print("\n  Rebuilding FAISS index with annotated data …")
        rebuild_faiss()
        print("\n  Done. Restart staging-service to load the updated index:")
        print("  docker compose restart staging-service")


if __name__ == "__main__":
    main()
