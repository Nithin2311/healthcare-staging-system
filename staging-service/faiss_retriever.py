"""
FAISS-based ICL retrieval — Milestone 4.

Replaces the weighted field-matching heuristic with approximate nearest-neighbor
search over full TCGA feature embeddings built from:

  Breast:  data/brca_features_master.csv  (149 rows → 147 indexed, AJCC 8th Ed.)
  Lung:    data/Lung_subset.csv           (106 rows, all staged, AJCC 8th Ed.)
  Uterine: data/figo_paths.csv            (372 rows → 366 indexed, FIGO 2023)

Vectorization:
  Per-cancer-type fixed-dimension float vectors derived from clinical fields.
  Vectors are L2-normalized before indexing → IndexFlatIP == cosine similarity.
  Missing/empty fields encode as 0.0 (neutral contribution after normalization).

Breast vector design note:
  Molecular marker dimensions (ER/PR/HER2/Ki67) are down-weighted by MOLEC_WEIGHT
  (0.35) because they determine prognostic stage modifiers but are orthogonal to
  anatomic T/N/M stage.  An explicit T-category ordinal (dim 14) is derived from
  pathologic_T in the CSV and falls back to size-derived T when unavailable at
  query time.  This prevents adjacent stages (IIA/IIB/IIIA) from collapsing into
  the same cosine neighborhood due to overlapping tumor-size ranges.

Interface (called from icl_retrieval.py):
  faiss_retrieve(features, cancer_type, k) → list[dict]
  faiss_index_sizes()                      → dict[str, int]
"""

import csv
import logging
import os
import re
from typing import Optional

import numpy as np

try:
    import faiss
    _FAISS_AVAILABLE = True
except ImportError:
    _FAISS_AVAILABLE = False

logger = logging.getLogger(__name__)
DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _parse_float(v) -> Optional[float]:
    m = re.search(r"[\d.]+", str(v))
    if m:
        try:
            return float(m.group())
        except ValueError:
            pass
    return None


def _parse_int(v) -> Optional[int]:
    try:
        return int(str(v).strip())
    except (ValueError, AttributeError):
        return None


def _is_positive(v) -> bool:
    s = str(v).strip().lower()
    return s.startswith("pos") or s in ("yes", "true", "1", "present")


# ---------------------------------------------------------------------------
# Breast — brca_features_master.csv
# ---------------------------------------------------------------------------

BREAST_DIM = 15       # +1 for explicit T-category ordinal (dim 14)
MOLEC_WEIGHT = 0.35   # ER/PR/HER2/Ki67 down-weighted — orthogonal to anatomic stage


def _parse_t_category(t_raw: str) -> float:
    """
    Parse a pathologic T code into an ordinal float for the FAISS vector.
    T1=0.25, T2=0.50, T3=0.75, T4=1.0, unknown/missing=0.0.
    Used for index vectors (from CSV pathologic_T column).
    """
    t = re.sub(r"[^A-Z0-9]", "", str(t_raw).upper())
    if t.startswith("PT"):
        t = t[1:]   # strip pathologic prefix: pT2 → T2
    # Typo in some TCGA records: TL → T1
    t = t.replace("TL", "T1")
    if t.startswith("T4"):
        return 1.0
    if t.startswith("T3"):
        return 0.75
    if t.startswith("T2"):
        return 0.5
    if t.startswith("T1"):
        return 0.25
    return 0.0


def _breast_features_from_row(row: dict) -> dict:
    """Convert a brca_features_master.csv row to a staging features dict."""
    size = _parse_float(row.get("tumor_size_cm", "")) or 0.0

    ln_raw = row.get("lymph_nodes_positive", "")
    try:
        ln_count = int(ln_raw)
    except (ValueError, TypeError):
        ln_count = 1 if _is_positive(ln_raw) else 0

    # Derive T-category from explicit pathologic_T code when available;
    # falls back to size-derived ordinal inside _breast_vectorize.
    t_raw = row.get("pathologic_T", "")
    t_cat = _parse_t_category(t_raw)

    # If CSV T code is ambiguous (T1/T2 without substage), derive from size
    if t_cat == 0.0 and size > 0.0:
        if size > 5.0:
            t_cat = 0.75   # T3
        elif size > 2.0:
            t_cat = 0.5    # T2
        else:
            t_cat = 0.25   # T1

    return {
        "histological_type": row.get("histologic_type", "").strip(),
        "nottingham_grade": _parse_int(row.get("nottingham_grade", "")),
        "tumor_size_cm": size,
        "t_category": t_cat,
        "axillary_ln_status": "positive" if ln_count > 0 else "negative",
        "axillary_ln_count_positive": ln_count,
        "er_status": "Positive" if _is_positive(row.get("ER_status", "")) else "Negative",
        "pr_status": "Positive" if _is_positive(row.get("PR_status", "")) else "Negative",
        "her2_status": "Positive" if _is_positive(row.get("HER2_status", "")) else "Negative",
        "ki67_percent": _parse_float(row.get("Ki67_percent", "")),
        "skin_involvement": _is_positive(row.get("skin_involvement", "")),
        "chest_wall_involvement": _is_positive(row.get("chest_wall_involvement", "")),
        "inflammatory_carcinoma": _is_positive(row.get("inflammatory_carcinoma", "")),
        "distant_metastasis": _is_positive(row.get("distant_metastasis", "")),
        "supraclavicular_positive": _is_positive(row.get("supraclavicular_positive", "")),
        "internal_mammary_positive": _is_positive(row.get("internal_mammary_positive", "")),
        "lymphovascular_invasion": _is_positive(row.get("lymphovascular_invasion", "")),
    }


def _breast_vectorize(feat: dict) -> list:
    """
    Fixed 15-dim vector. All dims nominally in [0, 1] before L2 normalization.

    Staging-critical dims (0–2, 7–14) have full weight.
    Molecular marker dims (3–6) are scaled by MOLEC_WEIGHT (0.35) because
    ER/PR/HER2/Ki67 determine prognostic stage modifiers but are orthogonal to
    anatomic T/N/M stage — equal weighting causes IIA/IIB/IIIA to collapse in
    cosine space due to shared molecular profiles.

    Dim 14 — T-category ordinal (T1=0.25, T2=0.5, T3=0.75, T4=1.0):
      Derived from pathologic_T in CSV (index vectors) or inferred from
      tumor_size_cm when pathologic_T is absent (query vectors from Claude).
      Breaks the stage-boundary overlap that caused IIB to score only 10%.
    """
    grade = feat.get("nottingham_grade") or 0
    w = MOLEC_WEIGHT

    # T-category: prefer explicit value (from CSV loader or Claude extraction),
    # fall back to size-derived ordinal when neither is available.
    t_cat = feat.get("t_category") or _parse_t_category(feat.get("pathologic_t") or "") or 0.0
    if t_cat == 0.0:
        size = feat.get("tumor_size_cm") or 0.0
        if feat.get("skin_involvement") or feat.get("chest_wall_involvement"):
            t_cat = 1.0   # T4
        elif size > 5.0:
            t_cat = 0.75  # T3
        elif size > 2.0:
            t_cat = 0.5   # T2
        elif size > 0.0:
            t_cat = 0.25  # T1

    return [
        min(feat.get("tumor_size_cm") or 0.0, 10.0) / 10.0,            # 0  size (cm)
        ((grade - 1) / 2.0) if grade else 0.5,                           # 1  Nottingham grade
        min(feat.get("axillary_ln_count_positive") or 0, 30) / 30.0,    # 2  LN count
        w * (1.0 if str(feat.get("er_status", "")).lower().startswith("pos") else 0.0),   # 3  ER
        w * (1.0 if str(feat.get("pr_status", "")).lower().startswith("pos") else 0.0),   # 4  PR
        w * (1.0 if str(feat.get("her2_status", "")).lower().startswith("pos") else 0.0), # 5  HER2
        w * min(feat.get("ki67_percent") or 0.0, 100.0) / 100.0,        # 6  Ki67
        1.0 if feat.get("skin_involvement") else 0.0,                    # 7  T4 skin
        1.0 if feat.get("chest_wall_involvement") else 0.0,              # 8  T4 chest wall
        1.0 if feat.get("inflammatory_carcinoma") else 0.0,              # 9  T4d
        1.0 if feat.get("distant_metastasis") else 0.0,                  # 10 M1 → Stage IV
        1.0 if feat.get("supraclavicular_positive") else 0.0,            # 11 N3 → IIIC
        1.0 if feat.get("internal_mammary_positive") else 0.0,           # 12 N3
        w * (1.0 if feat.get("lymphovascular_invasion") else 0.0),       # 13 LVI (prognostic)
        t_cat,                                                            # 14 T-category ordinal
    ]


def _breast_molecular_subtype(row: dict) -> str:
    er = _is_positive(row.get("ER_status", ""))
    pr = _is_positive(row.get("PR_status", ""))
    her2 = _is_positive(row.get("HER2_status", ""))
    grade = _parse_int(row.get("nottingham_grade", ""))
    ki67 = _parse_float(row.get("Ki67_percent", ""))

    if not er and not pr and not her2:
        return "Triple Negative"
    if her2:
        return "HER2-enriched"
    if er and not her2:
        if grade == 3 or (ki67 is not None and ki67 >= 15) or not pr:
            return "Luminal B (HER2-)"
        return "Luminal A"
    return "Unknown"


def _derive_breast_stage(feat: dict, t_raw: str, n_raw: str, m_raw: str) -> Optional[str]:
    """
    Derive AJCC 8th Edition anatomic stage from T/N/M codes or fallback to
    clinical feature values (size, LN count, distant metastasis).

    Returns None only if genuinely unresolvable (e.g. T unknown AND size missing).
    M=MX treated as M0 (radiologically absent).
    """
    t = re.sub(r"[^A-Z0-9]", "", t_raw.upper())
    n = re.sub(r"[^A-Z0-9]", "", n_raw.upper())
    m = re.sub(r"[^A-Z0-9]", "", m_raw.upper())

    # Resolve M: M0 / MX / blank → no distant mets; M1* → IV
    if feat.get("distant_metastasis") or (m and "M1" in m and "MX" not in m):
        return "IV"

    # Resolve T from code or fall back to tumor size
    size = feat.get("tumor_size_cm") or 0.0
    skin = feat.get("skin_involvement")
    cw = feat.get("chest_wall_involvement")
    inflam = feat.get("inflammatory_carcinoma")

    if inflam:
        return "IIIB"  # T4d regardless of N/M

    t_num = 0
    if t.startswith("T4"):
        t_num = 4
    elif t.startswith("T3"):
        t_num = 3
    elif t.startswith("T2"):
        t_num = 2
    elif t.startswith("T1"):
        t_num = 1
    elif size > 5.0 or skin or cw:
        t_num = 3 if size > 5.0 else 4
    elif size > 2.0:
        t_num = 2
    elif size > 0.0:
        t_num = 1
    else:
        return None  # genuinely unknown

    if t_num == 4 or skin or cw:
        return "IIIB"

    # Resolve N from code or fall back to LN count
    ln = feat.get("axillary_ln_count_positive") or 0
    micro = feat.get("axillary_ln_micrometastasis", False)
    supra = feat.get("supraclavicular_positive")

    if supra or "N3" in n:
        return "IIIC"
    if "N2" in n or ln >= 4:
        return "IIIA" if t_num <= 3 else "IIIB"
    if "N1" in n and "N1MI" not in n and "N1MI" not in n.replace(" ", ""):
        # N1 (macrometastasis) — T3+N1 → IIIA, else IIB/IIA
        if t_num == 3:
            return "IIIA"
        return "IIB" if t_num == 2 else "IIA"
    if "N1MI" in n.replace(" ", "") or micro:
        return "IB"
    # N0
    if t_num == 3:
        return "IIB"
    if t_num == 2:
        return "IIA"
    return "IA"


def _load_breast() -> tuple:
    path = os.path.join(DATA_DIR, "brca_features_master.csv")
    if not os.path.exists(path):
        logger.warning("[faiss] brca_features_master.csv not found — breast FAISS disabled")
        return [], []

    examples, vectors = [], []
    skipped = 0
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            stage_raw = row.get("derived_anatomic_stage", "").strip()
            t_raw = row.get("pathologic_T", "")
            n_raw = row.get("pathologic_N", "")
            m_raw = row.get("pathologic_M", "")

            feat = _breast_features_from_row(row)

            # Use pre-derived stage if available; otherwise derive from T/N/M + features
            if stage_raw:
                stage = stage_raw.replace("Stage ", "")
            else:
                stage = _derive_breast_stage(feat, t_raw, n_raw, m_raw)
                if stage is None:
                    skipped += 1
                    continue

            vec = _breast_vectorize(feat)
            tcga_id = row.get("_pdf_name", "").split(".")[0] or "TCGA-BRCA"
            subtype = _breast_molecular_subtype(row)
            t_label = t_raw or "T?"
            n_label = n_raw or "N?"
            m_label = m_raw or "M?"

            examples.append({
                "label": f"Stage {stage} — TCGA-BRCA ({tcga_id})",
                "features": feat,
                "stage": stage,
                "molecular_subtype": subtype,
                "rationale": (
                    f"{t_label} {n_label} {m_label} → Stage {stage}. "
                    f"Tumor {feat['tumor_size_cm']:.1f} cm, LN+={feat['axillary_ln_count_positive']}, "
                    f"ER={feat['er_status']}, PR={feat['pr_status']}, HER2={feat['her2_status']}. "
                    f"Subtype: {subtype}. AJCC 8th Edition (TCGA-BRCA)."
                ),
            })
            vectors.append(vec)

    logger.info(f"[faiss] Breast: loaded {len(examples)} cases ({skipped} skipped — T/size unknown)")
    return examples, vectors


# ---------------------------------------------------------------------------
# Lung — Lung_subset.csv (T/N/M → derived features, AJCC 8th Ed table 36-1)
# ---------------------------------------------------------------------------

LUNG_DIM = 9

# Map T-code prefix to representative tumour size (cm)
_T_SIZE: dict = {
    "T1A": 0.8, "T1B": 1.5, "T1C": 2.5,
    "T1": 1.5,
    "T2A": 3.5, "T2B": 4.5,
    "T2": 3.5,
    "T3": 6.0,
    "T4": 7.5,
}


def _lung_features_from_tnm(t: str, n: str, m: str, histology: str) -> dict:
    t_key = re.sub(r"[^A-Z0-9]", "", t.upper())
    # Try specific sub-stage first (T2A before T2)
    size = next(
        (v for k, v in _T_SIZE.items() if t_key.startswith(k)),
        3.5,
    )
    t_num_m = re.search(r"\d", t_key)
    t_num = int(t_num_m.group()) if t_num_m else 2

    n_upper = n.upper().replace("-", "").strip()
    n_num_m = re.search(r"\d", n_upper)
    n_num = int(n_num_m.group()) if n_num_m else 0

    m_upper = re.sub(r"[^A-Z0-9]", "", m.upper())
    pleural_effusion = "M1A" in m_upper
    distant = m_upper in ("M1B", "M1C", "M1") or (
        "M1" in m_upper and not pleural_effusion
    )

    return {
        "histological_type": histology,
        "tumor_size_cm": size,
        "visceral_pleura_invasion": t_num >= 3,
        "mediastinal_invasion": t_num >= 4,
        "ipsilateral_hilar_ln": n_num == 1,
        "ipsilateral_mediastinal_ln": n_num == 2,
        "contralateral_mediastinal_ln": n_num >= 3,
        "malignant_pleural_effusion": pleural_effusion,
        "distant_metastasis": distant,
    }


def _lung_vectorize(feat: dict) -> list:
    """Fixed 9-dim vector. All dims in [0, 1]."""
    return [
        min(feat.get("tumor_size_cm") or 0.0, 10.0) / 10.0,             # 0  size
        1.0 if feat.get("visceral_pleura_invasion") else 0.0,            # 1
        1.0 if feat.get("mediastinal_invasion") else 0.0,                # 2
        1.0 if feat.get("ipsilateral_hilar_ln") else 0.0,                # 3
        1.0 if feat.get("ipsilateral_mediastinal_ln") else 0.0,          # 4
        1.0 if feat.get("contralateral_mediastinal_ln") else 0.0,        # 5
        1.0 if feat.get("malignant_pleural_effusion") else 0.0,          # 6
        1.0 if feat.get("distant_metastasis") else 0.0,                  # 7
        1.0 if "adeno" in str(feat.get("histological_type", "")).lower() else 0.0,  # 8
    ]


# Ambiguous TCGA stage codes that lack an explicit sub-stage (recoverable from T/N/M)
_AMBIGUOUS_LUNG_STAGES = {"I", "II", "III"}


def _derive_lung_stage(t_raw: str, n_raw: str, m_raw: str) -> Optional[str]:
    """
    Derive AJCC 8th Edition NSCLC stage from T/N/M codes.
    NX is treated as N0 (conservative assumption).
    MX is treated as M0 (radiologically absent — TCGA 6th Ed convention).
    Returns None only if T is completely unknown.
    """
    t = re.sub(r"[^A-Z0-9]", "", t_raw.upper())
    n = re.sub(r"[^A-Z0-9]", "", n_raw.upper())
    m = re.sub(r"[^A-Z0-9]", "", m_raw.upper())

    if not t or t in ("T", "TX"):
        return None

    # M resolution — MX treated as M0
    if "M1C" in m:
        return "IVB"
    if "M1B" in m or ("M1" in m and "M1A" not in m and "MX" not in m):
        return "IVA"
    if "M1A" in m:
        return "IVA"

    # N resolution — NX treated as N0
    n_num = 0
    if "N3" in n:
        n_num = 3
    elif "N2" in n:
        n_num = 2
    elif "N1" in n:
        n_num = 1

    # T resolution
    if t.startswith("T4"):
        t_num, t_sub = 4, ""
    elif t.startswith("T3"):
        t_num, t_sub = 3, ""
    elif t.startswith("T2B"):
        t_num, t_sub = 2, "b"
    elif t.startswith("T2A"):
        t_num, t_sub = 2, "a"
    elif t.startswith("T2"):
        t_num, t_sub = 2, "a"   # T2 without substage → IB (same as T2a)
    elif t.startswith("T1C"):
        t_num, t_sub = 1, "c"
    elif t.startswith("T1B"):
        t_num, t_sub = 1, "b"
    elif t.startswith("T1A"):
        t_num, t_sub = 1, "a"
    elif t.startswith("T1"):
        t_num, t_sub = 1, "a"   # T1 without substage → IA1
    else:
        return None

    # AJCC 8th Ed table 36-1 condensed
    if n_num == 0:
        if t_num == 1:
            return {"a": "IA1", "b": "IA2", "c": "IA3"}.get(t_sub, "IA1")
        if t_num == 2:
            return "IIA" if t_sub == "b" else "IB"
        if t_num == 3:
            return "IIB"
        return "IIIA"  # T4 N0
    if n_num == 1:
        if t_num <= 2:
            return "IIB"
        if t_num == 3:
            return "IIIA"
        return "IIIA"  # T4 N1
    if n_num == 2:
        if t_num <= 2:
            return "IIIA"
        return "IIIB"  # T3/T4 N2
    # N3
    if t_num <= 2:
        return "IIIB"
    return "IIIC"  # T3/T4 N3


def _load_lung() -> tuple:
    path = os.path.join(DATA_DIR, "Lung_subset.csv")
    if not os.path.exists(path):
        logger.warning("[faiss] Lung_subset.csv not found — lung FAISS disabled")
        return [], []

    examples, vectors = [], []
    skipped = 0
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            stage_raw = row.get("diagnoses.ajcc_pathologic_stage", "").strip()
            t = row.get("diagnoses.ajcc_pathologic_t", "--").strip()
            n = row.get("diagnoses.ajcc_pathologic_n", "--").strip()
            m = row.get("diagnoses.ajcc_pathologic_m", "--").strip()

            if not stage_raw or stage_raw == "--" or t == "--":
                continue
            stage = stage_raw.replace("Stage ", "").strip()
            if stage in _AMBIGUOUS_LUNG_STAGES:
                derived = _derive_lung_stage(t, n, m)
                if derived is None:
                    skipped += 1
                    continue
                stage = derived

            histology = row.get("diagnoses.primary_diagnosis", "Carcinoma, NOS")
            project = row.get("project.project_id", "TCGA-LUNG")
            submitter = row.get("cases.submitter_id", "")

            feat = _lung_features_from_tnm(t, n, m, histology)
            vec = _lung_vectorize(feat)

            examples.append({
                "label": f"Stage {stage} — {project} ({submitter}) T{t}N{n}M{m}",
                "features": feat,
                "stage": stage,
                "rationale": (
                    f"T={t} N={n} M={m} → Stage {stage}. "
                    f"{histology}, {project}. "
                    f"Tumor {feat['tumor_size_cm']} cm. AJCC 8th Edition (TCGA)."
                ),
            })
            vectors.append(vec)

    logger.info(f"[faiss] Lung: loaded {len(examples)} cases ({skipped} skipped — T unknown)")
    return examples, vectors


# ---------------------------------------------------------------------------
# Uterine / Endometrial — figo_paths.csv (372 cases, FIGO 2023)
# ---------------------------------------------------------------------------
# Vector uses only the 3 fields that overlap with pipeline query features:
#   grade, histological_type, molecular_modifier
# These are the dominant prognostic determinants in FIGO 2023 — molecular
# modifier alone can shift staging by 2+ levels (POLEmut always → prog. IA;
# p53abn always → prog. aggressive stage).
# ---------------------------------------------------------------------------

UTERINE_DIM = 7

# figo_paths "Molecular categorization" → canonical modifier name
_MOL_MAP = {
    "1": "p53abn", "2": "MMRd", "3": "NSMP", "4": "POLEmut",
    "1,2": "p53abn",   # dual → p53abn takes prognostic priority
    "1,3": "p53abn",
    "1,4": "POLEmut",  # POLE dominant per FIGO 2023
    "2,4": "POLEmut",
}

# Numeric stage codes (figo_paths uses "1A1", "2C", etc.) → Roman numeral
_STAGE_NORM = {
    "1A1": "IA1", "1A2": "IA2", "1A3": "IA3",
    "1B": "IB", "1C": "IC",
    "2A": "IIA", "2B": "IIB", "2C": "IIC",
    "2Cmp53abn": "IIC_p53abn",
    "3A1": "IIIA1", "3A2": "IIIA2",
    "3B1": "IIIB1", "3B2": "IIIB2",
    "3C1": "IIIC1", "3C2": "IIIC2",
    "4A": "IVA", "4B": "IVB", "4C": "IVC",
    "IAmPOLEmut": "IA1_POLEmut",
    # already-Roman entries pass through unchanged
}


def _uterine_vectorize(feat: dict) -> list:
    """Fixed 7-dim vector built from grade, histology type, and molecular modifier."""
    grade = feat.get("histological_grade") or 0
    hist = str(feat.get("histological_type", "")).lower()
    mol = str(feat.get("molecular_modifier", "")).lower()

    return [
        ((grade - 1) / 2.0) if grade else 0.5,                          # 0  grade
        1.0 if "endometrioid" in hist else 0.0,                          # 1  histology
        1.0 if "serous" in hist or "papillary" in hist else 0.0,         # 2
        1.0 if "p53" in mol or "p53abn" in mol else 0.0,                 # 3  mol p53abn
        1.0 if "mmr" in mol or "mismatch" in mol else 0.0,               # 4  mol MMRd
        1.0 if "nsmp" in mol else 0.0,                                   # 5  mol NSMP
        1.0 if "pole" in mol else 0.0,                                   # 6  mol POLEmut
    ]


def _load_uterine() -> tuple:
    path = os.path.join(DATA_DIR, "figo_paths.csv")
    if not os.path.exists(path):
        logger.warning("[faiss] figo_paths.csv not found — uterine FAISS disabled")
        return [], []

    examples, vectors = [], []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            stage_raw = row.get("2023 FIGO stage postop", "").strip()
            if not stage_raw:
                continue

            stage = _STAGE_NORM.get(stage_raw, stage_raw)  # normalise or pass through
            grade_raw = row.get("FIGO Grade postop", "").strip()
            grade = _parse_int(grade_raw)
            hist_raw = row.get("Final histology", "").strip()
            mol_code = row.get(
                "Molecular categorization (0=null, 1=p53, 2=MMRd, 3=NSMP, 4=POLE)", ""
            ).strip()
            mol = _MOL_MAP.get(mol_code, None)  # None when 0 or unknown
            tcga_id = row.get("Numerical identifer", "TCGA-UTERINE").strip()

            feat = {
                "histological_type": hist_raw,
                "histological_grade": grade,
                "molecular_modifier": mol or "NSMP",
            }
            vec = _uterine_vectorize(feat)

            examples.append({
                "label": f"Stage {stage} — TCGA-UCEC ({tcga_id})",
                "features": feat,
                "stage": stage,
                "molecular_modifier": mol or "",
                "rationale": (
                    f"FIGO 2023 Stage {stage}. "
                    f"{hist_raw}, Grade {grade_raw}. "
                    f"Molecular: {mol or 'not classified (NSMP default)'}. "
                    f"Source: figo_paths.csv (TCGA-UCEC)."
                ),
            })
            vectors.append(vec)

    logger.info(f"[faiss] Uterine: loaded {len(examples)} cases from figo_paths.csv")
    return examples, vectors


# ---------------------------------------------------------------------------
# FAISS retriever class
# ---------------------------------------------------------------------------

class FaissRetriever:
    """Wraps a FAISS IndexFlatIP over L2-normalized feature vectors."""

    def __init__(self, examples: list, vectors: list, dim: int, name: str = ""):
        self.examples = examples
        self.dim = dim
        self.name = name
        self._index = None

        if not examples or not vectors or not _FAISS_AVAILABLE:
            if not _FAISS_AVAILABLE:
                logger.warning(f"[faiss] faiss-cpu not installed — {name} using heuristic fallback")
            return

        mat = np.array(vectors, dtype=np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms = np.where(norms == 0.0, 1.0, norms)
        mat = mat / norms  # unit sphere → IndexFlatIP == cosine similarity

        self._index = faiss.IndexFlatIP(dim)
        self._index.add(mat)
        logger.info(f"[faiss] {name}: index built with {self._index.ntotal} vectors (dim={dim})")

    def search(self, features: dict, vectorize_fn, k: int) -> list:
        if self._index is None:
            return []
        vec = np.array([vectorize_fn(features)], dtype=np.float32)
        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            vec = vec / norm
        k_clamped = min(k, len(self.examples))
        _, indices = self._index.search(vec, k_clamped)
        return [
            self.examples[i]
            for i in indices[0]
            if 0 <= i < len(self.examples)
        ]

    @property
    def size(self) -> int:
        return self._index.ntotal if self._index is not None else 0


# ---------------------------------------------------------------------------
# Module-level index building (runs once at service startup)
# ---------------------------------------------------------------------------

_breast_examples, _breast_vectors = _load_breast()
_lung_examples, _lung_vectors = _load_lung()
_uterine_examples, _uterine_vectors = _load_uterine()

BREAST_RETRIEVER = FaissRetriever(_breast_examples, _breast_vectors, BREAST_DIM, "breast")
LUNG_RETRIEVER = FaissRetriever(_lung_examples, _lung_vectors, LUNG_DIM, "lung")
UTERINE_RETRIEVER = FaissRetriever(_uterine_examples, _uterine_vectors, UTERINE_DIM, "uterine")


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------

def faiss_retrieve(features: dict, cancer_type: str, k: int = 3) -> list:
    """
    Retrieve top-k similar TCGA cases using FAISS cosine similarity.

    Returns empty list if the FAISS index is unavailable (faiss-cpu not
    installed, CSV missing) — icl_retrieval.py falls back to heuristic.

    Args:
        features:     Extracted clinical features dict from Step 1 of the pipeline.
        cancer_type:  'breast', 'lung', 'uterine', or 'endometrial'.
        k:            Number of nearest neighbors to return.

    Returns:
        List of example dicts with keys: label, features, stage, rationale,
        (optionally) molecular_subtype / molecular_modifier.
        Same format as EXAMPLE_BANK entries in icl_retrieval.py.
    """
    ct = cancer_type.lower()
    if ct == "breast":
        return BREAST_RETRIEVER.search(features, _breast_vectorize, k)
    if ct == "lung":
        return LUNG_RETRIEVER.search(features, _lung_vectorize, k)
    if ct in ("uterine", "endometrial"):
        return UTERINE_RETRIEVER.search(features, _uterine_vectorize, k)
    return []


def faiss_index_sizes() -> dict:
    """Return indexed case counts per cancer type. Used by /health endpoint."""
    return {
        "breast": BREAST_RETRIEVER.size,
        "lung": LUNG_RETRIEVER.size,
        "uterine": UTERINE_RETRIEVER.size,
        "faiss_available": _FAISS_AVAILABLE,
    }
