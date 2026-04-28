"""
Staging pipeline orchestrator.
Calls Claude API twice per report:
  1. Extract structured clinical features from raw OCR text
  2. Apply cancer-specific staging + treatment recommendation logic

Confidence score: computed deterministically from weighted field coverage
(not Claude's self-reported float, which is uncalibrated).
"""

import json
import logging
import os
import anthropic
from cancer_pipelines import uterine, breast, lung
from icl_retrieval import build_icl_context

logger = logging.getLogger(__name__)

CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-4-6")

CANCER_MODULES = {
    "uterine": uterine,
    "endometrial": uterine,
    "breast": breast,
    "lung": lung,
}


def _get_client() -> anthropic.Anthropic:
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY environment variable not set")
    return anthropic.Anthropic(api_key=api_key)


# Values that count as "absent" for confidence and missing-field detection.
# Includes explicit "not tested" / "not done" strings that Claude returns when
# a test wasn't ordered — these carry no staging information.
# Note: [] cannot go in a frozenset (unhashable); empty lists are checked separately.
_NULL_FEATURE_VALUES = frozenset([
    None, "", "not tested", "not done", "not reported",
    "N/A", "n/a", "unknown", "Unknown", "null",
])


def _is_null_feature(value) -> bool:
    """Return True if the feature value carries no staging information."""
    return value in _NULL_FEATURE_VALUES or value == []


def compute_confidence(features: dict, module) -> float:
    """
    Deterministic confidence score based on weighted field coverage.

    Each cancer module defines CONFIDENCE_FIELDS: {field_name: weight}.
    Critical fields (weight=2) directly determine T/N/M category.
    Standard fields (weight=1) refine staging or treatment pathways.

    Score = sum(weight for present fields) / sum(all weights)
    A field is "present" if its value is not in _NULL_FEATURE_VALUES.
    """
    field_weights = getattr(module, "CONFIDENCE_FIELDS", {})
    if not field_weights:
        return 0.0

    total_weight = sum(field_weights.values())
    present_weight = sum(
        weight
        for field, weight in field_weights.items()
        if not _is_null_feature(features.get(field))
    )
    return round(present_weight / total_weight, 3) if total_weight else 0.0


CONFIDENCE_VERIFICATION_PROMPT = """You are a senior oncology peer reviewer conducting a second-opinion check.

A staging model analysed a pathology report and proposed the following decision. Your job is to
critically evaluate its reasoning — NOT to re-stage from scratch.

EXTRACTED CLINICAL FEATURES:
{features_json}

PROPOSED STAGING DECISION:
  Stage: {stage}
  TNM:   {tnm}

STAGING RATIONALE (chain-of-thought from the staging model):
{rationale}

Evaluate the following:
1. Does the rationale use the correct stage-defining criteria and correctly distinguish the chosen
   stage from plausible adjacent stages?
2. Are there missing fields that would prevent reliable separation from an alternative stage?
3. Does the rationale correctly traverse T → N → M → final stage in order?

Return ONLY a valid JSON object — no commentary outside it:
{{
  "agree": true,
  "verification_confidence": 0.0,
  "uncertainty_factors": ["concise reason 1", "concise reason 2"],
  "alternative_stage": null
}}

Rules:
- "agree": true if the selected stage is supported by the staging rationale and there is no
  clearly better-supported alternative stage from the provided findings.

- "verification_confidence": 0.0–1.0. Determined PRIMARILY by rationale quality and
  SECONDARILY by missing-field burden. Be conservative.

  PRIMARY KEY — rationale quality:
    A. Correct: uses the right stage-defining criteria; correctly distinguishes chosen stage
       from plausible adjacent stages.
    B. Partially correct: mostly reasonable but does not fully resolve one important
       stage discriminator.
    C. Weak/incorrect: misses, misapplies, or contradicts key stage-defining criteria.

  SECONDARY KEY — missing-field burden:
    1. Low:      no important missing fields, or only non-decisive fields are absent.
    2. Moderate: some missing fields matter, but chosen stage remains reasonably supported.
    3. High:     missing fields prevent reliable separation from plausible alternative stages.

  Assign confidence by combining both keys in order:
    · A + 1 (Correct + Low)               → 0.85–0.95
    · A + 2 (Correct + Moderate)          → 0.75–0.84
    · A + 3 (Correct + High)              → 0.45–0.60
    · B + 1 (Partially correct + Low)     → 0.65–0.74
    · B + 2 (Partially correct + Moderate)→ 0.55–0.64
    · B + 3 (Partially correct + High)    → 0.45–0.54
    · C + 1 (Weak/incorrect + Low)        → 0.35–0.49
    · C + 2 (Weak/incorrect + Moderate)   → 0.20–0.34
    · C + 3 (Weak/incorrect + High)       → <0.20

- "uncertainty_factors": 1–4 short phrases (each under 12 words). Empty list [] if none.
- "alternative_stage": the alternative stage string only if agree=false, else null."""


def _verify_staging_confidence(
    client: anthropic.Anthropic,
    features: dict,
    staging_result: dict,
) -> dict:
    """
    Second Claude call — chain-of-thought verification of the staging decision.

    Returns {'agree': bool, 'verification_confidence': float, 'uncertainty_factors': list, ...}.
    Falls back to {'verification_confidence': 0.5, 'uncertainty_factors': []} on any error.
    """
    prompt = CONFIDENCE_VERIFICATION_PROMPT.format(
        features_json=json.dumps(features, indent=2),
        stage=staging_result.get("stage", "Unknown"),
        tnm=staging_result.get("tnm", "N/A"),
        rationale=(staging_result.get("rationale", "") or "No rationale provided.")[:2000],
    )
    try:
        return _call_claude(client, prompt)
    except Exception as e:
        logger.warning(f"[pipeline] Staging verification call failed: {e}")
        return {
            "agree": True,
            "verification_confidence": 0.0,
            "uncertainty_factors": ["Verification call failed — confidence not established"],
        }


def _call_claude(client: anthropic.Anthropic, prompt: str) -> dict:
    """Call Claude and parse the JSON response."""
    message = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=2048,
        temperature=0.1,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = message.content[0].text.strip()
    # Strip markdown code fences if Claude wraps the JSON
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


def run_full_pipeline(
    ocr_text: str,
    cancer_type: str,
    biomarker_overrides: dict | None = None,
) -> dict:
    """
    Full pipeline — three logical steps:
      Step 1 — Extract clinical features from raw OCR text (Claude call 1)
      Step 2 — Merge any clinician-confirmed biomarker overrides into features
      Step 3 — ICL retrieval + RetoMaton staging + treatment recs (Claude call 2)

    biomarker_overrides: dict of {field_key: value} from the clinician's
      confirmed biomarker tab.  These override whatever the model extracted,
      ensuring clinician corrections propagate into the staging decision.

    Returns a unified dict that maps directly to staging.html tab data.
    """
    cancer_type = cancer_type.lower()
    module = CANCER_MODULES.get(cancer_type)
    if module is None:
        raise ValueError(f"Unsupported cancer type: '{cancer_type}'. Supported: {list(CANCER_MODULES.keys())}")

    client = _get_client()

    # --- Step 1: Feature extraction ---
    logger.info(f"[pipeline] Step 1: Extracting features for {cancer_type} cancer")
    feature_prompt = module.get_feature_prompt(ocr_text)
    try:
        features = _call_claude(client, feature_prompt)
    except (json.JSONDecodeError, Exception) as e:
        logger.error(f"[pipeline] Feature extraction failed: {e}")
        features = {}

    # --- Step 2: Merge clinician biomarker overrides ---
    if biomarker_overrides:
        allowed_keys = set(getattr(module, "CONFIDENCE_FIELDS", {}).keys())
        sanitized = {k: v for k, v in biomarker_overrides.items() if k in allowed_keys}
        rejected = set(biomarker_overrides) - set(sanitized)
        if rejected:
            logger.warning(f"[pipeline] Rejected {len(rejected)} unknown override key(s): {rejected}")
        logger.info(f"[pipeline] Merging {len(sanitized)} clinician biomarker override(s)")
        features.update(sanitized)

    # --- Step 3: ICL retrieval + staging ---
    logger.info(f"[pipeline] Step 3: ICL retrieval + staging for {cancer_type} cancer")
    icl_context = build_icl_context(features, cancer_type, k=3)
    features_json = json.dumps(features, indent=2)
    staging_prompt = module.get_staging_prompt(features_json, icl_context=icl_context)
    try:
        staging_result = _call_claude(client, staging_prompt)
    except (json.JSONDecodeError, Exception) as e:
        logger.error(f"[pipeline] Staging failed: {e}")
        staging_result = {
            "stage": "Unable to determine",
            "tnm": "N/A",
            "treatment_recs": {"primary": "", "adjuvant": "", "followup": ""},
            "rationale": f"Staging failed: {str(e)}",
            "missing_information": [],
            "confidence": 0.0,
        }

    # --- Step 4: Chain-of-thought verification (double-prompt) ---
    # Professor feedback: use a second verification prompt to get a calibrated confidence
    # instead of relying on Claude's self-reported float (which overestimates).
    # Final confidence = 60% field coverage + 40% CoT verification.
    field_coverage = compute_confidence(features, module)
    verification = {"verification_confidence": 0.5, "uncertainty_factors": []}
    if staging_result.get("stage") and staging_result["stage"] not in ("Unable to determine", ""):
        logger.info(f"[pipeline] Step 4: CoT confidence verification for {cancer_type} cancer")
        verification = _verify_staging_confidence(client, features, staging_result)
    verification_confidence = float(verification.get("verification_confidence", 0.5))
    final_confidence = round(0.6 * field_coverage + 0.4 * verification_confidence, 3)
    logger.info(
        f"[pipeline] Confidence — field_coverage={field_coverage:.3f}, "
        f"verification={verification_confidence:.3f}, final={final_confidence:.3f}"
    )

    # --- Build the unified response ---
    biomarkers = module.get_biomarkers_from_features(features)

    staging_data = {
        "stage": staging_result.get("stage", ""),
        "tnm": staging_result.get("tnm", ""),
        "grade": (
            staging_result.get("figo_grade")
            or staging_result.get("nottingham_grade")
            or staging_result.get("histological_subtype")
            or ""
        ),
        "molecular_subtype": (
            staging_result.get("molecular_modifier")
            or staging_result.get("molecular_subtype")
            or staging_result.get("molecular_profile")
            or ""
        ),
    }

    # Compute missing fields DETERMINISTICALLY from actual extracted feature values.
    # We do NOT rely on Claude's missing_information list — Claude may say "I have enough
    # to stage" and return an empty list even when many CONFIDENCE_FIELDS are null.
    # This ensures the OCR tab warning always matches what's actually null in the features,
    # which in turn matches the "Not tested" / "Not reported" values shown in the Biomarkers tab.
    confidence_field_keys = set(getattr(module, "CONFIDENCE_FIELDS", {}).keys())
    critical_keys = {k for k, w in getattr(module, "CONFIDENCE_FIELDS", {}).items() if w >= 2}
    # Any CONFIDENCE_FIELD whose value is absent is reported as missing — critical fields first
    raw_missing = [f for f in confidence_field_keys if _is_null_feature(features.get(f))]
    missing_critical = [f for f in raw_missing if f in critical_keys]
    missing_standard = [f for f in raw_missing if f not in critical_keys]
    missing_information = missing_critical + missing_standard

    return {
        "cancer_type": cancer_type,
        "clinical_features": features,
        "biomarkers": biomarkers,
        "staging_data": staging_data,
        "treatment_recs": staging_result.get("treatment_recs", {}),
        "rationale": staging_result.get("rationale", ""),
        "patient_summary": staging_result.get("patient_summary", ""),
        "missing_information": missing_information,
        # Confidence breakdown (double-prompt CoT)
        "confidence": final_confidence,            # combined score (60% coverage + 40% CoT)
        "field_coverage": field_coverage,          # raw weighted field coverage
        "verification_confidence": verification_confidence,   # LLM's self-assessed confidence
        "uncertainty_factors": verification.get("uncertainty_factors", []),
    }
