from django.db import models
import uuid
from .encryption import EncryptedTextField

class PathologyReport(models.Model):
    """Stores the uploaded document and its temporal context."""
    TIMELINE_CHOICES = [
        ('current', 'Current Encounter'),
        ('historical', 'Historical / Pre-check'),
    ]
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # References the external patient-service
    patient_id = models.CharField(max_length=100) 
    file = models.FileField(upload_to='reports/%Y/%m/%d/')
    timeline_context = models.CharField(max_length=20, choices=TIMELINE_CHOICES, default='current')
    uploaded_at = models.DateTimeField(auto_now_add=True)
    
    # References the external auth-service instead of a local User ForeignKey
    uploaded_by_id = models.CharField(max_length=100, null=True, blank=True)
    
    # Hash of the file to detect exact duplicates across batches
    file_hash = models.CharField(max_length=64, blank=True, null=True) 

    def __str__(self):
        return f"Report {self.id} - {self.get_timeline_context_display()}"

class ExtractedData(models.Model):
    """Stores the active, current state of the AI extraction."""
    report = models.OneToOneField(PathologyReport, on_delete=models.CASCADE, related_name='extracted_data')
    clinical_summary = EncryptedTextField(blank=True, null=True)
    patient_summary = EncryptedTextField(blank=True, null=True)
    raw_ocr_text = EncryptedTextField(blank=True, null=True)
    
    # Storing structured JSON mapping dynamically from the LLM
    biomarkers = models.JSONField(default=dict)
    clinical_features = models.JSONField(default=dict)   # raw Claude feature extraction
    staging_data = models.JSONField(default=dict)
    treatment_recs = models.JSONField(default=dict)
    
    # Cancer type used for this analysis run
    cancer_type = models.CharField(max_length=50, blank=True, null=True)

    # Pipeline confidence and gaps
    confidence = models.FloatField(default=0.0)
    field_coverage = models.FloatField(default=0.0)
    verification_confidence = models.FloatField(default=0.0)
    uncertainty_factors = models.JSONField(default=list)
    missing_information = models.JSONField(default=list)

    # Summary publish tracking (P5)
    summary_published_at = models.DateTimeField(null=True, blank=True)
    summary_published_by_id = models.CharField(max_length=100, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

class OverrideLineage(models.Model):
    """The Audit Trail: Captures Who, What, When, Where, and Why."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    extraction = models.ForeignKey(ExtractedData, on_delete=models.CASCADE, related_name='overrides')
    
    # WHO & WHEN (Referencing auth-service)
    user_id = models.CharField(max_length=100)
    timestamp = models.DateTimeField(auto_now_add=True)
    
    # WHERE — which field was changed, and network context of the request
    field_changed = models.CharField(max_length=100) # e.g., "staging.stage", "biomarkers.er"
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=512, blank=True, null=True)

    # WHAT
    original_value = EncryptedTextField()
    new_value = EncryptedTextField()

    # WHY
    justification = EncryptedTextField()

    class Meta:
        ordering = ['-timestamp'] # Newest overrides first

    def __str__(self):
        return f"Override by User {self.user_id} on {self.field_changed} at {self.timestamp}"