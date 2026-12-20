from datetime import datetime, timedelta, timezone
import threading
from typing import Literal
import pytest
import main as aegis_main


class FakeIncidentStore:
    def __init__(self):
        self._lock = threading.Lock()
        self.rows: dict[str, dict] = {}
        self.healthy = True

    def setup(self) -> None:
        return None

    def ping(self) -> bool:
        return self.healthy

    def try_open_incident(
        self,
        fingerprint: str,
        thread_id: str,
        alert_name: str,
        container_name: str,
        alert_received_at: datetime | None = None,
        expires_at: datetime | None = None,
        cooldown_seconds: int | None = None,
    ) -> tuple[bool, str]:
        now = alert_received_at or datetime.now(timezone.utc)
        expiry = expires_at or (now + timedelta(seconds=900))
        cooldown = 120 if cooldown_seconds is None else max(0, cooldown_seconds)

        with self._lock:
            if cooldown > 0:
                cutoff = now - timedelta(seconds=cooldown)
                for row in self.rows.values():
                    if row["container_name"] != container_name:
                        continue
                    if row["status"] == "EXECUTING":
                        return False, "cooldown"
                    completed = row.get("remediation_completed_at")
                    if row["status"] == "SUCCEEDED" and completed and completed >= cutoff:
                        return False, "cooldown"

            existing = self.rows.get(fingerprint)
            if existing and existing["status"] in ("PENDING_APPROVAL", "EXECUTING"):
                return False, "duplicate"

            self.rows[fingerprint] = {
                "fingerprint": fingerprint,
                "thread_id": thread_id,
                "alert_name": alert_name,
                "container_name": container_name,
                "status": "PENDING_APPROVAL",
                "slack_channel_id": None,
                "slack_message_ts": None,
                "approved_by": None,
                "diagnosis": None,
                "proposed_action": None,
                "post_restart_stats": None,
                "remediation_output": None,
                "alert_received_at": now,
                "diagnosis_completed_at": None,
                "slack_dispatched_at": None,
                "decision_at": None,
                "remediation_completed_at": None,
                "expires_at": expiry,
                "created_at": now,
                "updated_at": now,
            }
            return True, "opened"

    def _find_by_thread(self, thread_id: str) -> dict | None:
        for row in self.rows.values():
            if row["thread_id"] == thread_id:
                return row
        return None

    def record_slack_dispatch(
        self,
        thread_id: str,
        channel_id: str,
        message_ts: str,
        diagnosis: str,
        proposed_action: str,
        diagnosis_completed_at: datetime,
        slack_dispatched_at: datetime,
        expires_at: datetime,
    ) -> dict | None:
        with self._lock:
            row = self._find_by_thread(thread_id)
            if not row or row["status"] != "PENDING_APPROVAL":
                return None
            row.update(
                {
                    "slack_channel_id": channel_id,
                    "slack_message_ts": message_ts,
                    "diagnosis": diagnosis,
                    "proposed_action": proposed_action,
                    "diagnosis_completed_at": diagnosis_completed_at,
                    "slack_dispatched_at": slack_dispatched_at,
                    "expires_at": expires_at,
                    "updated_at": datetime.now(timezone.utc),
                }
            )
            return dict(row)

    def mark_no_action(
        self,
        thread_id: str,
        diagnosis: str,
        proposed_action: str,
        diagnosis_completed_at: datetime,
        channel_id: str | None = None,
        message_ts: str | None = None,
        slack_dispatched_at: datetime | None = None,
    ) -> dict | None:
        with self._lock:
            row = self._find_by_thread(thread_id)
            if not row or row["status"] != "PENDING_APPROVAL":
                return None
            row.update(
                {
                    "status": "RESOLVED",
                    "diagnosis": diagnosis,
                    "proposed_action": proposed_action,
                    "diagnosis_completed_at": diagnosis_completed_at,
                    "slack_channel_id": channel_id or row["slack_channel_id"],
                    "slack_message_ts": message_ts or row["slack_message_ts"],
                    "slack_dispatched_at": slack_dispatched_at or row["slack_dispatched_at"],
                    "updated_at": datetime.now(timezone.utc),
                }
            )
            return dict(row)

    def mark_failed(
        self,
        thread_id: str,
        reason: str,
        diagnosis: str | None = None,
        proposed_action: str | None = None,
    ) -> dict | None:
        with self._lock:
            row = self._find_by_thread(thread_id)
            if not row or row["status"] not in ("PENDING_APPROVAL", "EXECUTING"):
                return None
            now = datetime.now(timezone.utc)
            row.update(
                {
                    "status": "FAILED",
                    "remediation_output": reason,
                    "diagnosis": diagnosis if diagnosis is not None else row["diagnosis"],
                    "proposed_action": proposed_action if proposed_action is not None else row["proposed_action"],
                    "remediation_completed_at": now,
                    "updated_at": now,
                }
            )
            return dict(row)

    def claim_decision(
        self,
        thread_id: str,
        decision: Literal["approve", "reject"],
        user_id: str,
    ) -> dict | None:
        now = datetime.now(timezone.utc)
        with self._lock:
            row = self._find_by_thread(thread_id)
            if not row or row["status"] != "PENDING_APPROVAL" or not row["slack_message_ts"]:
                return None
            if row["expires_at"] is not None and row["expires_at"] <= now:
                return None
            row.update(
                {
                    "status": "EXECUTING" if decision == "approve" else "REJECTED",
                    "approved_by": user_id,
                    "decision_at": now,
                    "updated_at": now,
                }
            )
            return dict(row)

    def complete_incident(
        self,
        thread_id: str,
        status: Literal["SUCCEEDED", "FAILED"],
        remediation_output: str,
        post_restart_stats: str | None = None,
    ) -> dict | None:
        now = datetime.now(timezone.utc)
        with self._lock:
            row = self._find_by_thread(thread_id)
            if not row:
                return None
            row.update(
                {
                    "status": status,
                    "remediation_output": remediation_output,
                    "post_restart_stats": post_restart_stats,
                    "remediation_completed_at": now,
                    "updated_at": now,
                }
            )
            return dict(row)

    def resolve_by_fingerprint(self, fingerprint: str) -> dict | None:
        with self._lock:
            row = self.rows.get(fingerprint)
            if not row or row["status"] != "PENDING_APPROVAL":
                return None
            row["status"] = "RESOLVED"
            row["updated_at"] = datetime.now(timezone.utc)
            return dict(row)

    def expire_stale_incidents(self) -> list[dict]:
        now = datetime.now(timezone.utc)
        expired: list[dict] = []
        with self._lock:
            for row in self.rows.values():
                if (
                    row["status"] == "PENDING_APPROVAL"
                    and row["expires_at"] is not None
                    and row["expires_at"] <= now
                ):
                    row["status"] = "EXPIRED"
                    row["updated_at"] = now
                    expired.append(dict(row))
        return expired

    def get_by_thread_id(self, thread_id: str) -> dict | None:
        with self._lock:
            row = self._find_by_thread(thread_id)
            return dict(row) if row else None


@pytest.fixture
def fake_store():
    store = FakeIncidentStore()
    aegis_main.set_incident_store(store)
    yield store
    aegis_main.set_incident_store(None)


@pytest.fixture(autouse=True)
def _reset_llm_cache():
    aegis_main.reset_llm_cache()
    yield
    aegis_main.reset_llm_cache()
