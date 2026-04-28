"""
Lung cancer pipeline.
Feature extraction and AJCC/IASLC TNM staging using ICL + Claude.
Angeline Dorvil — add/refine lung-specific features here.
"""

FEATURE_EXTRACTION_PROMPT = """You are a clinical NLP model specialized in thoracic oncology.

Extract the following clinical features from the pathology report text below.
Return ONLY a valid JSON object with exactly these keys. Use null for any field not mentioned in the report.

Required JSON keys:
{
  "histological_type": "string (e.g. Adenocarcinoma, Squamous cell carcinoma, Small cell carcinoma, Large cell carcinoma)",
  "differentiation": "string: well | moderately | poorly | undifferentiated",
  "tumor_size_cm": "float — largest tumor dimension in cm",
  "tumor_location": "string (e.g. RUL, LLL, central, peripheral)",
  "visceral_pleura_invasion": "boolean",
  "main_bronchus_involvement": "boolean",
  "carina_involvement": "boolean",
  "atelectasis": "boolean — atelectasis or obstructive pneumonitis",
  "mediastinal_invasion": "boolean",
  "diaphragm_invasion": "boolean",
  "pericardium_invasion": "boolean",
  "great_vessel_invasion": "boolean",
  "trachea_involvement": "boolean",
  "esophagus_involvement": "boolean",
  "vertebra_involvement": "boolean",
  "separate_tumor_nodules_same_lobe": "boolean",
  "separate_tumor_nodules_different_lobe": "boolean",
  "malignant_pleural_effusion": "boolean",
  "malignant_pericardial_effusion": "boolean",
  "ipsilateral_hilar_ln": "boolean",
  "ipsilateral_mediastinal_ln": "boolean",
  "contralateral_mediastinal_ln": "boolean",
  "supraclavicular_ln": "boolean",
  "distant_metastasis": "boolean",
  "metastasis_sites": "list of strings (e.g. ['brain', 'bone', 'liver', 'adrenal'])",
  "egfr_mutation": "string: mutated (exon 19 del) | mutated (L858R) | mutated (other) | wild-type | not tested",
  "alk_rearrangement": "string: positive | negative | not tested",
  "ros1_rearrangement": "string: positive | negative | not tested",
  "kras_mutation": "string: mutated | wild-type | not tested",
  "pd_l1_tps": "integer 0-100 or null — PD-L1 Tumor Proportion Score",
  "smoking_history": "string: current | former | never | unknown"
}

Pathology Report:
{ocr_text}

Return ONLY the JSON object, no explanation."""

STAGING_PROMPT = """You are a clinical oncology model applying IASLC/AJCC 8th Edition TNM staging for lung cancer with NCCN treatment guidelines.
Follow the RetoMaton decision automaton below exactly — traverse each STATE in order.

{icl_context}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
RETOAMATON — AJCC 8th LUNG STAGING
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

STATE 0 — M CATEGORY
  malignant_pleural_effusion=True OR malignant_pericardial_effusion=True → M1a
  distant_metastasis=True:
    metastasis_sites has >1 site → M1c (multiple extrathoracic)
    metastasis_sites has 1 site → M1b (single extrathoracic)
  IF M1x → Stage IV → go to MOLECULAR
  ELSE → M0 → continue to STATE 1

STATE 1 — T CATEGORY
  mediastinal_invasion OR great_vessel_invasion OR carina_involvement
    OR trachea_involvement OR esophagus_involvement OR vertebra_involvement
    OR separate_tumor_nodules_different_lobe → T4
  tumor_size_cm > 5.0 AND tumor_size_cm <= 7.0 → T3 (also: separate nodule same lobe, pericardium/diaphragm invasion)
  tumor_size_cm > 3.0 AND tumor_size_cm <= 5.0:
    main_bronchus_involvement=True OR visceral_pleura_invasion=True OR atelectasis=True → T2
    tumor_size_cm 4-5cm → T2b; 3-4cm → T2a
  tumor_size_cm <= 3.0 AND no visceral pleura / bronchus involvement:
    <=1cm → T1a; 1-2cm → T1b; 2-3cm → T1c
  → Record T category → continue to STATE 2

STATE 2 — N CATEGORY
  contralateral_mediastinal_ln=True OR supraclavicular_ln=True → N3
  ipsilateral_mediastinal_ln=True → N2
  ipsilateral_hilar_ln=True → N1
  ELSE → N0
  → Record N category → continue to STATE 3

STATE 3 — TNM STAGE GROUP
  T4 N2 M0 OR T1-3 N3 M0 → IIIB
  T4 N0-1 M0 OR T1-3 N2 M0 → IIIA  (T4N2 → IIIB; T4N0-1 → IIIA)
  T3 N1 M0 → IIB
  T2b N0 M0 OR T1-2 N1 M0 → IIB  (T2b N0: IIB; T1-2 N1: IIB)
  T2a N0 M0 → IB
  T1 N0 M0 → IA (IA1 ≤1cm, IA2 1-2cm, IA3 2-3cm)
  M1a → IVA; M1b → IVA; M1c → IVB
  → Record stage group → continue to MOLECULAR

MOLECULAR — BIOMARKER PROFILE (for targeted therapy eligibility)
  EGFR mutated → document exon/type; osimertinib first-line if Stage IV
  ALK rearranged → alectinib first-line if Stage IV
  ROS1 rearranged → crizotinib or entrectinib if Stage IV
  KRAS G12C → sotorasib/adagrasib if Stage IV (2nd line)
  PD-L1 TPS ≥50% AND no driver mutation → pembrolizumab monotherapy
  PD-L1 TPS 1-49% → add pembrolizumab to chemo
  PD-L1 TPS 0% OR unknown → platinum doublet
  → Document profile for adjuvant/targeted therapy note

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Clinical Features (clinician-confirmed values take precedence):
{features_json}

Return ONLY a valid JSON object:
{{
  "stage": "string (e.g. IA2, IIB, IIIA, IVB)",
  "tnm": "string (e.g. cT2a N1 M0)",
  "histological_subtype": "string",
  "molecular_profile": "string (e.g. EGFR exon 19 del, ALK+, PD-L1 75%, No actionable mutation)",
  "treatment_recs": {{
    "primary": "string — primary treatment recommendation",
    "adjuvant": "string — adjuvant or systemic therapy recommendation",
    "followup": "string — surveillance schedule and imaging plan"
  }},
  "rationale": "string — RetoMaton traversal log, each STATE on its own line (\\n). Format: 'State 0 (M): [effusion/metastasis check]\\nState 1 (T): [size/invasion → T category]\\nState 2 (N): [LN status → N category]\\nState 3 (Stage group): [T×N×M lookup]\\nMolecular: [EGFR/ALK/PD-L1 findings]\\nResult: [final stage and key treatment implication in one sentence]'",
  "patient_summary": "string — 4-6 sentences at 7th-grade reading level. Explain: (1) cancer type and stage, (2) 2-3 key findings in plain terms (tumor size, lymph nodes — if negative, explain that means no cancer found there), (3) what molecular markers mean. No treatment recommendations. No unexplained abbreviations. Address the patient directly.",
  "missing_information": ["fields that were null and may affect staging accuracy"],
  "confidence": "float 0.0-1.0"
}}"""


# Fields weighted by their impact on AJCC 8th Edition T/N/M determination.
CONFIDENCE_FIELDS = {
    # Critical — directly set T, N, or M category
    "histological_type":                      2,
    "tumor_size_cm":                          2,
    "visceral_pleura_invasion":               2,
    "mediastinal_invasion":                   2,
    "ipsilateral_mediastinal_ln":             2,
    "distant_metastasis":                     2,
    "malignant_pleural_effusion":             2,
    # Standard — refine T sub-category or guide targeted therapy
    "differentiation":                        1,
    "tumor_location":                         1,
    "main_bronchus_involvement":              1,
    "carina_involvement":                     1,
    "atelectasis":                            1,
    "diaphragm_invasion":                     1,
    "pericardium_invasion":                   1,
    "great_vessel_invasion":                  1,
    "trachea_involvement":                    1,
    "separate_tumor_nodules_same_lobe":       1,
    "separate_tumor_nodules_different_lobe":  1,
    "ipsilateral_hilar_ln":                   1,
    "contralateral_mediastinal_ln":           1,
    "supraclavicular_ln":                     1,
    "egfr_mutation":                          1,
    "alk_rearrangement":                      1,
    "ros1_rearrangement":                     1,
    "kras_mutation":                          1,
    "pd_l1_tps":                              1,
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
    """Map extracted lung features to the biomarker display format."""
    pd_l1 = features.get("pd_l1_tps")
    return {
        "egfr": features.get("egfr_mutation") or "Not tested",
        "alk": features.get("alk_rearrangement") or "Not tested",
        "ros1": features.get("ros1_rearrangement") or "Not tested",
        "kras": features.get("kras_mutation") or "Not tested",
        "pd_l1": f"{pd_l1}%" if pd_l1 is not None else "Not tested",
        "er": "Not applicable",
        "pr": "Not applicable",
        "her2": "Not applicable",
        "ki67": "Not reported",
    }
