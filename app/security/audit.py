"""Append-only audit log.

Every PHI access and state transition is recorded. The scaffold writes newline-
delimited JSON to a local file; in production point this at an append-only/WORM
sink (e.g. a Kafka ``audit.events`` topic, as the Svaani platform does).
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
import logging

from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.security.audit_logger import SQLiteAuditLogger

logger = logging.getLogger("AuditLogger")

class AuditEvent(BaseModel):
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    actor_id: str
    action: str
    resource: str
    session_id: str | None = None
    phi_accessed: bool = False
    detail: str | None = None
    tenant_id: str = "default_hospital"


class AuditLog:
    def __init__(self, path: str | None = None) -> None:
        self.db_logger = SQLiteAuditLogger()
        self._events: list[AuditEvent] = []

    def record(self, event: AuditEvent) -> AuditEvent:
        self._events.append(event)
        try:
            details = {
                "actor_id": event.actor_id,
                "resource": event.resource,
                "phi_accessed": event.phi_accessed,
                "detail": event.detail
            }
            self.db_logger.log_event(
                tenant_id=event.tenant_id,
                session_id=event.session_id,
                action=event.action,
                details=details
            )
        except Exception as e:
            logger.error(f"Failed to record audit event: {e}")
        return event

    def events(self) -> list[AuditEvent]:
        conn = self.db_logger._get_connection()
        events_list = []
        try:
            cursor = conn.execute("SELECT * FROM audit_logs ORDER BY id ASC")
            for row in cursor.fetchall():
                if row["action"] == "INIT":
                    continue
                try:
                    details = json.loads(row["details"])
                except Exception:
                    details = {}
                events_list.append(AuditEvent(
                    timestamp=datetime.fromtimestamp(row["timestamp"], timezone.utc),
                    actor_id=details.get("actor_id", "system"),
                    action=row["action"],
                    resource=details.get("resource", "unknown"),
                    session_id=row["session_id"] if row["session_id"] != "NO_SESSION" else None,
                    phi_accessed=details.get("phi_accessed", False),
                    detail=details.get("detail"),
                    tenant_id=row["tenant_id"]
                ))
        except Exception as e:
            logger.error(f"Error retrieving audit log events: {e}")
        finally:
            conn.close()
        return events_list


_audit: AuditLog | None = None


def get_audit_log(settings: Settings | None = None) -> AuditLog:
    global _audit
    if _audit is None:
        _audit = AuditLog()
    return _audit


# Global singleton for the app to use, unified with phifilters signature
audit_logger = get_audit_log().db_logger

