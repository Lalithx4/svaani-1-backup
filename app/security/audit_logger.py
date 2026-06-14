import sqlite3
import time
import hashlib
import json
import logging
from typing import Dict, Any, Optional
from abc import ABC, abstractmethod
from pathlib import Path

logger = logging.getLogger("AuditLogger")

class BaseAuditLogger(ABC):
    """
    Abstract Base Class for HIPAA/ABDM compliant Audit Logging.
    Designed so you can easily swap SQLite with Firebase/PostgreSQL later.
    """
    @abstractmethod
    def log_event(self, tenant_id: str, session_id: str, action: str, details: Dict[str, Any]) -> str:
        pass

    @abstractmethod
    def verify_integrity(self) -> bool:
        pass

class SQLiteAuditLogger(BaseAuditLogger):
    """
    Tamper-Evident SQLite implementation for local MVP and startups.
    Each log entry hashes the previous entry's hash (Blockchain pattern).
    """
    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            data_dir = Path(__file__).resolve().parent.parent / "data"
            db_path = str(data_dir / "audit_logs.db")
        self.db_path = db_path
        self._init_db()


    def _get_connection(self):
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS audit_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tenant_id TEXT NOT NULL,
                        session_id TEXT,
                        action TEXT NOT NULL,
                        timestamp REAL NOT NULL,
                        details TEXT NOT NULL,
                        previous_hash TEXT NOT NULL,
                        hash TEXT NOT NULL
                    )
                """)
                # Create genesis block if empty
                cursor = conn.execute("SELECT COUNT(*) FROM audit_logs")
                if cursor.fetchone()[0] == 0:
                    genesis_hash = hashlib.sha256(b"GENESIS").hexdigest()
                    conn.execute("""
                        INSERT INTO audit_logs (tenant_id, session_id, action, timestamp, details, previous_hash, hash)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, ("SYSTEM", "SYSTEM", "INIT", time.time(), "{}", "0", genesis_hash))
            logger.info(f"Tamper-Evident SQLite Audit Logger initialized at {self.db_path}")
        except Exception as e:
            logger.error(f"Error initializing Audit DB: {str(e)}")
        finally:
            conn.close()

    def _get_last_hash(self, conn: sqlite3.Connection) -> str:
        cursor = conn.execute("SELECT hash FROM audit_logs ORDER BY id DESC LIMIT 1")
        row = cursor.fetchone()
        return row["hash"] if row else "0"

    def _generate_hash(self, tenant_id: str, session_id: str, action: str, timestamp: float, details_json: str, previous_hash: str) -> str:
        record_string = f"{tenant_id}|{session_id}|{action}|{timestamp}|{details_json}|{previous_hash}"
        return hashlib.sha256(record_string.encode('utf-8')).hexdigest()

    def log_event(self, tenant_id: str, session_id: Optional[str], action: str, details: Dict[str, Any]) -> str:
        """
        Logs an event securely.
        Returns the cryptographic hash of the new record.
        """
        conn = self._get_connection()
        try:
            now = time.time()
            details_json = json.dumps(details, sort_keys=True)
            session_id_val = session_id or "NO_SESSION"
            
            with conn:
                # We do not use BEGIN EXCLUSIVE TRANSACTION manually in python sqlite3 context manager
                # as it handles transactions. But for strict serialization, we can just let SQLite handle it.
                previous_hash = self._get_last_hash(conn)
                new_hash = self._generate_hash(tenant_id, session_id_val, action, now, details_json, previous_hash)
                
                conn.execute("""
                    INSERT INTO audit_logs (tenant_id, session_id, action, timestamp, details, previous_hash, hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (tenant_id, session_id_val, action, now, details_json, previous_hash, new_hash))
                
                return new_hash
        except Exception as e:
            logger.error(f"Failed to write audit log: {str(e)}")
            return ""
        finally:
            conn.close()

    def verify_integrity(self) -> bool:
        """
        Recalculates the blockchain to ensure no logs were tampered with or deleted.
        Returns True if the log is cryptographically sound.
        """
        conn = self._get_connection()
        try:
            cursor = conn.execute("SELECT * FROM audit_logs ORDER BY id ASC")
            rows = cursor.fetchall()
            
            if not rows:
                return True
                
            # Check genesis
            if rows[0]["action"] != "INIT":
                logger.error("Audit Log Integrity Failure: Genesis block missing or tampered.")
                return False
                
            prev_hash = rows[0]["hash"]
            
            for row in rows[1:]:
                if row["previous_hash"] != prev_hash:
                    logger.error(f"Audit Log Integrity Failure at ID {row['id']}: Broken chain link.")
                    return False
                    
                expected_hash = self._generate_hash(
                    row["tenant_id"], row["session_id"], row["action"], 
                    row["timestamp"], row["details"], row["previous_hash"]
                )
                
                if expected_hash != row["hash"]:
                    logger.error(f"Audit Log Integrity Failure at ID {row['id']}: Payload tampered.")
                    return False
                    
                prev_hash = row["hash"]
                
            logger.info("Audit Log Integrity Verified: 100% Secure.")
            return True
        except Exception as e:
            logger.error(f"Error during integrity check: {str(e)}")
            return False
        finally:
            conn.close()

# Global singleton for the app to use
audit_logger = SQLiteAuditLogger()
