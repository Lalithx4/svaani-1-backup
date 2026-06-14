import time
import requests
import logging
import json
import hashlib
import re
from typing import Dict, List, Any, Optional, Tuple
from enum import Enum
from app.export.ontology_mapper import ontology_mapper


# ── FHIR R4B Resource Models (Pydantic V2 powered) ──────────────────────────
# fhir.resources v8.x: R4 is replaced by R4B subpackage (backward compatible)
try:
    from fhir.resources.patient import Patient as FHIRPatient
    from fhir.resources.medicationrequest import MedicationRequest as FHIRMedicationRequest
    from fhir.resources.observation import Observation as FHIRObservation
    from fhir.resources.bundle import Bundle as FHIRBundle
    from fhir.resources.bundle import BundleEntry as FHIRBundleEntry
    from fhir.resources.bundle import BundleEntryRequest as FHIRBundleEntryRequest
    from fhir.resources.operationoutcome import OperationOutcome as FHIROperationOutcome
    from fhir.resources.humanname import HumanName as FHIRHumanName
    from fhir.resources.contactpoint import ContactPoint as FHIRContactPoint
    from fhir.resources.identifier import Identifier as FHIRIdentifier
    from fhir.resources.codeableconcept import CodeableConcept as FHIRCodeableConcept
    from fhir.resources.coding import Coding as FHIRCoding
    from fhir.resources.timing import Timing as FHIRTiming
    from fhir.resources.timing import TimingRepeat as FHIRTimingRepeat
    from fhir.resources.quantity import Quantity as FHIRQuantity
    from fhir.resources.duration import Duration as FHIRDuration
    from fhir.resources.reference import Reference as FHIRReference
    from fhir.resources.annotation import Annotation as FHIRAnnotation
    from fhir.resources.dosage import Dosage as FHIRDosage
    from fhir.resources.meta import Meta as FHIRMeta
    FHIR_RESOURCES_AVAILABLE = True
except ImportError:
    FHIR_RESOURCES_AVAILABLE = False
    import warnings
    warnings.warn(
        "fhir.resources library not installed. FHIR validation will be disabled. "
        "Install with: pip install fhir.resources>=8.0.0",
        ImportWarning
    )

    class _DummyFHIRModel:
        @classmethod
        def model_validate(cls, data): pass
        @classmethod
        def model_validate_json(cls, data): pass
        def model_dump(self): return {}
        def model_dump_json(self): return "{}"
    FHIRPatient = FHIRMedicationRequest = FHIRObservation = FHIRBundle = _DummyFHIRModel

from pydantic import ValidationError

logger = logging.getLogger("FHIRUtils")


# ═════════════════════════════════════════════════════════════════════════════
# VALIDATION RESULT
# ═════════════════════════════════════════════════════════════════════════════

class ValidationSeverity(str, Enum):
    """FHIR validation severity levels per HL7 spec."""
    FATAL = "fatal"
    ERROR = "error"
    WARNING = "warning"
    INFORMATION = "information"


class FHIRValidationResult:
    """
    Structured result object for FHIR resource validation.
    Provides detailed diagnostics for debugging EHR integration failures.
    """
    def __init__(self, is_valid: bool, severity: ValidationSeverity,
                 resource_type: str, issues: List[Dict[str, Any]] = None):
        self.is_valid = is_valid
        self.severity = severity
        self.resource_type = resource_type
        self.issues = issues or []
        self.validated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "is_valid": self.is_valid,
            "severity": self.severity.value,
            "resource_type": self.resource_type,
            "validated_at": self.validated_at,
            "issue_count": len(self.issues),
            "issues": self.issues
        }

    def __bool__(self):
        return self.is_valid

    def __repr__(self):
        status = "✓ VALID" if self.is_valid else f"✗ {self.severity.value.upper()}"
        return f"FHIRValidationResult({status} | {self.resource_type} | {len(self.issues)} issues)"


# ═════════════════════════════════════════════════════════════════════════════
# FHIR VALIDATOR
# ═════════════════════════════════════════════════════════════════════════════

class FHIRValidator:
    """
    Production-grade FHIR R4B resource validator using fhir.resources (Pydantic V2).
    Validates resources against the official HL7 FHIR specification before pushing to EHR.
    """

    RESOURCE_MODEL_MAP: Dict[str, Any] = {
        "Patient": FHIRPatient,
        "MedicationRequest": FHIRMedicationRequest,
        "Observation": FHIRObservation,
        "Bundle": FHIRBundle,
    }

    @classmethod
    def is_available(cls) -> bool:
        return FHIR_RESOURCES_AVAILABLE

    @classmethod
    def validate_resource(
        cls,
        resource: Dict[str, Any],
        resource_type: Optional[str] = None,
        strict_mode: bool = True
    ) -> FHIRValidationResult:
        """
        Validates a FHIR resource dictionary against the official HL7 FHIR R4B schema.

        Args:
            resource: The FHIR resource as a Python dictionary.
            resource_type: Optional explicit resource type.
            strict_mode: If True, warnings are treated as errors for maximum compliance.

        Returns:
            FHIRValidationResult with detailed diagnostics.
        """
        if not FHIR_RESOURCES_AVAILABLE:
            logger.warning("FHIR validation skipped: fhir.resources library not installed.")
            return FHIRValidationResult(
                is_valid=True,
                severity=ValidationSeverity.INFORMATION,
                resource_type=resource_type or "Unknown",
                issues=[{
                    "severity": "information",
                    "code": "validation-disabled",
                    "diagnostics": "fhir.resources library not installed. Validation skipped."
                }]
            )

        # Step 1: Detect resource type
        detected_type = resource_type or resource.get("resourceType")
        if not detected_type:
            return FHIRValidationResult(
                is_valid=False,
                severity=ValidationSeverity.FATAL,
                resource_type="Unknown",
                issues=[{
                    "severity": "fatal",
                    "code": "structure",
                    "diagnostics": "Resource is missing required 'resourceType' field."
                }]
            )

        # Step 2: Map to model class
        model_class = cls.RESOURCE_MODEL_MAP.get(detected_type)
        if not model_class:
            return FHIRValidationResult(
                is_valid=False,
                severity=ValidationSeverity.ERROR,
                resource_type=detected_type,
                issues=[{
                    "severity": "error",
                    "code": "not-supported",
                    "diagnostics": f"Resource type '{detected_type}' is not supported. "
                                   f"Supported: {list(cls.RESOURCE_MODEL_MAP.keys())}"
                }]
            )

        # Step 3: Run Pydantic V2 validation
        issues = []
        is_valid = True
        max_severity = ValidationSeverity.INFORMATION

        try:
            validated_model = model_class.model_validate(resource)
            semantic_issues = cls._run_semantic_checks(validated_model, detected_type)
            issues.extend(semantic_issues)

            for issue in semantic_issues:
                if issue.get("severity") in ("fatal", "error"):
                    is_valid = False
                    max_severity = ValidationSeverity.ERROR
                elif issue.get("severity") == "warning" and strict_mode:
                    is_valid = False
                    max_severity = ValidationSeverity.WARNING

            logger.info(f"FHIR Validation passed for {detected_type}")

        except ValidationError as ve:
            is_valid = False
            max_severity = ValidationSeverity.ERROR

            for error in ve.errors():
                issue = {
                    "severity": "error",
                    "code": "invalid",
                    "diagnostics": error.get("msg", "Unknown validation error"),
                    "location": ".".join(str(loc) for loc in error.get("loc", [])),
                    "type": error.get("type", "unknown"),
                    "input": str(error.get("input", ""))[:200]
                }
                issues.append(issue)
                logger.error(f"FHIR Validation Error: {issue['diagnostics']} at {issue['location']}")

        except Exception as e:
            is_valid = False
            max_severity = ValidationSeverity.FATAL
            issues.append({
                "severity": "fatal",
                "code": "exception",
                "diagnostics": f"Unexpected validation exception: {str(e)}"
            })
            logger.error(f"FHIR Validation fatal error: {str(e)}")

        return FHIRValidationResult(
            is_valid=is_valid,
            severity=max_severity,
            resource_type=detected_type,
            issues=issues
        )

    @classmethod
    def validate_bundle(cls, bundle: Dict[str, Any], strict_mode: bool = True) -> FHIRValidationResult:
        """Validates a FHIR Bundle and all entries within it."""
        if bundle.get("resourceType") != "Bundle":
            return FHIRValidationResult(
                is_valid=False,
                severity=ValidationSeverity.FATAL,
                resource_type="Bundle",
                issues=[{"severity": "fatal", "code": "structure",
                        "diagnostics": "Resource is not a Bundle"}]
            )

        bundle_result = cls.validate_resource(bundle, "Bundle", strict_mode)
        if not bundle_result.is_valid:
            return bundle_result

        entries = bundle.get("entry", [])
        all_issues = list(bundle_result.issues)

        for idx, entry in enumerate(entries):
            entry_resource = entry.get("resource")
            if entry_resource:
                entry_type = entry_resource.get("resourceType", "Unknown")
                entry_result = cls.validate_resource(entry_resource, entry_type, strict_mode)
                if not entry_result.is_valid:
                    for issue in entry_result.issues:
                        issue["location"] = f"entry[{idx}].resource" + (f".{issue.get('location', '')}" if issue.get("location") else "")
                        all_issues.append(issue)

        has_errors = any(i.get("severity") in ("fatal", "error") for i in all_issues)
        has_warnings = any(i.get("severity") == "warning" for i in all_issues)

        return FHIRValidationResult(
            is_valid=not has_errors and not (has_warnings and strict_mode),
            severity=ValidationSeverity.ERROR if has_errors else (ValidationSeverity.WARNING if has_warnings else ValidationSeverity.INFORMATION),
            resource_type="Bundle",
            issues=all_issues
        )

    @classmethod
    def _run_semantic_checks(cls, model, resource_type: str) -> List[Dict[str, Any]]:
        """Additional semantic/business-logic checks beyond Pydantic structural validation."""
        issues = []

        if resource_type == "Patient":
            if not getattr(model, "name", None) or len(model.name) == 0:
                issues.append({
                    "severity": "warning",
                    "code": "required",
                    "diagnostics": "Patient resource has no name. Most EHRs require at least one name."
                })
            identifiers = getattr(model, "identifier", []) or []
            for ident in identifiers:
                system = getattr(ident, "system", "")
                value = getattr(ident, "value", "")
                if "abha" in str(system).lower():
                    if not re.match(r"^\d{2}-\d{4}-\d{4}-\d{4}$", str(value)):
                        issues.append({
                            "severity": "warning",
                            "code": "value",
                            "diagnostics": f"ABHA ID '{value}' does not match format XX-XXXX-XXXX-XXXX."
                        })

        elif resource_type == "MedicationRequest":
            subject = getattr(model, "subject", None)
            if not subject or not getattr(subject, "reference", None):
                issues.append({
                    "severity": "error",
                    "code": "required",
                    "diagnostics": "MedicationRequest is missing required 'subject' reference to a Patient."
                })
            valid_statuses = {"draft", "active", "on-hold", "revoked", "completed", "entered-in-error", "unknown"}
            status = getattr(model, "status", None)
            if status and status not in valid_statuses:
                issues.append({
                    "severity": "error",
                    "code": "code-invalid",
                    "diagnostics": f"MedicationRequest.status '{status}' is not a valid FHIR status code."
                })

        elif resource_type == "Observation":
            code = getattr(model, "code", None)
            if not code:
                issues.append({
                    "severity": "error",
                    "code": "required",
                    "diagnostics": "Observation is missing required 'code' element."
                })

        return issues


# ═════════════════════════════════════════════════════════════════════════════
# FHIR MAPPER
# ═════════════════════════════════════════════════════════════════════════════

class FHIRMapper:
    """
    Utility class to map structured clinical note data to official HL7 FHIR R4B JSON resources.
    Built-in schema validation before resource generation.
    """

    VALID_GENDERS = {"male", "female", "other", "unknown"}
    VALID_TIMING_CODES = {"QD", "BID", "TID", "QID", "PRN", "QOD", "QWK", "QMO"}

    @staticmethod
    def create_patient_resource(
        name: str,
        gender: str,
        birth_date: Optional[str] = None,
        phone: Optional[str] = None,
        abha_id: Optional[str] = None,
        aadhaar_hash: Optional[str] = None,
        validate: bool = True
    ) -> Tuple[Dict[str, Any], Optional[FHIRValidationResult]]:
        """Generates a standard FHIR R4B Patient Resource with optional validation."""
        gender_lower = gender.lower().strip() if gender else ""
        if gender_lower in ("f", "female", "fem"):
            fhir_gender = "female"
        elif gender_lower in ("m", "male", "mal"):
            fhir_gender = "male"
        elif gender_lower in ("o", "other", "oth"):
            fhir_gender = "other"
        else:
            fhir_gender = "unknown"

        name_hash = hashlib.md5(name.encode()).hexdigest()[:8]
        patient_id = f"pat-{int(time.time())}-{name_hash}"

        resource = {
            "resourceType": "Patient",
            "id": patient_id,
            "meta": {
                "versionId": "1",
                "lastUpdated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "profile": ["http://hl7.org/fhir/StructureDefinition/Patient"]
            },
            "active": True,
            "name": [
                {
                    "use": "official",
                    "text": name,
                    "family": name.split()[-1] if len(name.split()) > 1 else "",
                    "given": name.split()[:-1] if len(name.split()) > 1 else [name]
                }
            ],
            "gender": fhir_gender
        }

        if birth_date:
            if re.match(r"^\d{4}-\d{2}-\d{2}$", birth_date):
                resource["birthDate"] = birth_date
            else:
                logger.warning(f"Invalid birth_date format '{birth_date}'. Expected YYYY-MM-DD. Skipping.")

        identifiers = []
        if abha_id:
            identifiers.append({
                "system": "https://ndhm.gov.in/abha-id",
                "value": abha_id,
                "use": "official",
                "type": {
                    "coding": [{
                        "system": "http://terminology.hl7.org/CodeSystem/v2-0203",
                        "code": "MR",
                        "display": "Medical record number"
                    }],
                    "text": "ABHA ID"
                }
            })
        if aadhaar_hash:
            identifiers.append({
                "system": "https://uidai.gov.in/aadhaar",
                "value": aadhaar_hash,
                "use": "secondary",
                "type": {
                    "coding": [{
                        "system": "http://terminology.hl7.org/CodeSystem/v2-0203",
                        "code": "NI",
                        "display": "National unique individual identifier"
                    }],
                    "text": "Aadhaar Hash"
                }
            })

        if identifiers:
            resource["identifier"] = identifiers

        if phone:
            resource["telecom"] = [
                {
                    "system": "phone",
                    "value": phone,
                    "use": "mobile",
                    "rank": 1
                }
            ]

        validation_result = None
        if validate:
            validation_result = FHIRValidator.validate_resource(resource, "Patient")
            if not validation_result.is_valid:
                logger.error(f"Generated Patient resource failed validation: {validation_result.issues}")

        return resource, validation_result

    @staticmethod
    def create_medication_request_resource(
        patient_ref: str,
        medication_name: str,
        dosage_text: str,
        frequency_code: str,
        duration_days: int,
        practitioner_name: Optional[str] = None,
        validate: bool = True
    ) -> Tuple[Dict[str, Any], Optional[FHIRValidationResult]]:
        """Generates a standard FHIR R4B MedicationRequest Resource with optional validation."""
        req_id = f"medreq-{int(time.time())}"

        timing_map = {
            "QD": {"frequency": 1, "period": 1, "periodUnit": "d"},
            "BID": {"frequency": 2, "period": 1, "periodUnit": "d"},
            "TID": {"frequency": 3, "period": 1, "periodUnit": "d"},
            "QID": {"frequency": 4, "period": 1, "periodUnit": "d"},
            "PRN": {"frequency": 1, "period": 1, "periodUnit": "d"},
            "QOD": {"frequency": 1, "period": 2, "periodUnit": "d"},
            "QWK": {"frequency": 1, "period": 1, "periodUnit": "wk"},
            "QMO": {"frequency": 1, "period": 1, "periodUnit": "mo"},
        }

        freq_upper = frequency_code.upper()
        if freq_upper not in FHIRMapper.VALID_TIMING_CODES:
            logger.warning(f"Unknown frequency code '{frequency_code}'. Defaulting to QD.")

        timing_code = timing_map.get(freq_upper, {"frequency": 1, "period": 1, "periodUnit": "d"})

        resource = {
            "resourceType": "MedicationRequest",
            "id": req_id,
            "meta": {
                "versionId": "1",
                "lastUpdated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "profile": ["http://hl7.org/fhir/StructureDefinition/MedicationRequest"]
            },
            "status": "active",
            "intent": "order",
            "medicationCodeableConcept": {
                "text": medication_name,
                "coding": [
                    {
                        "system": ontology_mapper.map_clinical_term(medication_name)[0],
                        "code": ontology_mapper.map_clinical_term(medication_name)[1],
                        "display": ontology_mapper.map_clinical_term(medication_name)[2]
                    }
                ]
            },
            "subject": {
                "reference": f"Patient/{patient_ref}"
            },
            "authoredOn": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "dosageInstruction": [
                {
                    "text": dosage_text,
                    "timing": {
                        "repeat": {
                            "frequency": timing_code["frequency"],
                            "period": timing_code["period"],
                            "periodUnit": timing_code["periodUnit"]
                        }
                    }
                }
            ],
            "dispenseRequest": {
                "expectedSupplyDuration": {
                    "value": duration_days,
                    "unit": "days",
                    "system": "http://unitsofmeasure.org",
                    "code": "d"
                },
                "numberOfRepeatsAllowed": 0
            }
        }

        if practitioner_name:
            resource["requester"] = {
                "display": practitioner_name
            }

        validation_result = None
        if validate:
            validation_result = FHIRValidator.validate_resource(resource, "MedicationRequest")
            if not validation_result.is_valid:
                logger.error(f"Generated MedicationRequest failed validation: {validation_result.issues}")

        return resource, validation_result

    @staticmethod
    def create_observation_resource(
        patient_ref: str,
        observation_type: str,
        value_text: str,
        coding_display: Optional[str] = None,
        validate: bool = True
    ) -> Tuple[Dict[str, Any], Optional[FHIRValidationResult]]:
        """Generates a standard FHIR R4B Observation Resource with optional validation."""
        obs_id = f"obs-{int(time.time())}"

        code_system = "http://snomed.info/sct"
        code_val = "118228005"
        display = coding_display or observation_type
        category_code = "vital-signs"
        category_display = "Vital Signs"

        if observation_type == "blood-pressure":
            code_system = "http://loinc.org"
            code_val = "85354-9"
            display = "Blood pressure panel with all daily measurements"
        elif observation_type == "heart-rate":
            code_system = "http://loinc.org"
            code_val = "8867-4"
            display = "Heart rate"
        elif observation_type == "symptom":
            code_system = "http://snomed.info/sct"
            code_val = "418799008"
            display = "Finding of symptom"
            category_code = "clinical-finding"
            category_display = "Clinical Finding"
        elif observation_type == "temperature":
            code_system = "http://loinc.org"
            code_val = "8310-5"
            display = "Body temperature"
        elif observation_type == "respiratory-rate":
            code_system = "http://loinc.org"
            code_val = "9279-1"
            display = "Respiratory rate"
        elif observation_type == "oxygen-saturation":
            code_system = "http://loinc.org"
            code_val = "2708-6"
            display = "Oxygen saturation in Arterial blood"
        else:
            # Fallback to general ontology mapper for arbitrary observations (e.g., specific diseases/symptoms)
            mapped_system, mapped_code, mapped_display = ontology_mapper.map_clinical_term(observation_type)
            code_system = mapped_system
            code_val = mapped_code
            display = coding_display or mapped_display

        resource = {
            "resourceType": "Observation",
            "id": obs_id,
            "meta": {
                "versionId": "1",
                "lastUpdated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "profile": ["http://hl7.org/fhir/StructureDefinition/Observation"]
            },
            "status": "final",
            "category": [
                {
                    "coding": [
                        {
                            "system": "http://terminology.hl7.org/CodeSystem/observation-category",
                            "code": category_code,
                            "display": category_display
                        }
                    ],
                    "text": category_display
                }
            ],
            "code": {
                "coding": [
                    {
                        "system": code_system,
                        "code": code_val,
                        "display": display
                    }
                ],
                "text": observation_type
            },
            "subject": {
                "reference": f"Patient/{patient_ref}"
            },
            "effectiveDateTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "valueString": value_text
        }

        validation_result = None
        if validate:
            validation_result = FHIRValidator.validate_resource(resource, "Observation")
            if not validation_result.is_valid:
                logger.error(f"Generated Observation failed validation: {validation_result.issues}")

        return resource, validation_result

    @staticmethod
    def create_transaction_bundle(
        resources: List[Dict[str, Any]],
        bundle_type: str = "transaction"
    ) -> Tuple[Dict[str, Any], Optional[FHIRValidationResult]]:
        """
        Creates a FHIR Bundle (transaction type) from a list of resources.
        RECOMMENDED for atomic multi-resource pushes to EHR.
        """
        bundle_id = f"bundle-{int(time.time())}"

        entries = []
        for resource in resources:
            resource_type = resource.get("resourceType", "Unknown")
            entry = {
                "fullUrl": f"urn:uuid:{resource.get('id', 'unknown')}",
                "resource": resource,
                "request": {
                    "method": "POST",
                    "url": resource_type
                }
            }
            entries.append(entry)

        bundle = {
            "resourceType": "Bundle",
            "id": bundle_id,
            "meta": {
                "versionId": "1",
                "lastUpdated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            },
            "type": bundle_type,
            "entry": entries
        }

        validation_result = FHIRValidator.validate_bundle(bundle, strict_mode=True)
        if not validation_result.is_valid:
            logger.error(f"Generated Bundle failed validation: {validation_result.issues}")

        return bundle, validation_result


# ═════════════════════════════════════════════════════════════════════════════
# EHR OAUTH MANAGER
# ═════════════════════════════════════════════════════════════════════════════

class EHROAuthManager:
    """Manages OAuth 2.0 Client Credentials flow for hospital EHR authentication."""

    def __init__(
        self,
        token_url: Optional[str] = None,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None
    ):
        self.token_url = token_url
        self.client_id = client_id
        self.client_secret = client_secret
        self._cached_token: Optional[str] = None
        self._token_expiry_time: float = 0.0

    def get_access_token(self) -> Optional[str]:
        """Retrieves cached token or fetches new OAuth token if expired."""
        if not self.token_url or not self.client_id:
            logger.info("EHR Auth: No credentials configured. Running in open-access mode.")
            return None

        now = time.time()
        if self._cached_token and now < self._token_expiry_time - 60:
            return self._cached_token

        logger.info("EHR Auth: Fetching new OAuth token...")
        try:
            payload = {
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret
            }
            response = requests.post(self.token_url, data=payload, timeout=10)

            if response.status_code == 200:
                res_data = response.json()
                self._cached_token = res_data.get("access_token")
                expires_in = int(res_data.get("expires_in", 3600))
                self._token_expiry_time = time.time() + expires_in
                logger.info("EHR Auth: Token cached successfully.")
                return self._cached_token
            else:
                logger.error(f"EHR Auth Failed (HTTP {response.status_code}): {response.text}")
                return None
        except Exception as e:
            logger.error(f"EHR Auth Error: {str(e)}")
            return None


# ═════════════════════════════════════════════════════════════════════════════
# EHR PUSH FUNCTIONS
# ═════════════════════════════════════════════════════════════════════════════

def push_to_ehr_server(
    resource: Dict[str, Any],
    fhir_base_url: str,
    oauth_manager: Optional[EHROAuthManager] = None,
    validate_before_push: bool = True
) -> Optional[str]:
    """
    Submits a FHIR R4 resource to a FHIR-compliant endpoint.
    Includes pre-flight validation to catch errors before network transmission.
    """
    resource_type = resource.get("resourceType")
    if not resource_type:
        logger.error("Invalid FHIR resource: Missing resourceType.")
        return None

    # Pre-flight validation
    if validate_before_push and FHIRValidator.is_available():
        validation = FHIRValidator.validate_resource(resource, resource_type)
        if not validation.is_valid:
            logger.error(
                f"Pre-flight validation FAILED for {resource_type}. "
                f"Aborting push. Issues: {validation.issues}"
            )
            return None
        logger.info(f"Pre-flight validation PASSED for {resource_type}.")

    url = f"{fhir_base_url.rstrip('/')}/{resource_type}"
    headers = {
        "Content-Type": "application/fhir+json; charset=UTF-8",
        "Accept": "application/fhir+json"
    }

    if oauth_manager:
        access_token = oauth_manager.get_access_token()
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
            logger.info("Request authenticated with OAuth Bearer Token.")

    try:
        logger.info(f"Submitting {resource_type} to EHR gateway: {url}")
        response = requests.post(url, json=resource, headers=headers, timeout=10)

        if response.status_code in (200, 201):
            res_data = response.json()
            created_id = res_data.get("id")
            logger.info(f"FHIR Sync Successful. Created ID: {created_id}")
            return created_id
        elif response.status_code == 422:
            logger.error(
                f"FHIR Sync Failed (HTTP 422 - Unprocessable Entity). "
                f"EHR rejected the resource. Response: {response.text[:500]}"
            )
            return None
        else:
            logger.error(f"EHR Sync Failed (HTTP {response.status_code}): {response.text[:500]}")
            return None
    except requests.exceptions.Timeout:
        logger.error(f"FHIR Sync Timeout: EHR server at {url} did not respond within 10s.")
        return None
    except requests.exceptions.ConnectionError:
        logger.error(f"FHIR Sync Connection Error: Could not connect to EHR server at {url}.")
        return None
    except Exception as e:
        logger.error(f"Network error during FHIR Sync: {str(e)}")
        return None


def push_bundle_to_ehr_server(
    bundle: Dict[str, Any],
    fhir_base_url: str,
    oauth_manager: Optional[EHROAuthManager] = None,
    validate_before_push: bool = True
) -> Optional[Dict[str, Any]]:
    """
    Submits a FHIR Bundle (transaction) to a FHIR-compliant endpoint atomically.
    RECOMMENDED over individual resource pushes.
    """
    if bundle.get("resourceType") != "Bundle":
        logger.error("Invalid resource: Expected Bundle resourceType.")
        return None

    if validate_before_push and FHIRValidator.is_available():
        validation = FHIRValidator.validate_bundle(bundle)
        if not validation.is_valid:
            logger.error("Bundle pre-flight validation FAILED. Aborting push.")
            return None
        logger.info("Bundle pre-flight validation PASSED.")

    url = f"{fhir_base_url.rstrip('/')}"
    headers = {
        "Content-Type": "application/fhir+json; charset=UTF-8",
        "Accept": "application/fhir+json"
    }

    if oauth_manager:
        access_token = oauth_manager.get_access_token()
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"

    try:
        logger.info(f"Submitting Bundle to EHR gateway: {url}")
        response = requests.post(url, json=bundle, headers=headers, timeout=30)

        if response.status_code in (200, 201):
            res_data = response.json()
            logger.info(f"Bundle Sync Successful. Response type: {res_data.get('type')}")
            return {
                "bundle_id": res_data.get("id"),
                "status": res_data.get("type"),
                "entry_results": res_data.get("entry", []),
                "response": res_data
            }
        else:
            logger.error(f"Bundle Sync Failed (HTTP {response.status_code}): {response.text[:1000]}")
            return None
    except Exception as e:
        logger.error(f"Bundle sync error: {str(e)}")
        return None


def create_session_fhir_bundle(session: Any) -> Dict[str, Any]:
    """
    Creates a FHIR Bundle from a ConsultationSession's clinical extraction.
    """
    ext = session.extraction
    if not ext:
        return FHIRMapper.create_transaction_bundle([])[0]

    pat_info = ext.patient_information or {}

    # 1. Create Patient
    pat_name = pat_info.get("name", "Unknown Patient")
    pat_gender = pat_info.get("gender", "unknown")
    pat_dob = pat_info.get("birth_date") or pat_info.get("dob")
    pat_phone = pat_info.get("phone")
    pat_abha = pat_info.get("abha_id") or pat_info.get("abha")
    pat_aadhaar = pat_info.get("aadhaar_hash") or pat_info.get("aadhaar")

    patient, _ = FHIRMapper.create_patient_resource(
        name=pat_name,
        gender=pat_gender,
        birth_date=pat_dob,
        phone=pat_phone,
        abha_id=pat_abha,
        aadhaar_hash=pat_aadhaar,
        validate=False
    )
    patient_ref = patient["id"]
    resources = [patient]

    # 2. Create Vitals/Observations
    vitals = ext.vitals or {}
    for key, val in vitals.items():
        obs, _ = FHIRMapper.create_observation_resource(
            patient_ref=patient_ref,
            observation_type=key,
            value_text=str(val),
            validate=False
        )
        resources.append(obs)

    # 3. Create MedicationRequests
    meds = ext.medications_discussed or []
    for med in meds:
        duration_str = med.duration or "5"
        duration_days = 5
        try:
            nums = re.findall(r'\d+', duration_str)
            if nums:
                val = int(nums[0])
                if "week" in duration_str.lower():
                    duration_days = val * 7
                elif "month" in duration_str.lower():
                    duration_days = val * 30
                else:
                    duration_days = val
        except Exception:
            pass

        med_req, _ = FHIRMapper.create_medication_request_resource(
            patient_ref=patient_ref,
            medication_name=med.name,
            dosage_text=med.dose or "As directed",
            frequency_code=med.frequency or "QD",
            duration_days=duration_days,
            practitioner_name=session.practitioner_id,
            validate=False
        )
        resources.append(med_req)

    bundle, _ = FHIRMapper.create_transaction_bundle(resources)
    return bundle

