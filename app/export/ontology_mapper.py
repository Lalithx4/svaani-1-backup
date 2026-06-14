import logging
from typing import Dict, Tuple, Optional

logger = logging.getLogger("OntologyMapper")

class OntologyMapper:
    """
    Offline Mock Engine for Medical Ontology Mapping (SNOMED-CT / ICD-10).
    In a real production environment, this would call a terminology server API like Snowstorm.
    """
    def __init__(self):
        # A mock dictionary of common terms mapped to standard SNOMED-CT codes
        # Format: "term_lowercase": ("Standard Display Name", "SNOMED_CODE")
        self.snomed_dict: Dict[str, Tuple[str, str]] = {
            "type 2 dm": ("Type 2 diabetes mellitus", "44054006"),
            "diabetes": ("Diabetes mellitus", "73211009"),
            "hypertension": ("Essential hypertension", "59621000"),
            "high bp": ("Essential hypertension", "59621000"),
            "asthma": ("Asthma", "195967001"),
            "covid": ("COVID-19", "840539006"),
            "tuberculosis": ("Tuberculosis", "56717001"),
            
            # Medications
            "paracetamol": ("Paracetamol", "387517004"),
            "metformin": ("Metformin", "372567009"),
            "amoxicillin": ("Amoxicillin", "372687004"),
            "atorvastatin": ("Atorvastatin", "386876001"),
            
            # Symptoms
            "headache": ("Headache", "25064002"),
            "fever": ("Fever", "386661006"),
            "cough": ("Cough", "49727002")
        }
        logger.info("OntologyMapper initialized with mock SNOMED-CT dictionary.")

    def map_clinical_term(self, raw_term: str) -> Tuple[str, str, str]:
        """
        Takes a raw string from a doctor's transcript and returns the standardized coding.
        Returns: (system_url, code, display_name)
        """
        clean_term = raw_term.lower().strip()
        
        if clean_term in self.snomed_dict:
            display, code = self.snomed_dict[clean_term]
            return ("http://snomed.info/sct", code, display)
            
        # Fallback if not in our mock dictionary
        # We return it as a free-text SNOMED concept or generic clinical finding
        logger.warning(f"Term '{raw_term}' not found in mock ontology. Using raw value.")
        return ("http://snomed.info/sct", "UNK", raw_term)

# Global singleton
ontology_mapper = OntologyMapper()
