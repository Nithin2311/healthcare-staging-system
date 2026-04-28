from django.shortcuts import render, redirect
from django.views import View
from django.http import JsonResponse
from django.conf import settings
from .services import DatabaseService
import logging
import requests
from .models import PathologyReport, ExtractedData, OverrideLineage
import hashlib
from django.utils import timezone
from django.db import transaction

logger = logging.getLogger(__name__)


class ClinicianDashboardView(View):
    """Dashboard view for clinicians"""
    
    def get(self, request):
        """Render clinician dashboard"""
        try:
            # Get clinician profile
            clinician = DatabaseService.get_clinician_by_user_id(request.user_id)
            
            # Real stats from local DB (PathologyReport / ExtractedData)
            assigned_patients = DatabaseService.get_clinician_patients(clinician['id']) if clinician else []
            assigned_patient_ids = [str(p['id']) for p in (assigned_patients or [])]
            total_patients = len(assigned_patient_ids)

            from .models import PathologyReport, ExtractedData
            total_staged = ExtractedData.objects.filter(
                report__patient_id__in=assigned_patient_ids,
                staging_data__isnull=False,
            ).exclude(staging_data={}).count()
            recent_reports = (
                PathologyReport.objects
                .filter(patient_id__in=assigned_patient_ids)
                .order_by('-uploaded_at')[:5]
            )

            context = {
                'user': request.user_data,
                'clinician': clinician,
                'stats': {
                    'total_patients': total_patients,
                    'total_staged': total_staged,
                    'today_appointments': 0,
                    'pending_appointments': 0,
                    'completed_appointments': 0
                },
                'recent_reports': recent_reports,
                'upcoming_appointments': [],
                'recent_patients': [],
                'notifications': []
            }
            
            return render(request, 'clinician_dashboard.html', context)
            
        except Exception as e:
            logger.error(f"Failed to load dashboard: {e}")
            return render(request, 'clinician_dashboard.html', {
                'error': 'Failed to load dashboard data'
            })


class PatientDashboardView(View):
    """Dashboard view for a specific patient"""
    
    def get(self, request, patient_id):
        """Render patient dashboard"""
        try:
            # Get clinician profile
            clinician = DatabaseService.get_clinician_by_user_id(request.user_id)
            if not clinician:
                from django.http import HttpResponse
                return HttpResponse('Clinician profile not found', status=404)
            
            # Check if clinician is assigned to this patient
            # Get all patients assigned to this clinician
            assigned_patients = DatabaseService.get_clinician_patients(clinician['id'])
            patient_ids = [p['id'] for p in assigned_patients]
            
            if patient_id not in patient_ids:
                from django.http import HttpResponse
                return HttpResponse('You are not authorized to view this patient', status=403)
            
            # Get patient details
            patient = DatabaseService.get_patient(patient_id)
            if not patient:
                from django.http import HttpResponse
                return HttpResponse('Patient not found', status=404)
            
            # Get user info for patient
            if patient.get('user_id'):
                user = DatabaseService.get_user(patient['user_id'])
                if user:
                    patient['user'] = user
            
            # Log access
            DatabaseService.log_event('clinician_accessed_patient_dashboard', 'clinician-service', {
                'user_id': request.user_id,
                'clinician_id': clinician['id'],
                'patient_id': patient_id
            })
            
            # Get medical records for the patient
            medical_records_response = DatabaseService.get_patient_medical_records(patient_id)
            
            # Handle paginated response
            if isinstance(medical_records_response, dict) and 'results' in medical_records_response:
                medical_records = medical_records_response['results']
            else:
                medical_records = medical_records_response
            
            logger.info(f"Medical records for patient {patient_id}: {len(medical_records)} records found")
            
            # Get published staging summaries for this patient
            published_summaries = ExtractedData.objects.filter(
                report__patient_id=str(patient_id),
                summary_published_at__isnull=False
            ).select_related('report').order_by('-summary_published_at')

            # Prepare context for template
            context = {
                'user': request.user_data,
                'clinician': clinician,
                'patient': patient,
                'medical_records': medical_records,
                'published_summaries': published_summaries,
                'prescriptions': [],    # Stub - will be implemented later
                'appointments': [],     # Stub - will be implemented later
                'recent_activity': []   # Stub - will be implemented later
            }
            
            return render(request, 'patient_dashboard.html', context)
            
        except Exception as e:
            logger.error(f"Failed to load patient dashboard: {e}")
            from django.http import HttpResponse
            return HttpResponse(f'Failed to load patient dashboard: {str(e)}', status=500)


class AddMedicalRecordView(View):
    """View for adding medical records"""
    
    def get(self, request, patient_id):
        """Render add medical record form"""
        try:
            # Get clinician profile
            clinician = DatabaseService.get_clinician_by_user_id(request.user_id)
            if not clinician:
                from django.http import HttpResponse
                return HttpResponse('Clinician profile not found', status=404)
            
            # Check if clinician is assigned to this patient
            assigned_patients = DatabaseService.get_clinician_patients(clinician['id'])
            patient_ids = [p['id'] for p in assigned_patients]
            
            if patient_id not in patient_ids:
                from django.http import HttpResponse
                return HttpResponse('You are not authorized to add records for this patient', status=403)
            
            # Get patient details
            patient = DatabaseService.get_patient(patient_id)
            if not patient:
                from django.http import HttpResponse
                return HttpResponse('Patient not found', status=404)
            
            # Get user info for patient
            if patient.get('user_id'):
                user = DatabaseService.get_user(patient['user_id'])
                if user:
                    patient['user'] = user
            
            # Get medical record types
            medical_record_types = DatabaseService.get_medical_record_types()
            
            context = {
                'user': request.user_data,
                'patient': patient,
                'medical_record_types': medical_record_types
            }
            
            return render(request, 'add_medical_record.html', context)
            
        except Exception as e:
            logger.error(f"Failed to load add medical record page: {e}")
            from django.http import HttpResponse
            return HttpResponse(f'Failed to load add medical record page: {str(e)}', status=500)
    
    def post(self, request, patient_id):
        """Handle medical record upload"""
        try:
            # Get clinician profile
            clinician = DatabaseService.get_clinician_by_user_id(request.user_id)
            if not clinician:
                from django.http import HttpResponse
                return HttpResponse('Clinician profile not found', status=404)
            
            # Check if clinician is assigned to this patient
            assigned_patients = DatabaseService.get_clinician_patients(clinician['id'])
            patient_ids = [p['id'] for p in assigned_patients]
            
            if patient_id not in patient_ids:
                from django.http import HttpResponse
                return HttpResponse('You are not authorized to add records for this patient', status=403)
            
            # Get form data
            record_type_name = request.POST.get('recordType')
            uploaded_file = request.FILES.get('document')
            
            if not record_type_name or not uploaded_file:
                from django.http import HttpResponse
                return HttpResponse('Missing required fields', status=400)
            
            # Get medical record type ID from name
            medical_record_types = DatabaseService.get_medical_record_types()
            record_type_id = None
            for record_type in medical_record_types:
                if record_type['type_name'] == record_type_name:
                    record_type_id = record_type['id']
                    break
            
            if not record_type_id:
                from django.http import HttpResponse
                return HttpResponse('Invalid record type', status=400)
            
            # Call file-service to upload the medical record
            import requests
            from django.conf import settings
            
            # Prepare the multipart form data
            files = {'file': (uploaded_file.name, uploaded_file, uploaded_file.content_type)}
            data = {
                'patient_id': patient_id,
                'medical_record_type_id': record_type_id
            }
            
            # Get JWT token from request
            auth_header = request.headers.get('Authorization', '')
            if not auth_header:
                # Try to get from cookie if not in header
                jwt_token = request.COOKIES.get('access_token', '')
                if jwt_token:
                    auth_header = f'Bearer {jwt_token}'
            
            headers = {}
            if auth_header:
                headers['Authorization'] = auth_header
            
            # Make request to file-service
            response = requests.post(
                f"{settings.FILE_SERVICE_URL}/api/files/upload/medical-record",
                files=files,
                data=data,
                headers=headers
            )
            
            if response.status_code == 201:
                # Success - redirect to patient dashboard
                return redirect('patient-dashboard-template', patient_id=patient_id)
            else:
                # Handle error
                error_msg = 'Failed to upload medical record'
                try:
                    error_data = response.json()
                    error_msg = error_data.get('message', error_msg)
                except:
                    pass
                
                from django.http import HttpResponse
                return HttpResponse(error_msg, status=response.status_code)
                
        except Exception as e:
            logger.error(f"Failed to upload medical record: {e}")
            from django.http import HttpResponse
            return HttpResponse(f'Failed to upload medical record: {str(e)}', status=500)

class ClinicianStagingView(View):
    """View for rendering the LM Staging page for clinicians"""
    
    def get(self, request):
        """Render the staging upload template"""
        try:
            clinician = DatabaseService.get_clinician_by_user_id(request.user_id)
            if not clinician:
                from django.http import HttpResponse
                return HttpResponse('Clinician profile not found', status=404)
            
            DatabaseService.log_event('clinician_accessed_staging', 'clinician-service', {
                'user_id': request.user_id,
                'clinician_id': clinician['id']
            })
            
            patient_id = request.GET.get('patient_id', '')
            context = {
                'user': request.user_data,
                'clinician': clinician,
                'patient_id': patient_id,
            }
            response = render(request, 'staging.html', context)
            response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            response['Pragma'] = 'no-cache'
            response['Expires'] = '0'
            return response

        except Exception as e:
            logger.error(f"Failed to load staging page: {e}")
            from django.http import HttpResponse
            return HttpResponse(f'Failed to load staging page: {str(e)}', status=500)

    def post(self, request):
        """Handle document uploads, check for duplicates, and initialize AI pipeline"""
        try:
            clinician = DatabaseService.get_clinician_by_user_id(request.user_id)
            if not clinician:
                from django.http import HttpResponse
                return HttpResponse('Clinician profile not found', status=404)

            # 1. Extract data from the frontend form
            timeline_context = request.POST.get('timeline', 'current')
            cancer_type = request.POST.get('cancer_type', '')
            patient_id = request.POST.get('patient_id', '').strip()
            uploaded_files = request.FILES.getlist('file-upload')

            processed_reports = []
            duplicate_warning_files = [] # List to track files that need a warning

            # 2. Save each file and check for historical duplicates
            for uploaded_file in uploaded_files:
                # Calculate SHA-256 Hash of the file in chunks to handle large PDFs
                sha256_hash = hashlib.sha256()
                for chunk in uploaded_file.chunks():
                    sha256_hash.update(chunk)
                file_hash = sha256_hash.hexdigest()
                
                # IMPORTANT: Reset the file pointer after reading so Django can save it properly
                uploaded_file.seek(0) 

                # Check Database for Duplicate Fingerprints
                existing_reports = PathologyReport.objects.filter(file_hash=file_hash)
                has_previous_overrides = False
                
                for old_report in existing_reports:
                    # If an old report exists, check if it has associated ExtractedData and Overrides
                    if hasattr(old_report, 'extracted_data') and old_report.extracted_data.overrides.exists():
                        has_previous_overrides = True
                        break
                
                # If this exact file was uploaded before AND had human corrections, flag it
                if has_previous_overrides:
                    duplicate_warning_files.append(uploaded_file.name)

                # Create the Report + ExtractedData records atomically so a
                # failure in either leaves no orphaned rows in the database.
                with transaction.atomic():
                    report = PathologyReport.objects.create(
                        patient_id=patient_id or 'UNASSIGNED',
                        file=uploaded_file,
                        timeline_context=timeline_context,
                        uploaded_by_id=request.user_id,
                        file_hash=file_hash
                    )
                    extracted = ExtractedData.objects.create(
                        report=report,
                        clinical_summary="Pending AI extraction...",
                        patient_summary="Pending AI extraction...",
                        raw_ocr_text="Pending OCR processing...",
                    )

                # Submit file to OCR service for text extraction
                auth_header = request.META.get('HTTP_AUTHORIZATION', '')
                if not auth_header:
                    jwt_token = request.COOKIES.get('access_token', '')
                    if jwt_token:
                        auth_header = f'Bearer {jwt_token}'

                job_id = None
                try:
                    filename = report.file.name.split('/')[-1]
                    with report.file.open('rb') as f:
                        ocr_resp = requests.post(
                            f"{settings.OCR_SERVICE_URL}/api/ocr/submit/",
                            files={'file': (filename, f, 'application/pdf')},
                            headers={'Authorization': auth_header},
                            timeout=30,
                        )
                    if ocr_resp.status_code in [200, 202]:
                        job_id = ocr_resp.json().get('job_id')
                        logger.info(f"OCR job submitted: {job_id}")
                    else:
                        logger.error(f"OCR submission failed: {ocr_resp.status_code} — {ocr_resp.text[:200]}")
                except Exception as ocr_err:
                    logger.error(f"OCR submission error: {ocr_err}")

                processed_reports.append({'report': report, 'job_id': job_id})

            first = processed_reports[0] if processed_reports else {}

            # 3. Re-render the page with report context for Alpine.js to pick up
            context = {
                'user': request.user_data,
                'clinician': clinician,
                'results_ready': True,
                'active_timeline': timeline_context,
                'report_id': str(first.get('report').id) if first.get('report') else '',
                'job_id': first.get('job_id') or '',
                'cancer_type': cancer_type,
                'patient_id': patient_id,
                'duplicate_warnings': ", ".join(duplicate_warning_files),
            }
            return render(request, 'staging.html', context)

        except Exception as e:
            logger.error(f"Failed to process staging upload: {e}")
            from django.http import HttpResponse
            return HttpResponse(f'Failed to process upload: {str(e)}', status=500)