"""
Staging Service — FastAPI application
Exposes the cancer staging + treatment recommendation pipeline over HTTP.
Port: 8011
"""

import logging
import os
import jwt
from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel
from typing import Optional
from pipeline import run_full_pipeline

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="Staging Service", version="1.0.0")

JWT_SECRET = os.getenv("JWT_SECRET_KEY")
if not JWT_SECRET:
    raise RuntimeError("JWT_SECRET_KEY environment variable is not set")
SUPPORTED_CANCER_TYPES = ["uterine", "endometrial", "breast", "lung"]


# ---------- Auth ----------

def verify_token(authorization: str) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authorization header required")
    token = authorization.split(" ", 1)[1]
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")


# ---------- Schemas ----------

class AnalyzeRequest(BaseModel):
    cancer_type: str
    ocr_text: str
    report_id: Optional[str] = None
    # Clinician-confirmed biomarker values from the Biomarkers tab.
    # These override whatever was extracted from OCR text, ensuring
    # clinician corrections propagate into the staging decision.
    biomarker_overrides: Optional[dict] = None


class AnalyzeResponse(BaseModel):
    success: bool
    report_id: Optional[str]
    cancer_type: str
    clinical_features: dict
    biomarkers: dict
    staging_data: dict
    treatment_recs: dict
    rationale: str
    patient_summary: str = ""
    missing_information: list
    confidence: float
    # Double-prompt CoT confidence breakdown
    field_coverage: float = 0.0
    verification_confidence: float = 0.0
    uncertainty_factors: list = []


# ---------- Routes ----------

@app.get("/health")
def health():
    try:
        from faiss_retriever import faiss_index_sizes
        icl_index = faiss_index_sizes()
    except Exception:
        icl_index = {"error": "faiss_retriever not available"}
    return {
        "status": "ok",
        "service": "staging-service",
        "icl_index": icl_index,
    }


@app.post("/api/staging/analyze", response_model=AnalyzeResponse)
def analyze(request: AnalyzeRequest, authorization: str = Header(...)):
    verify_token(authorization)

    cancer_type = request.cancer_type.lower()
    if cancer_type not in SUPPORTED_CANCER_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported cancer type '{cancer_type}'. Supported: {SUPPORTED_CANCER_TYPES}"
        )

    if not request.ocr_text or len(request.ocr_text.strip()) < 50:
        raise HTTPException(status_code=400, detail="ocr_text is too short to analyze")
    if len(request.ocr_text) > 50_000:
        raise HTTPException(status_code=400, detail="ocr_text exceeds maximum allowed length (50,000 characters)")

    logger.info(f"[analyze] cancer_type={cancer_type} report_id={request.report_id}")

    try:
        result = run_full_pipeline(
            ocr_text=request.ocr_text,
            cancer_type=cancer_type,
            biomarker_overrides=request.biomarker_overrides or {},
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error(f"[analyze] Unexpected error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal pipeline error")

    return AnalyzeResponse(
        success=True,
        report_id=request.report_id,
        **result,
    )
