import re
import uuid
import time
import logging
import sqlite3
import os
from typing import Dict, Tuple, List, Set, Optional
from pathlib import Path

# Local Imports
from app.security.indian_ner import IndianNERScanner
from app.security.audit import audit_logger

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("PHIEngine")


class SQLSessionStore:
    """
    A multi-tenant, disk-persistent session store for PHI token mappings.
    Uses SQLite (built-in) for zero-dependency local setup.
    Gates every database transaction behind tenant_id to prevent data leakage.
    """
    def __init__(self, db_path: Optional[str] = None, ttl_seconds: int = 3600):
        if db_path is None:
            data_dir = Path(__file__).resolve().parent.parent / "data"
            db_path = str(data_dir / "phi_mappings.db")
        self.db_path = db_path
        self.ttl = ttl_seconds
        self._init_db()


    def _get_connection(self):
        # Using check_same_thread=False allows FastAPI multithreaded requests to query SQLite safely
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        """Creates the mapping table and indexes for high-speed tenant-gated queries."""
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS session_mappings (
                        tenant_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        token_key TEXT NOT NULL,
                        token_val TEXT NOT NULL,
                        last_active REAL NOT NULL,
                        PRIMARY KEY (tenant_id, session_id, token_key)
                    )
                """)
                # Create indexes to speed up cleanups and session lookups
                conn.execute("CREATE INDEX IF NOT EXISTS idx_tenant_session ON session_mappings(tenant_id, session_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_last_active ON session_mappings(last_active)")
            logger.info(f"Local SQLite Session Store initialized at {self.db_path}")
        except Exception as e:
            logger.error(f"Error initializing SQLite DB: {str(e)}")
        finally:
            conn.close()

    def create_session(self, tenant_id: str) -> str:
        """Initializes a new session mapping scope for a specific tenant."""
        session_id = str(uuid.uuid4())
        self.cleanup()
        logger.info(f"Initialized new session {session_id} for tenant {tenant_id}")
        return session_id

    def get_mapping(self, tenant_id: str, session_id: str) -> Dict[str, str]:
        """Fetches the key-value token maps, strictly gated by tenant_id."""
        self.cleanup()
        conn = self._get_connection()
        mapping = {}
        try:
            now = time.time()
            cursor = conn.cursor()
            
            # Fetch mappings and update last_active timestamp concurrently
            cursor.execute(
                "SELECT token_key, token_val FROM session_mappings WHERE tenant_id = ? AND session_id = ?",
                (tenant_id, session_id)
            )
            rows = cursor.fetchall()
            for row in rows:
                mapping[row[0]] = row[1]
                
            if rows:
                # Refresh activity timestamp
                with conn:
                    conn.execute(
                        "UPDATE session_mappings SET last_active = ? WHERE tenant_id = ? AND session_id = ?",
                        (now, tenant_id, session_id)
                    )
        except Exception as e:
            logger.error(f"Error reading mapping from SQLite: {str(e)}")
        finally:
            conn.close()
        return mapping

    def update_mapping(self, tenant_id: str, session_id: str, token: str, value: str):
        """Inserts or updates a token mapping for a tenant session."""
        conn = self._get_connection()
        try:
            now = time.time()
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO session_mappings (tenant_id, session_id, token_key, token_val, last_active)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (tenant_id, session_id, token, value, now)
                )
        except Exception as e:
            logger.error(f"Error saving mapping to SQLite: {str(e)}")
        finally:
            conn.close()

    def cleanup(self):
        """Removes expired records across all tenants based on TTL configuration."""
        conn = self._get_connection()
        try:
            now = time.time()
            cutoff = now - self.ttl
            with conn:
                cursor = conn.execute("DELETE FROM session_mappings WHERE last_active < ?", (cutoff,))
                if cursor.rowcount > 0:
                    logger.info(f"Cleaned up {cursor.rowcount} expired PHI mapping entries from SQLite database.")
        except Exception as e:
            logger.error(f"Error during SQLite DB cleanup: {str(e)}")
        finally:
            conn.close()


class PHIEngine:
    """
    A robust, HIPAA/DPDPA-compliant PHI Redaction and Re-identification Engine.
    Modified for multi-tenancy to ensure complete data isolation.
    """
    def __init__(self, session_store: SQLSessionStore):
        self.session_store = session_store
        self._nlp = None
        
        # Instantiate the Indian NER Rules Scanner
        self.indian_ner = IndianNERScanner()

        # Clinical Term Whitelist to protect core medical terminology
        self.clinical_whitelist: Set[str] = {
            "diabetes", "hypertension", "asthma", "cancer", "alzheimer", "alzheimer's", 
            "parkinson", "parkinson's", "crohn", "crohn's", "tuberculosis", "covid", "covid-19",
            "paracetamol", "ibuprofen", "metformin", "aspirin", "atorvastatin", "amlodipine",
            "lisinopril", "levothyroxine", "albuterol", "insulin", "amoxicillin", "omeprazole"
        }

        # Deterministic Regex patterns
        self.regex_patterns = {
            "EMAIL": re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,7}\b'),
            "AADHAAR": re.compile(r'\b\d{4}\s?\d{4}\s?\d{4}\b'),
            "ABHA": re.compile(r'\b\d{2}-\d{4}-\d{4}-\d{4}\b'),
            "PHONE": re.compile(r'\b(?:\+?91[\-\s]?)?[6-9]\d{9}\b|\b(?:\+\d{1,2}\s)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b'),
            "DATE": re.compile(r'\b(?:\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4})|(?:\d{4}[/\-]\d{1,2}[/\-]\d{1,2})\b'),
            "URL": re.compile(r'\bhttps?://[^\s/$.?#].[^\s]*\b'),
            "IP_ADDRESS": re.compile(r'\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b'),
        }

    @property
    def nlp(self):
        if self._nlp is None:
            import spacy
            try:
                self._nlp = spacy.load("en_core_web_sm")
            except OSError:
                logger.info("SpaCy model 'en_core_web_sm' not found. Downloading...")
                from spacy.cli import download
                download("en_core_web_sm")
                self._nlp = spacy.load("en_core_web_sm")
        return self._nlp

    def _is_clinical_term(self, text: str) -> bool:
        clean_text = text.lower().strip()
        return any(term in clean_text for term in self.clinical_whitelist)

    def redact_text(self, text: str, tenant_id: str, session_id: str) -> str:
        """Redacts PHI lines, preserving diarization labels."""
        lines = text.split('\n')
        redacted_lines = []

        for line in lines:
            diarization_match = re.match(r'^(\s*(?:Speaker|Doctor|Patient|User)\s*\d*(?:\s*\([^)]+\))?\s*:\s*)(.*)$', line, re.IGNORECASE)
            if diarization_match:
                prefix, content = diarization_match.groups()
                redacted_content = self._redact_segment(content, tenant_id, session_id)
                redacted_lines.append(f"{prefix}{redacted_content}")
            else:
                redacted_lines.append(self._redact_segment(line, tenant_id, session_id))

        redacted_result = '\n'.join(redacted_lines)
        
        # Log Audit Event
        audit_logger.log_event(
            tenant_id=tenant_id,
            session_id=session_id,
            action="PHI_REDACT",
            details={
                "original_length": len(text),
                "redacted_length": len(redacted_result),
                "lines_processed": len(lines)
            }
        )
        
        return redacted_result

    def _redact_segment(self, segment: str, tenant_id: str, session_id: str) -> str:
        if not segment.strip():
            return segment

        mapping = self.session_store.get_mapping(tenant_id, session_id)
        
        entity_counters: Dict[str, int] = {}
        for token in mapping.keys():
            match = re.match(r'^([A-Z_]+)_(\d+)$', token)
            if match:
                ent_type, num = match.groups()
                entity_counters[ent_type] = max(entity_counters.get(ent_type, 0), int(num))

        def get_next_token(ent_type: str, original_val: str) -> str:
            for tok, val in mapping.items():
                if val.lower() == original_val.lower():
                    return f"[{tok}]"
            
            count = entity_counters.get(ent_type, 0) + 1
            entity_counters[ent_type] = count
            token_key = f"{ent_type}_{count}"
            self.session_store.update_mapping(tenant_id, session_id, token_key, original_val)
            # Update local list so inline updates capture duplicates on the same run
            mapping[token_key] = original_val
            return f"[{token_key}]"

        redacted = segment

        # Step 1: Regex Matchers
        for pattern_name, pattern_regex in self.regex_patterns.items():
            matches = list(pattern_regex.finditer(redacted))
            for m in reversed(matches):
                val = m.group()
                if self._is_clinical_term(val):
                    continue
                token = get_next_token(pattern_name, val)
                redacted = redacted[:m.start()] + token + redacted[m.end():]

        # Step 2: Indian NER Scanner
        indian_ents = self.indian_ner.scan_text(redacted)
        replacements: List[Tuple[int, int, str]] = []
        
        for ent in indian_ents:
            val = ent["text"]
            # Skip if already tokenized
            if val.startswith('[') and val.endswith(']'):
                continue
            if self._is_clinical_term(val):
                continue
            token = get_next_token(ent["label"], val)
            replacements.append((ent["start"], ent["end"], token))

        # Step 3: SpaCy Named Entity Recognition (for remaining general entities)
        doc = self.nlp(redacted)
        for ent in doc.ents:
            val = ent.text
            if val.startswith('[') and val.endswith(']'):
                continue
            if self._is_clinical_term(val):
                continue
                
            # Check overlap with already parsed Indian entities
            overlap = False
            for start, end, _ in replacements:
                if (ent.start_char >= start and ent.start_char < end) or (ent.end_char > start and ent.end_char <= end):
                    overlap = True
                    break
            if overlap:
                continue

            token_type = None
            if ent.label_ == "PERSON":
                token_type = "PERSON"
            elif ent.label_ in ("GPE", "LOC"):
                token_type = "LOCATION"
            elif ent.label_ in ("ORG"):
                token_type = "ORGANIZATION"

            if token_type:
                token = get_next_token(token_type, val)
                replacements.append((ent.start_char, ent.end_char, token))

        # Sort replacements in reverse order for safe string splicing
        replacements.sort(key=lambda x: x[0], reverse=True)
        for start, end, token in replacements:
            redacted = redacted[:start] + token + redacted[end:]

        return redacted


    def restore_text(self, text: str, tenant_id: str, session_id: str) -> str:
        """Restores original PHI values, strictly isolated by tenant_id."""
        mapping = self.session_store.get_mapping(tenant_id, session_id)
        if not mapping:
            return text

        restored = text
        sorted_keys = sorted(mapping.keys(), key=len, reverse=True)

        for key in sorted_keys:
            original_val = mapping[key]
            restored = restored.replace(f"[{key}]", original_val)
            restored = re.sub(rf'\b{key}\b', original_val, restored)

        # Log Audit Event
        audit_logger.log_event(
            tenant_id=tenant_id,
            session_id=session_id,
            action="PHI_RESTORE",
            details={
                "keys_restored": len(sorted_keys),
                "restored_length": len(restored)
            }
        )

        return restored
