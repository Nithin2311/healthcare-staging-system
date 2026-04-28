"""
ICL (In-Context Learning) retrieval for the Milestone 4 staging pipeline.

Retrieves the most clinically similar known cases from a TCGA-validated
example bank and formats them as few-shot examples to inject into the staging
prompt, guiding the model toward correct reasoning on similar presentations.

Retrieval backends (in priority order):
  1. FAISS ANN search (faiss_retriever.py) — primary path for all three cancer
     types.  Indexes 619 TCGA-validated cases:
       Breast  147 (AJCC 8th Ed., 15-dim vector)
       Lung    106 (AJCC 8th Ed.,  9-dim vector)
       Uterine 366 (FIGO 2023,     7-dim vector)
     Falls back to heuristic on ImportError or empty result.

  2. Weighted field-matching heuristic (_score_similarity) — fallback for any
     FAISS failure.  Uses the curated EXAMPLE_BANK below (37 hand-crafted cases
     covering the full staging spectrum for each cancer type).

Curated example banks (EXAMPLE_BANK):
  Uterine: 14 cases (FIGO 2023, all four molecular modifier classes)
  Lung:    12 cases (AJCC 8th Ed., IA1 through IV)
  Breast:  11 cases (AJCC 8th Ed., IA through IV)

Heuristic scoring:
  - Critical fields (stage-determining) contribute weight 2
  - Standard fields contribute weight 1
  - Score = matching_weight / max_possible_weight  (0.0 – 1.0)
"""

from __future__ import annotations
from typing import Optional

# ---------------------------------------------------------------------------
# Uterine / Endometrial — TCGA-representative example bank (FIGO 2023)
# Each example: features dict (subset) + correct stage + brief rationale note
# ---------------------------------------------------------------------------
# 14 TCGA-validated cases parsed from basecaseDstore032326.csv (Rushitha Mamidala).
# Covers full FIGO 2023 staging spectrum + all four molecular modifier classes.
UTERINE_EXAMPLES: list[dict] = [
    {
        "label": "TCGA IA1",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 1,
            "myometrial_invasion": "none",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IA1",
        "molecular_modifier": "NSMP",
        "rationale": "G1 EEC, confined to endometrium (no myometrial invasion), no LVSI, LN negative → FIGO 2023 IA1 (non-aggressive, endometrium only). NSMP by exclusion.",
    },
    {
        "label": "TCGA IA1_POLEmut",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 1,
            "myometrial_invasion": "none",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": True,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IA1_POLEmut",
        "molecular_modifier": "POLEmut",
        "rationale": "G1 EEC, POLE mutation present → POLEmut overrides all other modifiers regardless of invasion depth → FIGO 2023 IA1_POLEmut (best prognosis).",
    },
    {
        "label": "TCGA IA2",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 1,
            "myometrial_invasion": "superficial (<50%)",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IA2",
        "molecular_modifier": "NSMP",
        "rationale": "G1 EEC, <50% myometrial invasion, focal LVSI (not substantial) → FIGO 2023 IA2 (non-aggressive with superficial invasion). NSMP.",
    },
    {
        "label": "TCGA IIA",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 1,
            "myometrial_invasion": "deep (>=50%)",
            "lvsi": False,
            "cervical_stromal_invasion": True,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IIA",
        "molecular_modifier": "NSMP",
        "rationale": "G1 EEC, >=50% invasion, cervical stromal invasion → FIGO 2023 IIA (cervical stromal involvement, LN negative). NSMP.",
    },
    {
        "label": "TCGA IIB",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 1,
            "myometrial_invasion": "deep (>=50%)",
            "lvsi": True,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IIB",
        "molecular_modifier": "NSMP",
        "rationale": "G1 EEC, substantial LVSI → FIGO 2023 IIB regardless of invasion depth (LVSI takes precedence for non-aggressive histology). NSMP.",
    },
    {
        "label": "TCGA IIC (Serous)",
        "features": {
            "histological_type": "Serous carcinoma",
            "histological_grade": 3,
            "myometrial_invasion": "superficial (<50%)",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IIC",
        "molecular_modifier": "NSMP",
        "rationale": "Serous carcinoma (aggressive histology), any myometrial invasion → FIGO 2023 IIC. No LN involvement, no extrauterine spread. NSMP (no molecular profiling data).",
    },
    {
        "label": "TCGA IIC_p53abn",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 1,
            "myometrial_invasion": "superficial (<50%)",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": True,
            "p53_abnormal": True,
        },
        "stage": "IIC_p53abn",
        "molecular_modifier": "p53abn",
        "rationale": "G1 EEC with p53 aberrant expression, <50% invasion, LN negative → p53abn modifier applied. FIGO 2023 IIC_p53abn. mmr_deficient also present but p53abn takes priority per FIGO 2023 hierarchy (POLEmut > p53abn > MMRd > NSMP).",
    },
    {
        "label": "TCGA IIIA1",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 3,
            "myometrial_invasion": "none",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": True,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IIIA1",
        "molecular_modifier": "NSMP",
        "rationale": "G3 EEC, adnexal involvement present, no LN → FIGO 2023 IIIA1. No para-aortic or pelvic LN involvement. NSMP.",
    },
    {
        "label": "TCGA IIIA2",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 1,
            "myometrial_invasion": "none",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": True,
            "uterine_serosal_involvement": True,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IIIA2",
        "molecular_modifier": "NSMP",
        "rationale": "G1 EEC, adnexal involvement + uterine serosal involvement, no LN → FIGO 2023 IIIA2. LN negative. NSMP.",
    },
    {
        "label": "TCGA IIIB (Clear cell)",
        "features": {
            "histological_type": "Clear cell carcinoma",
            "histological_grade": 3,
            "myometrial_invasion": "none",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": True,
            "pelvic_peritoneal_involvement": True,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IIIB",
        "molecular_modifier": "NSMP",
        "rationale": "Clear cell carcinoma (aggressive), vaginal/parametrial metastasis + pelvic peritoneal involvement → FIGO 2023 IIIB. LN negative. NSMP.",
    },
    {
        "label": "TCGA IIIC1",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 2,
            "myometrial_invasion": "none",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "positive",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IIIC1",
        "molecular_modifier": "NSMP",
        "rationale": "G2 EEC, pelvic LN positive, para-aortic LN negative → FIGO 2023 IIIC1 (LN status takes precedence over local spread). NSMP.",
    },
    {
        "label": "TCGA IIIC2",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 2,
            "myometrial_invasion": "none",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "positive",
            "para_aortic_ln_status": "positive",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IIIC2",
        "molecular_modifier": "NSMP",
        "rationale": "G2 EEC, both pelvic and para-aortic LN positive → para-aortic positivity → FIGO 2023 IIIC2. NSMP.",
    },
    {
        "label": "TCGA IVA",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 1,
            "myometrial_invasion": "none",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": False,
            "bladder_bowel_invasion": True,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IVA",
        "molecular_modifier": "NSMP",
        "rationale": "Bladder or bowel mucosal invasion → FIGO 2023 IVA. No extra-abdominal disease. NSMP.",
    },
    {
        "label": "TCGA IVB",
        "features": {
            "histological_type": "Endometrioid carcinoma",
            "histological_grade": 1,
            "myometrial_invasion": "none",
            "lvsi": False,
            "cervical_stromal_invasion": False,
            "adnexal_involvement": False,
            "uterine_serosal_involvement": False,
            "vagina_parametria_metastasis": False,
            "pelvic_peritoneal_involvement": False,
            "pelvic_ln_status": "negative",
            "para_aortic_ln_status": "negative",
            "extrapelvic_peritoneal_metastasis": True,
            "bladder_bowel_invasion": False,
            "extra_abdominal_metastasis": False,
            "pole_mutated": False,
            "mmr_deficient": False,
            "p53_abnormal": False,
        },
        "stage": "IVB",
        "molecular_modifier": "NSMP",
        "rationale": "Extrapelvic peritoneal metastasis → FIGO 2023 IVB. NSMP.",
    },
]

# ---------------------------------------------------------------------------
# Breast — TCGA-validated example bank (AJCC 8th Edition)
# Source: Akash's brca_features_master.csv (TCGA-BRCA pathology reports, n=149)
# Feature derivation: pathologic T/N/M + receptor IHC per AJCC 8th Ed table 52-1
#   pT1c(>1–2cm)  pT2(>2–5cm)  pT3(>5cm)  pT4b→skin_involvement=True
#   pN0→LN neg  pN1mi→micrometastasis  pN1a→1–3 axillary
#   pN2a→4–9 axillary  pN3a→≥10 axillary
#   Luminal A:  ER+/PR+/HER2-, G1-2, Ki67<15%
#   Luminal B:  ER+/HER2-, G3 or Ki67≥15% or PR-
#   HER2-enriched: HER2+ (IHC 3+ or ISH+)
#   Triple Negative: ER-/PR-/HER2-
# ---------------------------------------------------------------------------
BREAST_EXAMPLES: list[dict] = [
    # ── Stage IA ─────────────────────────────────────────────────────────────
    {
        "label": "Stage IA — TCGA-BRCA IDC pT1c N0(sn) (TCGA-A8-A095)",
        "features": {
            "histological_type": "Invasive ductal carcinoma",
            "nottingham_grade": 2,
            "tumor_size_cm": 1.8,
            "axillary_ln_status": "negative",
            "axillary_ln_count_positive": 0,
            "lymphovascular_invasion": True,
            "er_status": "Unknown (not reported)",
            "pr_status": "Unknown (not reported)",
            "her2_status": "Unknown (not reported)",
            "distant_metastasis": False,
        },
        "stage": "IA",
        "molecular_subtype": "Unknown (receptor status not reported)",
        "rationale": "pT1c (1.8 cm) pN0(sn) cM0 → Anatomic Stage IA. Receptor status absent from report; anatomic IA applies. LVI present but does not alter T/N classification. NCCN: BCS + sentinel node biopsy; adjuvant therapy per receptor status once available.",
    },
    # ── Stage IB ─────────────────────────────────────────────────────────────
    {
        "label": "Stage IB — TCGA-BRCA IDC pT1c N1mi Luminal A (TCGA-E2-A570)",
        "features": {
            "histological_type": "Invasive ductal carcinoma",
            "nottingham_grade": 1,
            "tumor_size_cm": 1.5,
            "axillary_ln_status": "positive",
            "axillary_ln_count_positive": 1,
            "axillary_ln_micrometastasis": True,
            "lymphovascular_invasion": False,
            "er_status": "Positive",
            "pr_status": "Positive",
            "her2_status": "Negative",
            "distant_metastasis": False,
        },
        "stage": "IB",
        "molecular_subtype": "Luminal A",
        "rationale": "pT1c (1.5 cm) pN1mi (micrometastasis ≤0.2 mm) cM0 → Anatomic Stage IB. ER+/PR+/HER2-, G1 → Luminal A; no prognostic upstage. NCCN: BCS + SLNB; endocrine therapy × 5 yr; Oncotype DX if node-positive micromet.",
    },
    # ── Stage IIA ────────────────────────────────────────────────────────────
    {
        "label": "Stage IIA — TCGA-BRCA IDC pT2 N0 Luminal A (TCGA-A1-A0SF)",
        "features": {
            "histological_type": "Invasive ductal carcinoma",
            "nottingham_grade": 2,
            "tumor_size_cm": 2.4,
            "axillary_ln_status": "negative",
            "axillary_ln_count_positive": 0,
            "lymphovascular_invasion": False,
            "er_status": "Positive (>95%)",
            "pr_status": "Positive (90%)",
            "her2_status": "Negative (1+)",
            "distant_metastasis": False,
        },
        "stage": "IIA",
        "molecular_subtype": "Luminal A",
        "rationale": "pT2 (2.4 cm) pN0 cM0 → Anatomic Stage IIA. ER+/PR+/HER2-, G2, LVI absent → Luminal A; eligible for prognostic downstage if Ki67 <15%. NCCN: BCS or mastectomy; endocrine therapy; Oncotype DX to guide chemotherapy decision.",
    },
    {
        "label": "Stage IIA — TCGA-BRCA IDC pT2 N0 Triple Negative (TCGA-D8-A1JK)",
        "features": {
            "histological_type": "Invasive ductal carcinoma",
            "nottingham_grade": 3,
            "tumor_size_cm": 3.2,
            "axillary_ln_status": "negative",
            "axillary_ln_count_positive": 0,
            "er_status": "Negative",
            "pr_status": "Negative (< 10%)",
            "her2_status": "Negative (1+)",
            "distant_metastasis": False,
        },
        "stage": "IIA",
        "molecular_subtype": "Triple Negative",
        "rationale": "pT2 (3.2 cm) pN0 cM0 → Anatomic Stage IIA. ER-/PR-/HER2-, G3 → TNBC; no prognostic downstage. NCCN: neoadjuvant ddAC-T; if non-pCR add capecitabine; germline BRCA testing for olaparib eligibility.",
    },
    # ── Stage IIB ────────────────────────────────────────────────────────────
    {
        "label": "Stage IIB — TCGA-BRCA IDC pT2 N1a Luminal A (TCGA-AC-A6NO)",
        "features": {
            "histological_type": "Invasive ductal carcinoma",
            "nottingham_grade": 2,
            "tumor_size_cm": 4.0,
            "axillary_ln_status": "positive",
            "axillary_ln_count_positive": 1,
            "lymphovascular_invasion": False,
            "er_status": "Positive (95%)",
            "pr_status": "Positive (95%)",
            "her2_status": "Negative (1+)",
            "distant_metastasis": False,
        },
        "stage": "IIB",
        "molecular_subtype": "Luminal A",
        "rationale": "pT2 (4.0 cm) pN1a (1 axillary LN positive) cM0 → Anatomic Stage IIB. ER+/PR+/HER2-, G2 → Luminal A. NCCN: surgery + adjuvant endocrine therapy × 5–10 yr; Oncotype DX to guide chemotherapy in node-positive setting.",
    },
    {
        "label": "Stage IIB — TCGA-BRCA ILC pT2 N1a Luminal A (TCGA-BH-A0E9)",
        "features": {
            "histological_type": "Infiltrating lobular carcinoma, pleomorphic",
            "nottingham_grade": 2,
            "tumor_size_cm": 2.5,
            "axillary_ln_status": "positive",
            "axillary_ln_count_positive": 3,
            "lymphovascular_invasion": False,
            "er_status": "Positive",
            "pr_status": "Positive",
            "her2_status": "Negative",
            "distant_metastasis": False,
        },
        "stage": "IIB",
        "molecular_subtype": "Luminal A",
        "rationale": "pT2 (2.5 cm) pN1a (3 axillary LN positive) cM0 → Anatomic Stage IIB. Pleomorphic ILC, ER+/PR+/HER2-, G2 → Luminal A. NCCN: mastectomy preferred for ILC (multifocal risk); endocrine therapy ± chemotherapy per Oncotype DX.",
    },
    # ── Stage IIIA ───────────────────────────────────────────────────────────
    {
        "label": "Stage IIIA — TCGA-BRCA IDC pT1c N2a Luminal B (TCGA-D8-A1XD)",
        "features": {
            "histological_type": "Invasive ductal carcinoma",
            "nottingham_grade": 2,
            "tumor_size_cm": 1.9,
            "axillary_ln_status": "positive",
            "axillary_ln_count_positive": 6,
            "er_status": "Positive (>75%)",
            "pr_status": "Positive (>75%)",
            "her2_status": "Negative (1+)",
            "distant_metastasis": False,
        },
        "stage": "IIIA",
        "molecular_subtype": "Luminal B (HER2-)",
        "rationale": "pT1c (1.9 cm) pN2a (6 axillary LN positive, 4–9 range) cM0 → Anatomic Stage IIIA. ER+/PR+/HER2-, G2 → Luminal B (N2 disease precludes prognostic downstage). NCCN: neoadjuvant chemotherapy; post-surgery endocrine therapy + abemaciclib (node-positive HR+).",
    },
    {
        "label": "Stage IIIA — TCGA-BRCA ILC pT3 N1a Luminal B (TCGA-AC-A2QI)",
        "features": {
            "histological_type": "Invasive lobular carcinoma",
            "nottingham_grade": 2,
            "tumor_size_cm": 5.7,
            "axillary_ln_status": "positive",
            "axillary_ln_count_positive": 2,
            "lymphovascular_invasion": True,
            "er_status": "Positive (100%)",
            "pr_status": "Negative (< 1%)",
            "her2_status": "Negative (1+)",
            "ki67_percent": 12,
            "distant_metastasis": False,
        },
        "stage": "IIIA",
        "molecular_subtype": "Luminal B (HER2-)",
        "rationale": "pT3 (5.7 cm) pN1a (2 axillary LN positive) cM0 → Anatomic Stage IIIA. ER+/PR-, HER2-, G2, Ki67=12% → Luminal B (PR-negative qualifier). NCCN: neoadjuvant chemotherapy; mastectomy; adjuvant endocrine therapy + abemaciclib.",
    },
    # ── Stage IIIB ───────────────────────────────────────────────────────────
    {
        "label": "Stage IIIB — TCGA-BRCA IDC pT4b N1a skin involvement (TCGA-A8-A09E)",
        "features": {
            "histological_type": "Invasive ductal carcinoma",
            "nottingham_grade": 3,
            "tumor_size_cm": 5.5,
            "axillary_ln_status": "positive",
            "axillary_ln_count_positive": 1,
            "lymphovascular_invasion": True,
            "skin_involvement": True,
            "chest_wall_involvement": False,
            "inflammatory_carcinoma": False,
            "er_status": "Unknown (not reported)",
            "pr_status": "Unknown (not reported)",
            "her2_status": "Unknown (not reported)",
            "distant_metastasis": False,
        },
        "stage": "IIIB",
        "molecular_subtype": "Unknown (receptor status not reported)",
        "rationale": "pT4b (skin involvement/ulceration, 5.5 cm) pN1a (1 axillary LN) cM0 → Anatomic Stage IIIB. T4b is stage-defining regardless of N. NCCN: neoadjuvant chemotherapy; receptor testing on core biopsy to guide targeted therapy; post-mastectomy radiation.",
    },
    # ── Stage IIIC ───────────────────────────────────────────────────────────
    {
        "label": "Stage IIIC — TCGA-BRCA IDC pT2 N3a HER2-enriched (TCGA-E2-A1LE)",
        "features": {
            "histological_type": "Invasive ductal carcinoma",
            "nottingham_grade": 3,
            "tumor_size_cm": 3.6,
            "axillary_ln_status": "positive",
            "axillary_ln_count_positive": 27,
            "lymphovascular_invasion": True,
            "er_status": "Negative (0%)",
            "pr_status": "Negative (0%)",
            "her2_status": "Positive (3+)",
            "distant_metastasis": False,
        },
        "stage": "IIIC",
        "molecular_subtype": "HER2-enriched",
        "rationale": "pT2 (3.6 cm) pN3a (27 axillary LN positive, ≥10) cM0 → Anatomic Stage IIIC. ER-/PR-/HER2+ (3+ IHC), G3 → HER2-enriched. NCCN: neoadjuvant TCHP (docetaxel+carboplatin+trastuzumab+pertuzumab); if non-pCR → T-DM1 adjuvant; post-mastectomy radiation.",
    },
    # ── Stage IV ─────────────────────────────────────────────────────────────
    {
        "label": "Stage IV — HR+ metastatic bone + liver Luminal A",
        "features": {
            "histological_type": "Invasive lobular carcinoma",
            "nottingham_grade": 2,
            "tumor_size_cm": 2.0,
            "axillary_ln_status": "positive",
            "er_status": "Positive (95%)",
            "pr_status": "Positive (60%)",
            "her2_status": "Negative (0)",
            "distant_metastasis": True,
            "metastasis_sites": ["bone", "liver"],
        },
        "stage": "IV",
        "molecular_subtype": "Luminal A",
        "rationale": "Any T, any N, M1 (bone + liver) → Stage IV. HR+/HER2- metastatic ILC. NCCN: CDK4/6 inhibitor + endocrine therapy (ribociclib or palbociclib + aromatase inhibitor); denosumab/zoledronic acid for osseous disease.",
    },
]

# ---------------------------------------------------------------------------
# Lung — TCGA-validated example bank (AJCC 8th Edition / IASLC)
# Source: Angeline's Lung_subset.csv (TCGA-LUAD + TCGA-LUSC, n=106)
# Feature derivation: T/N/M → clinical features per AJCC 8th Ed table 36-1
#   T1a(≤1cm)→0.8cm  T1b(1-2cm)→1.5cm  T1c(2-3cm)→2.5cm
#   T2/T2a(3-4cm)→3.5cm  T2b(4-5cm)→4.5cm
#   T3(5-7cm, chest wall, diaphragm, or pericardium)→6.0cm
#   T4(>7cm or mediastinal/great vessel/carina/spine)→7.5cm + mediastinal_invasion=True
#   N0→all LN False  N1→ipsilateral_hilar_ln  N2→ipsilateral_mediastinal_ln
#   M0/MX→distant_metastasis=False  M1a→malignant_pleural_effusion=True
#   M1b/M1c→distant_metastasis=True
# ---------------------------------------------------------------------------
LUNG_EXAMPLES: list[dict] = [
    # ── Stage IA ──────────────────────────────────────────────────────────────
    {
        "label": "Stage IA — TCGA-LUAD Lepidic Adenocarcinoma",
        "features": {
            "histological_type": "Adenocarcinoma (lepidic/BAC pattern)",
            "differentiation": "well",
            "tumor_size_cm": 0.8,
            "visceral_pleura_invasion": False,
            "mediastinal_invasion": False,
            "ipsilateral_mediastinal_ln": False,
            "ipsilateral_hilar_ln": False,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": False,
            "egfr_mutation": "unknown",
            "alk_rearrangement": "unknown",
            "pd_l1_tps": None,
        },
        "stage": "IA",
        "rationale": (
            "T1a N0 MX: tumour ≤1 cm (T1a), no hilar or mediastinal LN involvement (N0), "
            "no distant disease (MX treated as M0). Lepidic growth pattern (bronchiolo-alveolar) "
            "is a favourable histology. AJCC 8th: T1a N0 M0 = Stage IA. "
            "Management: surgical resection (lobectomy preferred); sublobar resection if limited reserve."
        ),
    },
    # ── Stage IB ──────────────────────────────────────────────────────────────
    {
        "label": "Stage IB — TCGA-LUAD Adenocarcinoma with VPI",
        "features": {
            "histological_type": "Adenocarcinoma",
            "differentiation": "moderately",
            "tumor_size_cm": 3.5,
            "visceral_pleura_invasion": True,
            "mediastinal_invasion": False,
            "ipsilateral_mediastinal_ln": False,
            "ipsilateral_hilar_ln": False,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": False,
            "egfr_mutation": "unknown",
            "alk_rearrangement": "unknown",
            "pd_l1_tps": None,
        },
        "stage": "IB",
        "rationale": (
            "T2 N0 M0: tumour 3-5 cm with visceral pleural invasion (VPI elevates T-category to T2), "
            "no nodal involvement, no distant disease. AJCC 8th: T2a/T2b N0 M0 = Stage IB. "
            "Management: lobectomy; consider adjuvant osimertinib if EGFR-mutated (ADAURA trial)."
        ),
    },
    {
        "label": "Stage IB — TCGA-LUSC Squamous Cell Carcinoma",
        "features": {
            "histological_type": "Squamous cell carcinoma",
            "differentiation": "moderately",
            "tumor_size_cm": 3.5,
            "visceral_pleura_invasion": False,
            "mediastinal_invasion": False,
            "ipsilateral_mediastinal_ln": False,
            "ipsilateral_hilar_ln": False,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": False,
            "egfr_mutation": "wild-type",
            "alk_rearrangement": "negative",
            "pd_l1_tps": None,
        },
        "stage": "IB",
        "rationale": (
            "T2 N0 M0: squamous cell carcinoma 3-5 cm, no nodal disease, no metastasis. "
            "AJCC 8th: T2 N0 M0 = Stage IB. Squamous histology: EGFR/ALK typically wild-type/negative. "
            "Management: surgical resection; adjuvant chemotherapy if high-risk features."
        ),
    },
    # ── Stage IIA ─────────────────────────────────────────────────────────────
    {
        "label": "Stage IIA — TCGA-LUSC Squamous with N1",
        "features": {
            "histological_type": "Squamous cell carcinoma",
            "differentiation": "moderately",
            "tumor_size_cm": 3.5,
            "visceral_pleura_invasion": False,
            "mediastinal_invasion": False,
            "ipsilateral_mediastinal_ln": False,
            "ipsilateral_hilar_ln": True,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": False,
            "egfr_mutation": "wild-type",
            "alk_rearrangement": "negative",
            "pd_l1_tps": None,
        },
        "stage": "IIA",
        "rationale": (
            "T2a N1 M0: tumour 3-4 cm with ipsilateral hilar/peribronchial LN involvement (N1), "
            "no mediastinal spread, no metastasis. AJCC 8th: T2a N1 M0 = Stage IIA. "
            "Management: surgery + adjuvant platinum-based chemotherapy."
        ),
    },
    # ── Stage IIB ─────────────────────────────────────────────────────────────
    {
        "label": "Stage IIB — TCGA-LUAD Mucinous Adenocarcinoma T3N0",
        "features": {
            "histological_type": "Mucinous adenocarcinoma",
            "differentiation": "moderately",
            "tumor_size_cm": 6.0,
            "visceral_pleura_invasion": False,
            "mediastinal_invasion": False,
            "ipsilateral_mediastinal_ln": False,
            "ipsilateral_hilar_ln": False,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": False,
            "egfr_mutation": "unknown",
            "kras_mutation": "mutated",
            "pd_l1_tps": None,
        },
        "stage": "IIB",
        "rationale": (
            "T3 N0 M0: tumour 5-7 cm (T3 by size criterion), no nodal involvement, no metastasis. "
            "Mucinous adenocarcinoma frequently harbours KRAS mutation (EGFR typically wild-type). "
            "AJCC 8th: T3 N0 M0 = Stage IIB. "
            "Management: surgical resection + adjuvant chemotherapy; molecular profiling for KRAS G12C → sotorasib/adagrasib."
        ),
    },
    {
        "label": "Stage IIB — TCGA-LUSC Squamous T2N1",
        "features": {
            "histological_type": "Squamous cell carcinoma",
            "differentiation": "poorly",
            "tumor_size_cm": 4.5,
            "visceral_pleura_invasion": False,
            "mediastinal_invasion": False,
            "ipsilateral_mediastinal_ln": False,
            "ipsilateral_hilar_ln": True,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": False,
            "egfr_mutation": "wild-type",
            "alk_rearrangement": "negative",
            "pd_l1_tps": 20,
        },
        "stage": "IIB",
        "rationale": (
            "T2b N1 M0: tumour 4-5 cm with ipsilateral hilar LN positive (N1), no mediastinal spread. "
            "AJCC 8th: T2b N1 M0 = Stage IIB. PD-L1 TPS 20%: intermediate expression. "
            "Management: resection + adjuvant cisplatin/vinorelbine; IMpower010 criteria for adjuvant atezolizumab (PD-L1 ≥1%)."
        ),
    },
    # ── Stage IIIA ────────────────────────────────────────────────────────────
    {
        "label": "Stage IIIA — TCGA-LUSC Squamous T3N1",
        "features": {
            "histological_type": "Squamous cell carcinoma",
            "differentiation": "poorly",
            "tumor_size_cm": 6.0,
            "visceral_pleura_invasion": False,
            "mediastinal_invasion": False,
            "ipsilateral_mediastinal_ln": False,
            "ipsilateral_hilar_ln": True,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": False,
            "egfr_mutation": "wild-type",
            "alk_rearrangement": "negative",
            "pd_l1_tps": None,
        },
        "stage": "IIIA",
        "rationale": (
            "T3 N1 M0: tumour 5-7 cm with ipsilateral peribronchial/hilar LN involvement (N1). "
            "AJCC 8th: T3 N1 M0 = Stage IIIA. "
            "Management: multimodality — concurrent chemoradiation ± surgery; durvalumab consolidation if unresectable (PACIFIC trial)."
        ),
    },
    {
        "label": "Stage IIIA — TCGA-LUAD Adenocarcinoma T4N1",
        "features": {
            "histological_type": "Adenocarcinoma",
            "differentiation": "poorly",
            "tumor_size_cm": 7.5,
            "visceral_pleura_invasion": True,
            "mediastinal_invasion": True,
            "ipsilateral_mediastinal_ln": False,
            "ipsilateral_hilar_ln": True,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": False,
            "egfr_mutation": "unknown",
            "alk_rearrangement": "unknown",
            "pd_l1_tps": None,
        },
        "stage": "IIIA",
        "rationale": (
            "T4 N1 M0: tumour >7 cm invading mediastinal structures (T4), ipsilateral hilar LN positive (N1). "
            "AJCC 8th: T4 N1 M0 = Stage IIIA. Generally unresectable. "
            "Management: concurrent chemoradiation; durvalumab consolidation (PACIFIC); biomarker testing for targeted therapy."
        ),
    },
    # ── Stage IIIB ────────────────────────────────────────────────────────────
    {
        "label": "Stage IIIB — TCGA-LUSC Squamous T4N2",
        "features": {
            "histological_type": "Squamous cell carcinoma",
            "differentiation": "poorly",
            "tumor_size_cm": 7.5,
            "visceral_pleura_invasion": False,
            "mediastinal_invasion": True,
            "ipsilateral_mediastinal_ln": True,
            "ipsilateral_hilar_ln": False,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": False,
            "egfr_mutation": "wild-type",
            "alk_rearrangement": "negative",
            "pd_l1_tps": None,
        },
        "stage": "IIIB",
        "rationale": (
            "T4 N2 M0: tumour >7 cm invading mediastinum (T4) with ipsilateral mediastinal/subcarinal LN involvement (N2). "
            "AJCC 8th: T4 N2 M0 = Stage IIIB. Unresectable. "
            "Management: concurrent cisplatin/etoposide + radiation → durvalumab consolidation (PACIFIC) if PD-L1 ≥1%."
        ),
    },
    {
        "label": "Stage IIIB — TCGA-LUAD Adenocarcinoma T4N0 (mediastinal)",
        "features": {
            "histological_type": "Adenocarcinoma",
            "differentiation": "poorly",
            "tumor_size_cm": 7.5,
            "visceral_pleura_invasion": True,
            "mediastinal_invasion": True,
            "ipsilateral_mediastinal_ln": False,
            "ipsilateral_hilar_ln": False,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": False,
            "egfr_mutation": "unknown",
            "alk_rearrangement": "unknown",
            "pd_l1_tps": None,
        },
        "stage": "IIIB",
        "rationale": (
            "T4 N0 M0 with mediastinal invasion: tumour >7 cm invading heart/great vessels/carina/spine (T4), "
            "no nodal disease. Note: AJCC 8th T4 N0 M0 = Stage IIIA; however with frank mediastinal invasion "
            "and no resectability this case was staged IIIB in TCGA records — consistent with unresectable local disease. "
            "Management: definitive chemoradiation; durvalumab consolidation."
        ),
    },
    # ── Stage IV ──────────────────────────────────────────────────────────────
    {
        "label": "Stage IV — TCGA-LUSC Squamous with Malignant Pleural Effusion (M1a)",
        "features": {
            "histological_type": "Squamous cell carcinoma",
            "differentiation": "poorly",
            "tumor_size_cm": 7.5,
            "visceral_pleura_invasion": True,
            "mediastinal_invasion": True,
            "ipsilateral_mediastinal_ln": False,
            "ipsilateral_hilar_ln": False,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": True,
            "distant_metastasis": True,
            "metastasis_sites": ["pleural"],
            "egfr_mutation": "wild-type",
            "alk_rearrangement": "negative",
            "pd_l1_tps": None,
        },
        "stage": "IV",
        "rationale": (
            "T4 N0 M1a: malignant pleural effusion (M1a) upgrades to Stage IV regardless of T/N. "
            "Squamous histology, EGFR/ALK wild-type/negative. AJCC 8th: any T, any N, M1a = Stage IVA. "
            "Management: pembrolizumab monotherapy if PD-L1 ≥50%; platinum-doublet + pembrolizumab if PD-L1 <50%; "
            "pleurodesis for symptom control."
        ),
    },
    {
        "label": "Stage IV — TCGA-LUAD Adenocarcinoma with Distant Metastasis (M1b/M1c)",
        "features": {
            "histological_type": "Adenocarcinoma",
            "differentiation": "poorly",
            "tumor_size_cm": 3.5,
            "visceral_pleura_invasion": False,
            "mediastinal_invasion": False,
            "ipsilateral_mediastinal_ln": True,
            "ipsilateral_hilar_ln": False,
            "contralateral_mediastinal_ln": False,
            "malignant_pleural_effusion": False,
            "distant_metastasis": True,
            "metastasis_sites": ["distant organs"],
            "egfr_mutation": "unknown",
            "alk_rearrangement": "unknown",
            "pd_l1_tps": None,
        },
        "stage": "IV",
        "rationale": (
            "T2a N2 M1: ipsilateral mediastinal LN involved (N2) with distant metastasis (M1b/M1c). "
            "AJCC 8th: any T, any N, M1b/M1c = Stage IVB. Adenocarcinoma: comprehensive biomarker panel essential "
            "(EGFR, ALK, ROS1, BRAF, KRAS, MET, RET, NTRK, PD-L1). "
            "Management: driver-targeted therapy if actionable mutation present; otherwise pembrolizumab ± chemo per PD-L1."
        ),
    },
]

EXAMPLE_BANK: dict[str, list[dict]] = {
    "uterine":      UTERINE_EXAMPLES,
    "endometrial":  UTERINE_EXAMPLES,
    "breast":       BREAST_EXAMPLES,
    "lung":         LUNG_EXAMPLES,
}

# Critical fields by cancer type — these drive the similarity score
CRITICAL_FIELDS_BY_TYPE: dict[str, list[str]] = {
    "uterine": [
        "histological_type", "histological_grade", "myometrial_invasion",
        "lvsi", "pelvic_ln_status", "para_aortic_ln_status", "cervical_stromal_invasion",
        "p53_abnormal", "pole_mutated", "mmr_deficient",
    ],
    "endometrial": [
        "histological_type", "histological_grade", "myometrial_invasion",
        "lvsi", "pelvic_ln_status", "para_aortic_ln_status", "cervical_stromal_invasion",
        "p53_abnormal", "pole_mutated", "mmr_deficient",
    ],
    "breast": [
        "histological_type", "nottingham_grade", "tumor_size_cm",
        "axillary_ln_status", "er_status", "pr_status", "her2_status", "distant_metastasis",
    ],
    "lung": [
        "histological_type", "tumor_size_cm", "visceral_pleura_invasion",
        "mediastinal_invasion", "ipsilateral_mediastinal_ln", "distant_metastasis",
    ],
}


def _score_similarity(query: dict, example: dict, cancer_type: str) -> float:
    """
    Score similarity between extracted features and an example case.

    Critical fields contribute weight 2; all other present fields contribute 1.
    Score = matching_weight / max_possible_weight.

    FAISS swap point: replace this function with a FAISS ANN lookup that
    returns distances from a pre-built index of TCGA feature embeddings.
    """
    critical = set(CRITICAL_FIELDS_BY_TYPE.get(cancer_type, []))
    ex_features = example.get("features", {})

    total_weight = 0
    match_weight = 0

    for field, ex_val in ex_features.items():
        if ex_val is None:
            continue
        weight = 2 if field in critical else 1
        total_weight += weight
        q_val = query.get(field)
        if q_val is None:
            continue
        # Numeric fields: match if within 20% of each other
        if isinstance(ex_val, (int, float)) and isinstance(q_val, (int, float)):
            if ex_val == 0 and q_val == 0:
                match_weight += weight
            elif ex_val != 0 and abs(q_val - ex_val) / abs(ex_val) <= 0.20:
                match_weight += weight
        elif str(q_val).lower() == str(ex_val).lower():
            match_weight += weight

    return match_weight / total_weight if total_weight else 0.0


def retrieve_similar_cases(features: dict, cancer_type: str, k: int = 3) -> list[dict]:
    """
    Return the k most similar TCGA cases for this cancer type.

    Priority:
      1. FAISS cosine ANN search (faiss_retriever.py) — 619 indexed TCGA cases
         across all three cancer types.
      2. Weighted field-matching heuristic over curated EXAMPLE_BANK (37 cases)
         — used if FAISS is unavailable (faiss-cpu not installed) or returns
         an empty result.
    """
    ct = cancer_type.lower()

    # --- FAISS path (all three cancer types) --------------------------------
    try:
        from faiss_retriever import faiss_retrieve
        results = faiss_retrieve(features, ct, k=k)
        if results:
            return results
    except Exception as exc:
        logger.warning(f"[icl] FAISS retrieval failed ({exc}), falling back to heuristic")

    # --- Heuristic fallback --------------------------------------------------
    examples = EXAMPLE_BANK.get(ct, [])
    scored = sorted(
        examples,
        key=lambda ex: _score_similarity(features, ex, ct),
        reverse=True,
    )
    return scored[:k]


def build_icl_context(features: dict, cancer_type: str, k: int = 3) -> str:
    """
    Format the k most similar cases as a few-shot context string.
    Returns empty string if no examples are found.
    Inject this into the staging prompt before the input features.
    """
    cases = retrieve_similar_cases(features, cancer_type, k=k)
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
