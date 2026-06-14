import re
import json
import os
import logging
from typing import List, Dict, Any, Set, Optional, Tuple, Callable
from dataclasses import dataclass, asdict
from enum import Enum
from pathlib import Path

logger = logging.getLogger("IndianNERScanner")


# ═════════════════════════════════════════════════════════════════════════════
# ENTITY TYPES
# ═════════════════════════════════════════════════════════════════════════════

class EntityType(str, Enum):
    """Standardized entity types for Indian healthcare PHI."""
    PERSON = "PERSON"
    LOCATION = "LOCATION"
    ORGANIZATION = "ORGANIZATION"
    PHONE = "PHONE"
    EMAIL = "EMAIL"
    AADHAAR = "AADHAAR"
    ABHA = "ABHA"
    PAN = "PAN"
    PINCODE = "PINCODE"
    MRN = "MRN"
    UHID = "UHID"
    DATE = "DATE"
    URL = "URL"
    IP_ADDRESS = "IP_ADDRESS"
    VEHICLE = "VEHICLE"
    BANK_ACCOUNT = "BANK_ACCOUNT"
    CREDIT_CARD = "CREDIT_CARD"
    PASSPORT = "PASSPORT"
    DRIVING_LICENSE = "DRIVING_LICENSE"
    VOTER_ID = "VOTER_ID"
    RATION_CARD = "RATION_CARD"
    GSTIN = "GSTIN"
    TAN = "TAN"
    IFSC = "IFSC"
    UPI = "UPI"


# ═════════════════════════════════════════════════════════════════════════════
# ENTITY RESULT
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class Entity:
    """A detected PHI entity with full provenance."""
    start: int
    end: int
    label: EntityType
    text: str
    confidence: float = 1.0
    detection_method: str = "rule"  # rule, dictionary, regex, ml, hybrid
    metadata: Dict[str, Any] = None
    
    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "label": self.label.value,
            "text": self.text,
            "confidence": self.confidence,
            "detection_method": self.detection_method,
            "metadata": self.metadata
        }
    
    def overlaps_with(self, other: 'Entity') -> bool:
        """Check if this entity overlaps with another."""
        return not (self.end <= other.start or self.start >= other.end)
    
    def contains(self, other: 'Entity') -> bool:
        """Check if this entity fully contains another."""
        return self.start <= other.start and self.end >= other.end
    
    @property
    def span_length(self) -> int:
        return self.end - self.start


# ═════════════════════════════════════════════════════════════════════════════
# CONTEXT VALIDATOR
# ═════════════════════════════════════════════════════════════════════════════

class ContextValidator:
    """
    Validates entity detections using surrounding context to reduce false positives.
    Uses n-gram context windows and domain-specific heuristics.
    """
    
    # Context words that strongly indicate a name (boost confidence)
    NAME_INDICATORS = {
        "named", "called", "name", "patient", "mr", "mrs", "ms", "dr", "prof",
        "shri", "smt", "kumar", "son", "daughter", "father", "mother",
        "husband", "wife", "brother", "sister", "uncle", "aunt"
    }
    
    # Context words that indicate NOT a name (reduce confidence)
    NAME_NEGATORS = {
        "company", "hospital", "clinic", "pharma", "medicine", "drug",
        "tablet", "capsule", "syrup", "injection", "surgery", "procedure"
    }
    
    # Address context boosters
    ADDRESS_INDICATORS = {
        "lives", "living", "address", "residence", "resident", "staying",
        "located", "near", "opposite", "beside", "behind", "in front of"
    }
    
    @classmethod
    def validate_name_context(cls, text: str, start: int, end: int) -> float:
        """Returns confidence score (0.0-1.0) based on surrounding context."""
        window_size = 30
        before = text[max(0, start - window_size):start].lower()
        after = text[end:min(len(text), end + window_size)].lower()
        
        score = 0.5  # Base confidence
        
        # Check for name indicators
        for indicator in cls.NAME_INDICATORS:
            if indicator in before or indicator in after:
                score += 0.3
                break
        
        # Check for negators
        for negator in cls.NAME_NEGATORS:
            if negator in before or negator in after:
                score -= 0.4
                break
        
        # Check for punctuation patterns (names rarely have numbers/special chars)
        entity_text = text[start:end]
        if any(c.isdigit() for c in entity_text):
            score -= 0.2
        
        return max(0.0, min(1.0, score))
    
    @classmethod
    def validate_address_context(cls, text: str, start: int, end: int) -> float:
        """Validate address context."""
        window_size = 40
        before = text[max(0, start - window_size):start].lower()
        
        score = 0.5
        for indicator in cls.ADDRESS_INDICATORS:
            if indicator in before:
                score += 0.3
                break
        
        return max(0.0, min(1.0, score))


# ═════════════════════════════════════════════════════════════════════════════
# CONFIGURATION
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class NERConfig:
    """Configuration for the Indian NER Scanner."""
    # Detection toggles
    detect_names: bool = True
    detect_addresses: bool = True
    detect_ids: bool = True
    detect_contacts: bool = True
    detect_financial: bool = False  # Off by default for healthcare focus
    detect_vehicles: bool = False
    
    # Confidence thresholds
    min_confidence: float = 0.3
    use_context_validation: bool = True
    
    # Dictionary paths
    custom_names_path: Optional[str] = None
    custom_surnames_path: Optional[str] = None
    custom_address_keywords_path: Optional[str] = None
    
    # Advanced features
    enable_verhoeff_aadhaar: bool = True
    enable_luhn_pan: bool = True
    enable_context_windows: bool = True
    context_window_size: int = 30
    
    # Output
    include_metadata: bool = True
    deduplication_strategy: str = "largest_span"  # largest_span, highest_confidence, first_seen


# ═════════════════════════════════════════════════════════════════════════════
# VERHOEFF CHECKSUM (Aadhaar)
# ═════════════════════════════════════════════════════════════════════════════

class VerhoeffChecksum:
    """Verhoeff algorithm for Aadhaar number validation."""
    
    D = [
        [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
        [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
        [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
        [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
        [4, 0, 1, 2, 3, 9, 5, 6, 7, 8],
        [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
        [6, 5, 9, 8, 7, 1, 0, 4, 3, 2],
        [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
        [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
        [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]
    ]
    
    P = [
        [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
        [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
        [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
        [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
        [9, 4, 5, 3, 1, 2, 6, 8, 7, 0],
        [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
        [2, 7, 9, 3, 8, 0, 6, 4, 1, 5],
        [7, 0, 4, 6, 9, 1, 3, 5, 2, 8]
    ]
    
    INV = [0, 4, 3, 2, 1, 5, 6, 7, 8, 9]
    
    @classmethod
    def validate(cls, number: str) -> bool:
        """Validate a number using Verhoeff checksum."""
        clean = re.sub(r'\D', '', number)
        if len(clean) != 12:
            return False
        c = 0
        for i, ch in enumerate(reversed(clean)):
            c = cls.D[c][cls.P[i % 8][int(ch)]]
        return c == 0


# ═════════════════════════════════════════════════════════════════════════════
# LUHN CHECKSUM (PAN, Credit Cards)
# ═════════════════════════════════════════════════════════════════════════════

class LuhnChecksum:
    """Luhn algorithm for PAN and credit card validation."""
    
    @classmethod
    def validate(cls, number: str) -> bool:
        """Validate using Luhn algorithm."""
        clean = re.sub(r'\D', '', number)
        if len(clean) < 10:
            return False
        
        digits = [int(d) for d in clean]
        odd_digits = digits[-1::-2]
        even_digits = digits[-2::-2]
        
        total = sum(odd_digits)
        for d in even_digits:
            d *= 2
            if d > 9:
                d -= 9
            total += d
        
        return total % 10 == 0


# ═════════════════════════════════════════════════════════════════════════════
# INDIAN NER SCANNER (ADVANCED)
# ═════════════════════════════════════════════════════════════════════════════

class IndianNERScanner:
    """
    Enterprise-grade Indian healthcare PHI scanner.
    
    Features:
    - Multi-method detection: regex, dictionary, context, checksum validation
    - Confidence scoring with context validation
    - Extensible dictionary system (JSON file loading)
    - Deduplication with multiple strategies
    - Comprehensive Indian ID format support
    - Metadata-rich output for audit trails
    """
    
    # ── Built-in Dictionaries ────────────────────────────────────────────────
    
    DEFAULT_FIRST_NAMES: Set[str] = {
        "rohan", "amit", "lalith", "priya", "ananya", "rajesh", "suresh", "vijay", "ajay",
        "rahul", "sanjay", "deepak", "sunil", "anil", "ram", "shyam", "vikram", "aditya",
        "arjun", "karan", "neha", "pooja", "sneha", "divya", "kiran", "jyoti", "sita",
        "gita", "harish", "manish", "alok", "abhishek", "sandeep", "pradeep", "tarun",
        "varun", "kartik", "kunal", "nihal", "anshul", "naman", "ishaan", "aarav", "vihaan",
        "aanya", "aaradhya", "aditi", "ahana", "akanksha", "amrita", "anamika", "anika",
        "anisha", "anita", "anjali", "ankita", "anu", "anupama", "aradhana", "archana",
        "arpita", "asha", "avani", "bhavana", "bhavna", "chandra", "chandrika", "deepa",
        "deepika", "devika", "disha", "eshita", "gargi", "gayatri", "geeta", "gitanjali",
        "hema", "indira", "indrani", "ishani", "jaya", "jyotsna", "kajal", "kalpana",
        "kamala", "kanchan", "kavita", "kirti", "komal", "lakshmi", "lata", "leela",
        "madhavi", "madhu", "madhuri", "mala", "malati", "mamta", "manju", "maya",
        "meena", "mina", "mitali", "mohini", "mona", "monika", "nandini", "nayana",
        "neelam", "nisha", "nupur", "padma", "pallavi", "parul", "poonam", "prachi",
        "pratibha", "preeti", "prerna", "priyanka", "puja", "pushpa", "radha", "rajni",
        "rani", "rashmi", "raveena", "reena", "rekha", "renu", "renuka", "reshma",
        "rima", "risha", "ritu", "roshni", "ruchi", "sakshi", "saloni", "sameera",
        "sangeeta", "sarita", "seema", "shabnam", "shalini", "shanta", "sharmila",
        "sheela", "shikha", "shilpa", "shobha", "simran", "smita", "sonal", "sonali",
        "sudha", "sujata", "sulochana", "suman", "sunanda", "sunita", "sushila",
        "swati", "tanya", "tara", "trisha", "tulsi", "uma", "urmila", "usha",
        "vandana", "vanita", "varsha", "vasundhara", "veena", "vidya", "vijaya",
        "vimala", "yashoda", "yasmin", "zeba", "zoya"
    }
    
    DEFAULT_SURNAMES: Set[str] = {
        "sharma", "verma", "kumar", "singh", "patel", "joshi", "gupta", "mehra", "sen",
        "das", "chatterjee", "banerjee", "mukherjee", "bose", "roy", "reddy", "rao",
        "naidu", "shetty", "hegde", "iyer", "iyengar", "pillai", "menon", "nair", "chawla",
        "kapoor", "khanna", "malhotra", "johar", "patil", "deshmukh", "kulkarni",
        "trivedi", "dwivedi", "chaubey", "pandey", "mishra", "shukla", "tiwari", "dubey",
        "yadav", "choudhary", "prasad", "lal", "shah", "mehta", "dave", "naik", "gowda",
        "agarwal", "aggarwal", "ahluwalia", "anand", "arora", "awasthi", "bajaj", "bakshi",
        "bansal", "barua", "basak", "basu", "bath", "batra", "bhagat", "bhardwaj",
        "bhargava", "bhat", "bhatia", "bhatt", "bhattacharya", "bhoi", "biswas",
        "chakraborty", "chandra", "chauhan", "chopra", "dani", "dayal", "de", "desai",
        "dev", "dhawan", "dixit", "dutta", "gandhi", "ganguly", "garg", "gehlot",
        "ghosh", "goel", "gokhale", "goswami", "grover", "gulati", "guha", "haldar",
        "hegde", "hussain", "iyer", "jain", "jha", "kadam", "kakkar", "kalita",
        "kamble", "kanungo", "kashyap", "kaur", "khurana", "kolhe", "konda", "kotian",
        "krishnan", "kulkarni", "lakra", "mahajan", "maheshwari", "majumdar", "mallick",
        "mandal", "mathur", "meena", "mhatre", "minz", "mohanty", "mondal", "more",
        "mukhopadhyay", "murthy", "nag", "nanda", "narang", "nath", "nayak", "negi",
        "orao", "padhi", "pal", "panda", "pandey", "panigrahi", "pareek", "parihar",
        "parmar", "parveen", "paswan", "pathak", "pawar", "phukan", "pradhan", "prakash",
        "punia", "raghav", "raghavan", "rai", "raj", "raja", "rajput", "raman",
        "rana", "ranganathan", "rangarajan", "rath", "rathod", "rathore", "rawat",
        "reddy", "saha", "sahni", "sahu", "saini", "samal", "samantray", "sangma",
        "sankar", "santosh", "sanyal", "saran", "sardar", "sarkar", "sarma", "satpathy",
        "sawant", "sehgal", "seth", "sethi", "shankar", "sheikh", "shetty", "shrivastava",
        "simha", "sinha", "solanki", "soni", "soren", "srivastava", "subramanian",
        "sundaram", "swain", "tak", "talukdar", "tamang", "tandon", "teli", "thakur",
        "thapa", "tiwari", "tomar", "tripathi", "trivedi", "upadhyay", "upadhya",
        "vaidya", "varma", "vasudev", "venkatesh", "venkatraman", "vishwakarma", "wadhwa",
        "walia", "yadav", "zachariah"
    }
    
    DEFAULT_ADDRESS_KEYWORDS: Set[str] = {
        "gali", "marg", "path", "nagar", "puram", "colony", "enclave", "vihar",
        "sector", "phase", "plot", "flat", "floor", "building", "bazar", "bazaar",
        "road", "street", "cantt", "cantonment", "district", "taluk", "tehsil",
        "mohalla", "basti", "chowk", "chauraha", "tola", "ward", "circle",
        "layout", "extension", "township", "society", "complex", "apartment",
        "village", "gram", "panchayat", "block", "division", "zone", "area",
        "locality", "region", "suburb", "cross", "main", "junction", "square",
        "station", "depot", "terminus", "stand", "market", "mandi"
    }
    
    NAME_PREFIXES: Set[str] = {
        "dr", "mr", "mrs", "ms", "shri", "smt", "prof", "km", "kumari",
        "master", "babu", "babaji", "swami", "sant", "guru", "pandit"
    }
    
    # ── Regex Patterns ───────────────────────────────────────────────────────
    
    PATTERNS = {
        EntityType.AADHAAR: re.compile(r'\b\d{4}\s?\d{4}\s?\d{4}\b'),
        EntityType.ABHA: re.compile(r'\b\d{2}-\d{4}-\d{4}-\d{4}\b'),
        EntityType.PAN: re.compile(r'\b[A-Z]{5}\d{4}[A-Z]\b'),
        EntityType.PINCODE: re.compile(r'\b[1-9][0-9]{5}\b'),
        EntityType.PHONE: re.compile(
            r'\b(?:\+?91[\-\s]?)?[6-9]\d{9}\b|'
            r'\b(?:\+\d{1,2}\s)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b'
        ),
        EntityType.EMAIL: re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,7}\b'),
        EntityType.URL: re.compile(r'\bhttps?://[^\s/$.?#].[^\s]*\b'),
        EntityType.IP_ADDRESS: re.compile(r'\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b'),
        EntityType.MRN: re.compile(r'\b(?:MRN|HOSP|PAT|OPD|IPD|ER)[\-\s/]?\d{4,8}\b', re.IGNORECASE),
        EntityType.UHID: re.compile(r'\b(?:UHID|UID|HOSPITAL)[\-\s#]?\d{6,12}\b', re.IGNORECASE),
        EntityType.VEHICLE: re.compile(
            r'\b[A-Z]{2}\s?\d{1,2}\s?[A-Z]{1,2}\s?\d{4}\b|'  # Old format
            r'\b[A-Z]{2}\d{2}[A-Z]{2}\d{4}\b'  # New format
        ),
        EntityType.BANK_ACCOUNT: re.compile(r'\b\d{9,18}\b'),  # Generic, validated with context
        EntityType.CREDIT_CARD: re.compile(r'\b(?:\d{4}[-\s]?){3}\d{4}\b'),
        EntityType.PASSPORT: re.compile(r'\b[A-Z]{1,2}\d{7}\b'),
        EntityType.DRIVING_LICENSE: re.compile(
            r'\b[A-Z]{2}\d{2}\s?\d{11}\b|'  # Most states
            r'\b[A-Z]{2}-\d{2}-\d{4}-\d{7}\b'  # Some states
        ),
        EntityType.VOTER_ID: re.compile(r'\b[A-Z]{3}\d{7}\b'),
        EntityType.RATION_CARD: re.compile(r'\b\d{2}\s?\d{4}\s?\d{4}\s?\d{4}\b'),
        EntityType.GSTIN: re.compile(r'\b\d{2}[A-Z]{5}\d{4}[A-Z]{1}[A-Z\d]{1}[Z]{1}[A-Z\d]{1}\b'),
        EntityType.TAN: re.compile(r'\b[A-Z]{4}\d{5}[A-Z]\b'),
        EntityType.IFSC: re.compile(r'\b[A-Z]{4}0[A-Z0-9]{6}\b'),
        EntityType.UPI: re.compile(r'\b[A-Za-z0-9._-]+@[A-Za-z0-9]+\b'),
        EntityType.DATE: re.compile(
            r'\b(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4})|'
            r'(?:\d{4}[/-]\d{1,2}[/-]\d{1,2})|'
            r'(?:\d{1,2}\s(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s\d{2,4})\b',
            re.IGNORECASE
        ),
    }
    
    def __init__(self, config: NERConfig = None):
        self.config = config or NERConfig()
        
        # Load dictionaries
        self.first_names = self._load_set(self.config.custom_names_path, self.DEFAULT_FIRST_NAMES)
        self.surnames = self._load_set(self.config.custom_surnames_path, self.DEFAULT_SURNAMES)
        self.address_keywords = self._load_set(
            self.config.custom_address_keywords_path, 
            self.DEFAULT_ADDRESS_KEYWORDS
        )
        
        # Compile combined patterns
        self._compile_patterns()
        
        logger.info(
            f"IndianNERScanner initialized: "
            f"{len(self.first_names)} first names, "
            f"{len(self.surnames)} surnames, "
            f"{len(self.address_keywords)} address keywords"
        )
    
    def _load_set(self, path: Optional[str], defaults: Set[str]) -> Set[str]:
        """Load a set from JSON file or use defaults."""
        if path and os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    loaded = set(data if isinstance(data, list) else data.get("items", []))
                logger.info(f"Loaded {len(loaded)} items from {path}")
                return loaded
            except Exception as e:
                logger.warning(f"Failed to load {path}: {e}. Using defaults.")
        return defaults.copy()
    
    def _compile_patterns(self):
        """Compile any dynamic patterns based on configuration."""
        pass  # Patterns are pre-compiled class attributes
    
    # ═══════════════════════════════════════════════════════════════════════
    # MAIN SCAN METHOD
    # ═══════════════════════════════════════════════════════════════════════
    
    def scan_text(self, text: str) -> List[Entity]:
        """
        Scan text for Indian PHI entities using all configured methods.
        
        Returns:
            List of Entity objects with confidence scores and metadata.
        """
        if not text or not isinstance(text, str):
            return []
        
        all_entities: List[Entity] = []
        
        # 1. Regex-based detection
        if self.config.detect_ids:
            all_entities.extend(self._scan_regex_patterns(text))
        
        # 2. Dictionary-based name detection
        if self.config.detect_names:
            all_entities.extend(self._scan_names(text))
        
        # 3. Address detection
        if self.config.detect_addresses:
            all_entities.extend(self._scan_addresses(text))
        
        # 4. Contact info
        if self.config.detect_contacts:
            all_entities.extend(self._scan_contacts(text))
        
        # 5. Financial (if enabled)
        if self.config.detect_financial:
            all_entities.extend(self._scan_financial(text))
        
        # 6. Deduplicate
        all_entities = self._deduplicate_entities(all_entities)
        
        # 7. Filter by confidence threshold
        all_entities = [e for e in all_entities if e.confidence >= self.config.min_confidence]
        
        # 8. Sort by position
        all_entities.sort(key=lambda e: e.start)
        
        return [e.to_dict() for e in all_entities]
    
    def scan_text_with_context(self, text: str) -> Dict[str, Any]:
        """
        Enhanced scan that returns entities with full context and statistics.
        """
        entities = self.scan_text(text)
        
        # Build entity type statistics
        type_counts = {}
        for e in entities:
            type_counts[e.label.value] = type_counts.get(e.label.value, 0) + 1
        
        # Build coverage map (which parts of text are covered)
        coverage = self._build_coverage_map(text, entities)
        
        return {
            "entities": [e.to_dict() for e in entities],
            "count": len(entities),
            "type_breakdown": type_counts,
            "coverage_percent": coverage["percent"],
            " uncovered_segments": coverage["segments"],
            "scan_metadata": {
                "config": {
                    "detect_names": self.config.detect_names,
                    "detect_addresses": self.config.detect_addresses,
                    "detect_ids": self.config.detect_ids,
                    "min_confidence": self.config.min_confidence,
                },
                "dictionary_stats": {
                    "first_names": len(self.first_names),
                    "surnames": len(self.surnames),
                    "address_keywords": len(self.address_keywords),
                }
            }
        }
    
    # ═══════════════════════════════════════════════════════════════════════
    # DETECTION METHODS
    # ═══════════════════════════════════════════════════════════════════════
    
    def _scan_regex_patterns(self, text: str) -> List[Entity]:
        """Scan using compiled regex patterns with checksum validation."""
        entities = []
        
        for entity_type, pattern in self.PATTERNS.items():
            for match in pattern.finditer(text):
                raw_text = match.group()
                confidence = 0.8
                metadata = {"pattern": pattern.pattern[:50]}
                
                # Validate with checksums where applicable
                if entity_type == EntityType.AADHAAR and self.config.enable_verhoeff_aadhaar:
                    is_valid = VerhoeffChecksum.validate(raw_text)
                    confidence = 0.95 if is_valid else 0.3
                    metadata["verhoeff_valid"] = is_valid
                
                elif entity_type == EntityType.PAN and self.config.enable_luhn_pan:
                    # PAN doesn't use Luhn, but we can validate format
                    confidence = 0.9
                    metadata["format_valid"] = True
                
                elif entity_type == EntityType.PINCODE:
                    # Validate Indian pincode ranges
                    pin = int(re.sub(r'\D', '', raw_text))
                    if 110001 <= pin <= 999999:  # Valid Indian pincode range
                        confidence = 0.9
                    else:
                        confidence = 0.4
                    metadata["pincode"] = pin
                
                elif entity_type == EntityType.GSTIN:
                    confidence = 0.95
                    metadata["state_code"] = raw_text[:2]
                
                entities.append(Entity(
                    start=match.start(),
                    end=match.end(),
                    label=entity_type,
                    text=raw_text,
                    confidence=confidence,
                    detection_method="regex",
                    metadata=metadata
                ))
        
        return entities
    
    def _scan_names(self, text: str) -> List[Entity]:
        """Scan for Indian names using dictionary matching with context validation."""
        entities = []
        words_with_indices = []
        
        for match in re.finditer(r'\b\w+\b', text):
            words_with_indices.append({
                "text": match.group(),
                "start": match.start(),
                "end": match.end()
            })
        
        i = 0
        n = len(words_with_indices)
        
        while i < n:
            word_data = words_with_indices[i]
            word_lower = word_data["text"].lower()
            
            # Skip if too short
            if len(word_data["text"]) < 2:
                i += 1
                continue
            
            # Check for prefix + name combinations
            is_prefix = word_lower in self.NAME_PREFIXES
            
            # Try 3-word window first: "Dr. Rohan Kumar Sharma"
            if i + 2 < n and is_prefix:
                w1 = words_with_indices[i + 1]["text"].lower()
                w2 = words_with_indices[i + 2]["text"].lower()
                if (w1 in self.first_names or w1 in self.surnames) and w2 in self.surnames:
                    start = word_data["start"]
                    end = words_with_indices[i + 2]["end"]
                    entity_text = text[start:end]
                    confidence = ContextValidator.validate_name_context(text, start, end)
                    entities.append(Entity(
                        start=start, end=end,
                        label=EntityType.PERSON,
                        text=entity_text,
                        confidence=confidence,
                        detection_method="dictionary",
                        metadata={"pattern": "prefix_first_surname", "words": 3}
                    ))
                    i += 3
                    continue
            
            # Try 2-word window: "Rohan Sharma" or "Dr. Lalith"
            if i + 1 < n:
                next_word_data = words_with_indices[i + 1]
                next_lower = next_word_data["text"].lower()
                
                # Prefix + First Name: "Dr. Rohan"
                if is_prefix and (next_lower in self.first_names or next_lower in self.surnames):
                    start = word_data["start"]
                    end = next_word_data["end"]
                    entity_text = text[start:end]
                    confidence = ContextValidator.validate_name_context(text, start, end)
                    entities.append(Entity(
                        start=start, end=end,
                        label=EntityType.PERSON,
                        text=entity_text,
                        confidence=confidence,
                        detection_method="dictionary",
                        metadata={"pattern": "prefix_name", "words": 2}
                    ))
                    i += 2
                    continue
                
                # First Name + Surname: "Rohan Sharma"
                if word_lower in self.first_names and next_lower in self.surnames:
                    start = word_data["start"]
                    end = next_word_data["end"]
                    entity_text = text[start:end]
                    confidence = ContextValidator.validate_name_context(text, start, end)
                    entities.append(Entity(
                        start=start, end=end,
                        label=EntityType.PERSON,
                        text=entity_text,
                        confidence=confidence,
                        detection_method="dictionary",
                        metadata={"pattern": "first_surname", "words": 2}
                    ))
                    i += 2
                    continue
                
                # Surname + Surname: "Sharma Kumar" (less common, lower confidence)
                if word_lower in self.surnames and next_lower in self.surnames:
                    start = word_data["start"]
                    end = next_word_data["end"]
                    confidence = ContextValidator.validate_name_context(text, start, end) * 0.7
                    entities.append(Entity(
                        start=start, end=end,
                        label=EntityType.PERSON,
                        text=text[start:end],
                        confidence=confidence,
                        detection_method="dictionary",
                        metadata={"pattern": "surname_surname", "words": 2}
                    ))
                    i += 2
                    continue
            
            # Single word matches
            if word_lower in self.first_names:
                confidence = ContextValidator.validate_name_context(
                    text, word_data["start"], word_data["end"]
                )
                # Reduce confidence for single-word matches (high false positive risk)
                confidence *= 0.6
                entities.append(Entity(
                    start=word_data["start"], end=word_data["end"],
                    label=EntityType.PERSON,
                    text=word_data["text"],
                    confidence=confidence,
                    detection_method="dictionary",
                    metadata={"pattern": "first_name_single", "dictionary_match": True}
                ))
                i += 1
                continue
            
            if word_lower in self.surnames:
                confidence = ContextValidator.validate_name_context(
                    text, word_data["start"], word_data["end"]
                )
                confidence *= 0.5  # Even lower for single surnames
                entities.append(Entity(
                    start=word_data["start"], end=word_data["end"],
                    label=EntityType.PERSON,
                    text=word_data["text"],
                    confidence=confidence,
                    detection_method="dictionary",
                    metadata={"pattern": "surname_single", "dictionary_match": True}
                ))
                i += 1
                continue
            
            i += 1
        
        return entities
    
    def _scan_addresses(self, text: str) -> List[Entity]:
        """Scan for Indian address segments."""
        entities = []
        words_with_indices = []
        
        for match in re.finditer(r'\b\w+\b', text):
            words_with_indices.append({
                "text": match.group(),
                "start": match.start(),
                "end": match.end()
            })
        
        n = len(words_with_indices)
        i = 0
        
        while i < n:
            word_data = words_with_indices[i]
            word_lower = word_data["text"].lower()
            
            if word_lower in self.address_keywords:
                # Capture context window around address keyword
                start_idx = max(0, i - 2)
                end_idx = min(n - 1, i + 3)
                
                start = words_with_indices[start_idx]["start"]
                end = words_with_indices[end_idx]["end"]
                
                confidence = ContextValidator.validate_address_context(text, start, end)
                
                entities.append(Entity(
                    start=start, end=end,
                    label=EntityType.LOCATION,
                    text=text[start:end],
                    confidence=confidence,
                    detection_method="dictionary",
                    metadata={
                        "pattern": "address_keyword",
                        "keyword": word_lower,
                        "window_size": end_idx - start_idx + 1
                    }
                ))
                i = end_idx + 1
                continue
            
            i += 1
        
        return entities
    
    def _scan_contacts(self, text: str) -> List[Entity]:
        """Additional contact scanning beyond regex."""
        entities = []
        # Already covered by regex patterns for PHONE and EMAIL
        return entities
    
    def _scan_financial(self, text: str) -> List[Entity]:
        """Scan for financial identifiers."""
        entities = []
        # Covered by regex patterns for BANK_ACCOUNT, CREDIT_CARD, IFSC, UPI
        return entities
    
    # ═══════════════════════════════════════════════════════════════════════
    # POST-PROCESSING
    # ═══════════════════════════════════════════════════════════════════════
    
    def _deduplicate_entities(self, entities: List[Entity]) -> List[Entity]:
        """Remove overlapping entities using configured strategy."""
        if not entities:
            return []
        
        # Sort by start position
        entities.sort(key=lambda e: e.start)
        
        deduped = []
        
        for entity in entities:
            # Check for overlaps with already accepted entities
            overlapping = [e for e in deduped if e.overlaps_with(entity)]
            
            if not overlapping:
                deduped.append(entity)
                continue
            
            # Handle overlap based on strategy
            if self.config.deduplication_strategy == "largest_span":
                # Keep the entity with the largest span
                largest = max(overlapping + [entity], key=lambda e: e.span_length)
                if largest is entity:
                    # Remove overlapping entities and add this one
                    deduped = [e for e in deduped if not e.overlaps_with(entity)]
                    deduped.append(entity)
            
            elif self.config.deduplication_strategy == "highest_confidence":
                # Keep the entity with highest confidence
                best = max(overlapping + [entity], key=lambda e: e.confidence)
                if best is entity:
                    deduped = [e for e in deduped if not e.overlaps_with(entity)]
                    deduped.append(entity)
            
            elif self.config.deduplication_strategy == "first_seen":
                # Keep the first entity encountered
                pass  # Already in deduped, skip new entity
        
        return deduped
    
    def _build_coverage_map(self, text: str, entities: List[Entity]) -> Dict[str, Any]:
        """Build a coverage map showing which parts of text are detected."""
        if not text:
            return {"percent": 0.0, "segments": []}
        
        covered_chars = set()
        for e in entities:
            for i in range(e.start, e.end):
                covered_chars.add(i)
        
        coverage_percent = (len(covered_chars) / len(text)) * 100
        
        # Find uncovered segments
        uncovered = []
        in_uncovered = False
        seg_start = 0
        
        for i in range(len(text)):
            if i not in covered_chars:
                if not in_uncovered:
                    seg_start = i
                    in_uncovered = True
            else:
                if in_uncovered:
                    uncovered.append({
                        "start": seg_start,
                        "end": i,
                        "text": text[seg_start:i][:100]  # Truncate long segments
                    })
                    in_uncovered = False
        
        if in_uncovered:
            uncovered.append({
                "start": seg_start,
                "end": len(text),
                "text": text[seg_start:][:100]
            })
        
        return {
            "percent": round(coverage_percent, 2),
            "segments": uncovered
        }
    
    # ═══════════════════════════════════════════════════════════════════════
    # UTILITY METHODS
    # ═══════════════════════════════════════════════════════════════════════
    
    def add_custom_names(self, names: List[str]):
        """Add custom names to the dictionary at runtime."""
        for name in names:
            self.first_names.add(name.lower().strip())
        logger.info(f"Added {len(names)} custom names. Total: {len(self.first_names)}")
    
    def add_custom_surnames(self, surnames: List[str]):
        """Add custom surnames to the dictionary at runtime."""
        for surname in surnames:
            self.surnames.add(surname.lower().strip())
        logger.info(f"Added {len(surnames)} custom surnames. Total: {len(self.surnames)}")
    
    def save_dictionaries(self, path: str):
        """Save current dictionaries to JSON files."""
        data = {
            "first_names": sorted(self.first_names),
            "surnames": sorted(self.surnames),
            "address_keywords": sorted(self.address_keywords)
        }
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        logger.info(f"Dictionaries saved to {path}")
    
    def get_statistics(self) -> Dict[str, Any]:
        """Get scanner statistics."""
        return {
            "dictionaries": {
                "first_names": len(self.first_names),
                "surnames": len(self.surnames),
                "address_keywords": len(self.address_keywords),
                "name_prefixes": len(self.NAME_PREFIXES),
            },
            "patterns": {
                "regex_patterns": len(self.PATTERNS),
                "pattern_types": [t.value for t in self.PATTERNS.keys()]
            },
            "config": {
                "min_confidence": self.config.min_confidence,
                "deduplication_strategy": self.config.deduplication_strategy,
                "context_validation": self.config.use_context_validation,
            }
        }
