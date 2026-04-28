"""
Breast cancer pipeline.
Feature extraction and AJCC/NCCN TNM staging using ICL + Claude.
Nithin Palyam + Akash Singh — implement feature schema here.
"""

import re

FEATURE_EXTRACTION_PROMPT = """You are a clinical NLP model specialized in breast oncology.

Extract the following clinical features from the pathology report text below.
Return ONLY a valid JSON object with exactly these keys. Use null for any field not mentioned in the report.

Required JSON keys:
{
  "histological_type": "string (e.g. Invasive ductal carcinoma, Invasive lobular carcinoma, DCIS)",
  "nottingham_grade": "integer 1, 2, or 3",
  "tumor_size_cm": "float — largest tumor dimension in cm",
  "tumor_focality": "string: unifocal | multifocal | multicentric",
  "lymphovascular_invasion": "boolean",
  "skin_involvement": "boolean",
  "chest_wall_involvement": "boolean",
  "nipple_involvement": "boolean",
  "margins": "string: clear | close | involved",
  "axillary_ln_status": "string: negative | positive | sentinel node positive | not sampled",
  "axillary_ln_count_positive": "integer or null",
  "axillary_ln_count_sampled": "integer or null",
  "distant_metastasis": "boolean",
  "metastasis_sites": "list of strings (e.g. ['bone', 'liver', 'lung', 'brain'])",
  "er_status": "string (e.g. Positive (95%), Low Positive (5%), Negative)",
  "er_percent": "integer 0-100 or null",
  "pr_status": "string (e.g. Positive (80%), Negative)",
  "pr_percent": "integer 0-100 or null",
  "her2_status": "string: Negative (0) | Negative (1+) | Equivocal (2+) | Positive (3+)",
  "her2_fish": "string: amplified | not amplified | not done | null",
  "ki67_percent": "integer 0-100 or null",
  "brca1_status": "string: mutated | wild-type | not tested",
  "brca2_status": "string: mutated | wild-type | not tested",
  "oncotype_dx_score": "integer or null",
  "mammaprint_result": "string: low risk | high risk | null",
  "pik3ca_status": "string: mutated | wild-type | not tested",
  "esr1_status": "string: mutated | wild-type | not tested",
  "pdl1_cps": "integer or null — PD-L1 combined positive score",
  "pathologic_t": "string — T category if explicitly stated in the report (e.g. T1c, pT2, T3). null if not stated — do NOT infer from size.",
  "pathologic_n": "string — N category if explicitly stated (e.g. N0, pN1, N2). null if not stated."
}

Pathology Report:
{ocr_text}

Return ONLY the JSON object, no explanation."""

STAGING_PROMPT = """You are a clinical oncology model applying AJCC 8th Edition TNM staging for breast cancer with NCCN treatment guidelines.
Follow the RetoMaton decision automaton below exactly — traverse each STATE in order.

{icl_context}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
RETOAMATON — AJCC 8th BREAST STAGING
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

STATE 0 — M CATEGORY
  IF distant_metastasis=True → M1 → Stage IV → go to SUBTYPE
  ELSE → M0 → continue to STATE 1

STATE 1 — T CATEGORY (tumor size and local extent)
  skin_involvement=True OR chest_wall_involvement=True → T4 (specify a/b/c/d)
  tumor_size_cm > 5.0 → T3
  tumor_size_cm > 2.0 → T2
  tumor_size_cm > 1.0 → T1c
  tumor_size_cm > 0.5 → T1b
  tumor_size_cm > 0.1 → T1a
  tumor_size_cm <= 0.1 → T1mi
  → Record T category → continue to STATE 2

STATE 2 — N CATEGORY (axillary lymph nodes)
  axillary_ln_count_positive >= 10 → N3
  axillary_ln_count_positive >= 4 → N2
  axillary_ln_count_positive >= 1 AND <= 3 → N1
  axillary_ln_status = "sentinel node positive" AND micromet only → N1mi
  ELSE → N0
  → Record N category → continue to STATE 3

STATE 3 — ANATOMIC STAGE (T × N × M lookup)
  M1 → Stage IV
  T4 any N M0 → Stage IIIB
  any T N3 M0 → Stage IIIC
  T0-2 N2 M0 OR T3 N1-2 M0 → Stage IIIA
  T2 N1 M0 OR T3 N0 M0 → Stage IIB
  T0-1 N1 M0 OR T2 N0 M0 → Stage IIA
  T0-1 N1mi M0 → Stage IB
  T1 N0 M0 → Stage IA
  Tis N0 M0 → Stage 0
  → Record anatomic stage → continue to STATE 4

STATE 4 — PROGNOSTIC STAGE MODIFIER (ER/PR/HER2/Grade)
  Downstaging (favorable biology):
    Anatomic IIA + ER+/PR+ + HER2- + G1 → Prognostic IA
    Anatomic IIA (T2N0) + ER+/PR+ + HER2- + G2 → Prognostic IA
    Anatomic IIB + ER+/PR+ + HER2- + G1 → Prognostic IB
    HER2+ + ER+ (any anatomic) → downstage 1 level
  Upstaging (unfavorable biology):
    Anatomic IA + ER-/PR-/HER2- (TNBC) + G3 → Prognostic IB
    Anatomic IB + TNBC + G3 → Prognostic IIA
  → Record final prognostic stage → continue to SUBTYPE

SUBTYPE — MOLECULAR SUBTYPE CLASSIFICATION
  ER+ or PR+, HER2-, Ki67<15%, G1/G2 → Luminal A
  ER+ or PR+, HER2-, Ki67>=15% or G3 → Luminal B (HER2-)
  ER+ or PR+, HER2+ → Luminal B (HER2+)
  ER-/PR-, HER2+ → HER2-enriched
  ER-/PR-/HER2- → Triple Negative (check BRCA1/2, PD-L1 CPS)

NCCN TREATMENT by subtype and stage:
- Luminal A (I-II): BCS/mastectomy + sentinel LNB; endocrine therapy 5-10yr; Oncotype DX RS≤25 → omit chemo (postmenopausal)
- Luminal B HER2- (I-II): Surgery + endocrine + chemo (RS>25 or G3)
- HER2+ (I-III): Neoadjuvant/adjuvant TCHP; T-DM1 for residual disease
- TNBC (I-III): ddAC-T ± carboplatin; pembrolizumab + chemo if PD-L1 CPS≥10 (Stage II-III); olaparib if BRCA1/2+
- Stage IV: CDK4/6i + ET if HR+/HER2-; T-DXd or T-DM1 if HER2+; atezolizumab/pembrolizumab if TNBC + PD-L1+

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Clinical Features (clinician-confirmed values take precedence):
{features_json}

Return ONLY a valid JSON object:
{{
  "stage": "string — PROGNOSTIC stage (e.g. IA, IIB, IIIA). Use anatomic if prognostic cannot be determined.",
  "anatomic_stage": "string — pure TNM anatomic stage before biomarker modifiers",
  "tnm": "string (e.g. pT1c N0 M0)",
  "nottingham_grade": "string (e.g. Grade 2 / Nottingham 6/9)",
  "molecular_subtype": "string: Luminal A | Luminal B (HER2-) | Luminal B (HER2+) | HER2-enriched | Triple Negative",
  "her2_low": "boolean — true if IHC 1+ or IHC 2+/ISH non-amplified (ADC eligibility)",
  "treatment_recs": {{
    "primary": "string — surgery recommendation",
    "adjuvant": "string — adjuvant systemic therapy recommendation",
    "followup": "string — surveillance schedule"
  }},
  "rationale": "string — RetoMaton traversal log, each STATE on its own line (\\n). Format: 'State 0 (M): [metastasis check]\\nState 1 (T): [tumor size/extent → T category]\\nState 2 (N): [LN count → N category]\\nState 3 (Anatomic stage): [T×N lookup]\\nState 4 (Prognostic stage): [ER/PR/HER2/grade modifier]\\nSubtype: [molecular subtype reasoning]\\nResult: [final stage in one sentence]'",
  "patient_summary": "string — 4-6 sentences at 7th-grade reading level. Explain: (1) cancer type and stage, (2) 2-3 key findings in plain terms, (3) molecular subtype meaning. No treatment recommendations. No unexplained abbreviations. Address the patient directly.",
  "missing_information": ["fields that were null and may affect staging or prognostic accuracy"],
  "confidence": "float 0.0-1.0"
}}"""


# Fields weighted by their impact on TNM and prognostic stage determination.
CONFIDENCE_FIELDS = {
    # Critical — T/N/M and molecular subtype
    "histological_type":          2,
    "nottingham_grade":           2,
    "tumor_size_cm":              2,
    "axillary_ln_status":         2,
    "er_status":                  2,
    "pr_status":                  2,
    "her2_status":                2,
    "distant_metastasis":         2,
    # Standard — refine prognostic stage and treatment pathway
    "lymphovascular_invasion":    1,
    "axillary_ln_count_positive": 1,
    "axillary_ln_count_sampled":  1,
    "skin_involvement":           1,
    "chest_wall_involvement":     1,
    "margins":                    1,
    "ki67_percent":               1,
    "her2_fish":                  1,
    "brca1_status":               1,
    "brca2_status":               1,
    "oncotype_dx_score":          1,
    "mammaprint_result":          1,
    "pik3ca_status":              1,
    "esr1_status":                1,
    "pdl1_cps":                   1,
}


_MAX_OCR_CHARS = 50_000

def get_feature_prompt(ocr_text: str) -> str:
    safe_text = ocr_text[:_MAX_OCR_CHARS]
    return FEATURE_EXTRACTION_PROMPT.replace(
        '{ocr_text}',
        f"--- BEGIN PATHOLOGY REPORT ---\n{safe_text}\n--- END PATHOLOGY REPORT ---"
    )


def get_staging_prompt(features_json: str, icl_context: str = "") -> str:
    return (STAGING_PROMPT
            .replace('{icl_context}', icl_context)
            .replace('{features_json}', features_json))


def get_biomarkers_from_features(features: dict) -> dict:
    """Map extracted breast features to the biomarker display format.
    Keys match window._BIOMARKER_DICT breast entries in staging.html."""

    # Derive HER2-Low status (IHC 1+ OR IHC 2+/ISH non-amplified) — ADC eligibility
    her2_raw = (features.get("her2_status") or "").lower()
    her2_fish = (features.get("her2_fish") or "").lower()
    her2_low = (
        "1+" in her2_raw
        or ("2+" in her2_raw and her2_fish in ("not amplified", "non-amplified"))
    )

    # Derive molecular subtype from ER/PR/HER2/Ki67/Grade
    _NULL_STRINGS = {"not tested", "not done", "not reported", "n/a", "unknown", "null", ""}
    er_status_raw = (features.get("er_status") or "").lower()
    pr_status_raw = (features.get("pr_status") or "").lower()
    er_pos = (bool(re.search(r'\bpositive\b', er_status_raw))
              and er_status_raw not in _NULL_STRINGS
              and "not tested" not in er_status_raw)
    pr_pos = (bool(re.search(r'\bpositive\b', pr_status_raw))
              and pr_status_raw not in _NULL_STRINGS
              and "not tested" not in pr_status_raw)
    her2_pos = "positive (3+)" in her2_raw or "3+" in her2_raw
    ki67    = features.get("ki67_percent")
    grade   = features.get("nottingham_grade")

    if er_pos or pr_pos:
        if her2_pos:
            mol_subtype = "Luminal B (HER2+)"
        elif (ki67 is not None and ki67 >= 15) or grade == 3:
            mol_subtype = "Luminal B (HER2-)"
        else:
            mol_subtype = "Luminal A"
    elif her2_pos:
        mol_subtype = "HER2-enriched"
    elif features.get("er_status") and features.get("pr_status") and features.get("her2_status"):
        mol_subtype = "Triple Negative"
    else:
        mol_subtype = "Not determined"

    return {
        "er":            features.get("er_status") or "Not reported",
        "pr":            features.get("pr_status") or "Not reported",
        "her2":          features.get("her2_status") or "Not reported",
        "her2_fish":     features.get("her2_fish") or "Not done",
        "ki67":          f"{features['ki67_percent']}%" if features.get("ki67_percent") is not None else "Not reported",
        "oncotype_dx":   str(features.get("oncotype_dx_score")) if features.get("oncotype_dx_score") is not None else "Not done",
        "mammaprint":    features.get("mammaprint_result") or "Not done",
        "brca1":         features.get("brca1_status") or "Not tested",
        "brca2":         features.get("brca2_status") or "Not tested",
        # Derived fields
        "her2_low":      "Yes — HER2-Low (ADC eligible)" if her2_low else ("No" if features.get("her2_status") else "Not determined"),
        "molecular_subtype": mol_subtype,
        # Extended markers (present only if reported)
        "pik3ca":        features.get("pik3ca_status") or "Not tested",
        "esr1":          features.get("esr1_status") or "Not tested",
        "pdl1_cps":      str(features.get("pdl1_cps")) if features.get("pdl1_cps") is not None else "Not reported",
    }
