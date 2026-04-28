"""
Uterine / Endometrial cancer pipeline.
Feature extraction and FIGO 2023 staging using ICL + Claude.
Based on RushithaMamidala/endometrialCancer pipeline logic.
"""

FEATURE_EXTRACTION_PROMPT = """You are a clinical NLP model specialized in gynecologic oncology.

Extract the following clinical features from the pathology report text below.
Return ONLY a valid JSON object with exactly these keys. Use null for any field not mentioned in the report.

Required JSON keys:
{
  "histological_type": "string (e.g. Endometrioid carcinoma, Serous carcinoma, Clear cell carcinoma)",
  "histological_grade": "integer 1, 2, or 3 (FIGO grading)",
  "myometrial_invasion": "string: none | superficial (<50%) | deep (>=50%)",
  "lvsi": "boolean — lymphovascular space invasion present",
  "cervical_stromal_invasion": "boolean",
  "adnexal_involvement": "boolean",
  "uterine_serosal_involvement": "boolean",
  "vagina_parametria_metastasis": "boolean",
  "pelvic_peritoneal_involvement": "boolean",
  "pelvic_ln_status": "string: negative | positive | not sampled",
  "para_aortic_ln_status": "string: negative | positive | not sampled",
  "extrapelvic_peritoneal_metastasis": "boolean",
  "bladder_bowel_invasion": "boolean",
  "extra_abdominal_metastasis": "boolean (lungs, liver, brain, bone)",
  "pole_mutated": "boolean — DNA polymerase epsilon mutation",
  "mmr_deficient": "boolean — mismatch repair deficient",
  "p53_abnormal": "boolean — p53 abnormal expression",
  "er_status": "string (e.g. Positive (95%), Negative)",
  "pr_status": "string (e.g. Positive (80%), Negative)",
  "ki67_index": "string (e.g. 15%, High, Low)"
}

Pathology Report:
{ocr_text}

Return ONLY the JSON object, no explanation."""

STAGING_PROMPT = """You are a clinical oncology model applying FIGO 2023 staging criteria for endometrial/uterine cancer.
Follow the RetoMaton decision automaton below exactly — traverse each STATE in order, checking the condition, and record your reasoning at each step.

{icl_context}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
RETOAMATON — FIGO 2023 UTERINE STAGING
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

STATE 0 — DISTANT SPREAD CHECK (M category)
  IF extra_abdominal_metastasis=True OR (bladder_bowel_invasion=True AND mucosa confirmed)
    → go to STATE_IVB or STATE_IVA respectively → DONE
  ELSE → continue to STATE 1

STATE 1 — AGGRESSIVENESS CLASSIFICATION
  NON-AGGRESSIVE: Grade 1 or Grade 2 Endometrioid Carcinoma (EEC G1/G2)
  AGGRESSIVE: G3 EEC, Serous carcinoma, Clear cell carcinoma, Carcinosarcoma,
              Undifferentiated/dedifferentiated, Mixed, Mesonephric-like, GI-type mucinous
  → Record: AGGRESSIVE or NON-AGGRESSIVE → continue to STATE 2

STATE 2 — LYMPH NODE STATUS (N category — takes precedence over local spread)
  IF para_aortic_ln_status = positive → Stage IIIC2 → go to MOLECULAR
  IF pelvic_ln_status = positive (and para-aortic negative) → Stage IIIC1 → go to MOLECULAR
  ELSE → continue to STATE 3

STATE 3 — EXTRAUTERINE PELVIC SPREAD
  IF vagina_parametria_metastasis=True OR pelvic_peritoneal_involvement=True → Stage IIIB → go to MOLECULAR
  IF adnexal_involvement=True → Stage IIIA → go to MOLECULAR
  IF uterine_serosal_involvement=True AND no LN involvement → Stage IC (if confined) → go to MOLECULAR
  ELSE → continue to STATE 4

STATE 4 — CERVICAL INVOLVEMENT
  IF cervical_stromal_invasion=True → Stage IIA → go to MOLECULAR
  ELSE → continue to STATE 5

STATE 5 — HISTOLOGY × LVSI × INVASION DECISION (Stage I or IIB/IIC)
  IF AGGRESSIVE histology:
    - With any myometrial invasion → Stage IIC
    - Without invasion (endometrium only) → Stage IA2
  IF NON-AGGRESSIVE histology:
    - LVSI=True (substantial) → Stage IIB (regardless of invasion depth)
    - myometrial_invasion = "deep (>=50%)" AND no LVSI → Stage IB
    - myometrial_invasion = "superficial (<50%)" AND no LVSI → Stage IA2
    - myometrial_invasion = "none" AND no LVSI → Stage IA1
  → go to MOLECULAR

MOLECULAR — MODIFIER ASSIGNMENT (priority: POLEmut > p53abn > MMRd > NSMP)
  IF pole_mutated=True → POLEmut (BEST prognosis — takes priority even if p53abn also present)
  ELIF p53_abnormal=True → p53abn (WORST prognosis)
  ELIF mmr_deficient=True → MMRd (intermediate; ICI eligible)
  ELSE → NSMP (no specific molecular profile)
  Final stage format: {{stage}}_{{modifier}} (e.g. IB_MMRd, IIC_p53abn, IA1_NSMP)

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Clinical Features (clinician-confirmed values take precedence over OCR extraction):
{features_json}

Return ONLY a valid JSON object:
{{
  "stage": "string (e.g. IA1_NSMP, IB_MMRd, IIC_p53abn, IIIC1_MMRd)",
  "tnm": "string (e.g. pT1a N0 M0)",
  "figo_grade": "string (e.g. Grade 1)",
  "molecular_modifier": "string: POLEmut | p53abn | MMRd | NSMP",
  "molecular_subtype": "string",
  "treatment_recs": {{
    "primary": "string — primary surgical or treatment recommendation",
    "adjuvant": "string — adjuvant therapy recommendation",
    "followup": "string — surveillance plan"
  }},
  "rationale": "string — RetoMaton traversal log. Each STATE on its own line (\\n). Format: 'State 0 (Distant spread): [M category reasoning]\\nState 1 (Aggressiveness): [histology classification]\\nState 2 (LN status): [pelvic/para-aortic]\\nState 3 (Extrauterine spread): [adnexa/serosal/vagina]\\nState 4 (Cervical): [stromal invasion?]\\nState 5 (Stage assignment): [histology×LVSI×invasion rule applied]\\nMolecular: [modifier reasoning]\\nResult: [final stage in one sentence]'",
  "patient_summary": "string — 4-6 sentences in plain language (7th-grade reading level) for the patient. Explain: (1) what type of uterine/endometrial cancer was found and what stage it is, (2) what 2-3 key findings mean in simple terms (e.g. what myometrial invasion or lymph node status means — if negative, explain that means no cancer was found there), (3) what the molecular marker means for how the cancer behaves. Do NOT recommend treatments. Do NOT use unexplained abbreviations. Write as if speaking directly to the patient.",
  "missing_information": ["list of fields that were null/missing and may affect staging accuracy"],
  "confidence": "float 0.0-1.0"
}}"""


# Fields weighted by their impact on stage determination.
# Critical (weight=2): directly resolve T/N/M or aggressiveness classification.
# Standard (weight=1): provide supporting or molecular context.
CONFIDENCE_FIELDS = {
    # Critical — stage-determining
    "histological_type":              2,
    "histological_grade":             2,
    "myometrial_invasion":            2,
    "lvsi":                           2,
    "pelvic_ln_status":               2,
    "para_aortic_ln_status":          2,
    "cervical_stromal_invasion":      2,
    # Standard — molecular modifiers and supplementary spread
    "adnexal_involvement":            1,
    "uterine_serosal_involvement":    1,
    "vagina_parametria_metastasis":   1,
    "pelvic_peritoneal_involvement":  1,
    "extrapelvic_peritoneal_metastasis": 1,
    "bladder_bowel_invasion":         1,
    "extra_abdominal_metastasis":     1,
    "pole_mutated":                   1,
    "mmr_deficient":                  1,
    "p53_abnormal":                   1,
    "er_status":                      1,
    "pr_status":                      1,
    "ki67_index":                     1,
}


_MAX_OCR_CHARS = 50_000

def get_feature_prompt(ocr_text: str) -> str:
    # Use replace() instead of format() — the prompt body contains literal { } in JSON
    # examples which would cause KeyError with str.format()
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
    """Map extracted uterine features to the biomarker display format.
    Keys match window._BIOMARKER_DICT uterine entries in staging.html."""

    def _bool(val, true_str, false_str):
        if val is True:  return true_str
        if val is False: return false_str
        return "Not reported"

    # Determine aggressiveness from histological type + grade
    htype = (features.get("histological_type") or "").lower()
    grade = features.get("histological_grade")
    aggressive_types = ("serous", "clear cell", "carcinosarcoma", "undifferentiated",
                        "dedifferentiated", "mesonephric", "mucinous")
    is_aggressive = any(t in htype for t in aggressive_types) or grade == 3

    return {
        "er":    features.get("er_status") or "Not reported",
        "pr":    features.get("pr_status") or "Not reported",
        "p53":   _bool(features.get("p53_abnormal"),
                       "Mutant pattern / Null (p53-abn)", "Wild-type (p53-wt)"),
        "mlh1":  "Not reported",   # individual MMR proteins not extracted — report overall dMMR status
        "pms2":  "Not reported",
        "msh2":  "Not reported",
        "msh6":  "Not reported",
        "pole":  _bool(features.get("pole_mutated"),
                       "POLE-mutated (exonuclease domain)", "Wild-type (NSMP)"),
        "msi":   _bool(features.get("mmr_deficient"),
                       "MSI-H (dMMR)", "MSS (pMMR)"),
        "l1cam": "Not reported",
        "ki67":  features.get("ki67_index") or "Not reported",
        # Derived field for display (not a dict key, used in rationale)
        "_histology_aggressiveness": "Aggressive" if is_aggressive else "Non-aggressive",
    }
