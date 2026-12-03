"""Platform monitoring numbers: approvals, audit activity, quotes and risk levels. Managers only."""
import sqlite3
from collections import Counter
from datetime import datetime, timezone

from common.audit import AuditLog
from common.sandbox import is_sandbox
from risk.adapter import load_histories
from risk.api_payload import build_risk_payload
from risk.engine import assess

from .service import AUDIT_READERS, ApiService, Forbidden


def summarize_audit(entries: list[dict], top: int = 20) -> dict:
    """Group audit entries by the action name before the colon, so the output stays small."""
    groups = Counter(e["action"].split(":", 1)[0] for e in entries)
    return {
        "total": len(entries),
        "by_action": dict(groups.most_common(top)),
        "security_events": {"forbidden": groups.get("forbidden", 0),
                            "quote_access_denied": groups.get("quote_access_denied", 0)},
        "activity": {"risk_assessments": groups.get("risk_assessed", 0),
                     "delivery_assessments": groups.get("delivery_assessed", 0)},
        "last_event_at": entries[-1]["ts"] if entries else None,
    }


class MetricsService:
    def __init__(self, svc: ApiService):
        self.svc = svc

    def _risk(self) -> dict | None:
        path = self.svc.plant_db_path
        if not path:
            return None
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                loaded = load_histories(con, "")
            finally:
                con.close()
        except sqlite3.Error:
            return {"error": "plant database unavailable"}
        payload = build_risk_payload([assess(h) for h in loaded.histories], loaded.unmatched_skus)
        return {"counts": payload["counts"], "stock_known_for": payload["stock_known_for"]}

    def collect(self, principal) -> dict:
        if principal.role not in AUDIT_READERS:
            self.svc.audit.record(principal.user_id, "forbidden:read_metrics")
            raise Forbidden(f"role '{principal.role}' cannot read_metrics")
        # reading metrics is not written to the audit log: a dashboard polling it would flood the log
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "sandbox": is_sandbox(),
            "approvals": self.svc.approvals.counts(),
            "quotes": {"total": self.svc.quotes.count()},
            "audit": summarize_audit(self.svc.audit.entries()),
            "risk": self._risk(),
        }