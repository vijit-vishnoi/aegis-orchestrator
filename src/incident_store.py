from datetime import datetime, timedelta, timezone
import hashlib
import os
from typing import Literal

ACTIVE_STATUSES = ("PENDING_APPROVAL", "EXECUTING")
ALL_STATUSES = (
    "PENDING_APPROVAL",
    "EXECUTING",
    "SUCCEEDED",
    "FAILED",
    "REJECTED",
    "EXPIRED",
    "RESOLVED",
)

INCIDENTS_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS incidents (
        fingerprint TEXT PRIMARY KEY,
        thread_id TEXT UNIQUE NOT NULL,
        alert_name TEXT NOT NULL,
        container_name TEXT NOT NULL,
        status TEXT NOT NULL CHECK (
            status IN (
                'PENDING_APPROVAL',
                'EXECUTING',
                'SUCCEEDED',
                'FAILED',
                'REJECTED',
                'EXPIRED',
                'RESOLVED'
            )
        ),
        slack_channel_id TEXT,
        slack_message_ts TEXT,
        approved_by TEXT,
        diagnosis TEXT,
        proposed_action TEXT,
        post_restart_stats TEXT,
        remediation_output TEXT,
        alert_received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        diagnosis_completed_at TIMESTAMPTZ,
        slack_dispatched_at TIMESTAMPTZ,
        decision_at TIMESTAMPTZ,
        remediation_completed_at TIMESTAMPTZ,
        expires_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_incidents_status_expires
        ON incidents (status, expires_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_incidents_container_remediated
        ON incidents (container_name, remediation_completed_at)
    """,
)


def compute_fingerprint(
    alert_name: str,
    container_name: str,
    provided_fingerprint: str | None = None,
) -> str:
    if provided_fingerprint and provided_fingerprint.strip():
        return provided_fingerprint.strip()
    digest = hashlib.sha256(f"{alert_name}:{container_name}".encode("utf-8")).hexdigest()
    return digest[:32]


def get_approval_timeout_seconds() -> int:
    try:
        return max(10, int(os.environ.get("APPROVAL_TIMEOUT_SECONDS", "900")))
    except ValueError:
        return 900


def get_remediation_cooldown_seconds() -> int:
    try:
        return max(0, int(os.environ.get("REMEDIATION_COOLDOWN_SECONDS", "120")))
    except ValueError:
        return 120


class IncidentStore:
    def __init__(self, pool):
        self._pool = pool

    def setup(self) -> None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                for statement in INCIDENTS_SCHEMA_STATEMENTS:
                    cur.execute(statement)

    def ping(self) -> bool:
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 AS ok")
                    row = cur.fetchone()
                    return bool(row)
        except Exception:
            return False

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
        expiry = expires_at or (now + timedelta(seconds=get_approval_timeout_seconds()))
        cooldown = get_remediation_cooldown_seconds() if cooldown_seconds is None else max(0, cooldown_seconds)

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                if cooldown > 0:
                    cur.execute(
                        """
                        SELECT 1
                        FROM incidents
                        WHERE container_name = %s
                          AND (
                              status = 'EXECUTING'
                              OR (
                                  status = 'SUCCEEDED'
                                  AND remediation_completed_at IS NOT NULL
                                  AND remediation_completed_at >= %s
                              )
                          )
                        LIMIT 1
                        """,
                        (container_name, now - timedelta(seconds=cooldown)),
                    )
                    if cur.fetchone():
                        return False, "cooldown"

                cur.execute(
                    """
                    INSERT INTO incidents (
                        fingerprint,
                        thread_id,
                        alert_name,
                        container_name,
                        status,
                        slack_channel_id,
                        slack_message_ts,
                        approved_by,
                        diagnosis,
                        proposed_action,
                        post_restart_stats,
                        remediation_output,
                        alert_received_at,
                        diagnosis_completed_at,
                        slack_dispatched_at,
                        decision_at,
                        remediation_completed_at,
                        expires_at,
                        created_at,
                        updated_at
                    )
                    VALUES (
                        %s, %s, %s, %s, 'PENDING_APPROVAL',
                        NULL, NULL, NULL, NULL, NULL, NULL, NULL,
                        %s, NULL, NULL, NULL, NULL, %s, %s, %s
                    )
                    ON CONFLICT (fingerprint) DO UPDATE SET
                        thread_id = EXCLUDED.thread_id,
                        alert_name = EXCLUDED.alert_name,
                        container_name = EXCLUDED.container_name,
                        status = 'PENDING_APPROVAL',
                        slack_channel_id = NULL,
                        slack_message_ts = NULL,
                        approved_by = NULL,
                        diagnosis = NULL,
                        proposed_action = NULL,
                        post_restart_stats = NULL,
                        remediation_output = NULL,
                        alert_received_at = EXCLUDED.alert_received_at,
                        diagnosis_completed_at = NULL,
                        slack_dispatched_at = NULL,
                        decision_at = NULL,
                        remediation_completed_at = NULL,
                        expires_at = EXCLUDED.expires_at,
                        created_at = EXCLUDED.created_at,
                        updated_at = EXCLUDED.updated_at
                    WHERE incidents.status NOT IN ('PENDING_APPROVAL', 'EXECUTING')
                    RETURNING fingerprint
                    """,
                    (fingerprint, thread_id, alert_name, container_name, now, expiry, now, now),
                )
                row = cur.fetchone()
                if not row:
                    return False, "duplicate"
                return True, "opened"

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
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE incidents
                    SET slack_channel_id = %s,
                        slack_message_ts = %s,
                        diagnosis = %s,
                        proposed_action = %s,
                        diagnosis_completed_at = %s,
                        slack_dispatched_at = %s,
                        expires_at = %s,
                        updated_at = NOW()
                    WHERE thread_id = %s
                      AND status = 'PENDING_APPROVAL'
                    RETURNING *
                    """,
                    (
                        channel_id,
                        message_ts,
                        diagnosis,
                        proposed_action,
                        diagnosis_completed_at,
                        slack_dispatched_at,
                        expires_at,
                        thread_id,
                    ),
                )
                return cur.fetchone()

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
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE incidents
                    SET status = 'RESOLVED',
                        diagnosis = %s,
                        proposed_action = %s,
                        slack_channel_id = COALESCE(%s, slack_channel_id),
                        slack_message_ts = COALESCE(%s, slack_message_ts),
                        diagnosis_completed_at = %s,
                        slack_dispatched_at = COALESCE(%s, slack_dispatched_at),
                        updated_at = NOW()
                    WHERE thread_id = %s
                      AND status = 'PENDING_APPROVAL'
                    RETURNING *
                    """,
                    (
                        diagnosis,
                        proposed_action,
                        channel_id,
                        message_ts,
                        diagnosis_completed_at,
                        slack_dispatched_at,
                        thread_id,
                    ),
                )
                return cur.fetchone()

    def mark_failed(
        self,
        thread_id: str,
        reason: str,
        diagnosis: str | None = None,
        proposed_action: str | None = None,
    ) -> dict | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE incidents
                    SET status = 'FAILED',
                        remediation_output = %s,
                        diagnosis = COALESCE(%s, diagnosis),
                        proposed_action = COALESCE(%s, proposed_action),
                        remediation_completed_at = NOW(),
                        updated_at = NOW()
                    WHERE thread_id = %s
                      AND status IN ('PENDING_APPROVAL', 'EXECUTING')
                    RETURNING *
                    """,
                    (reason, diagnosis, proposed_action, thread_id),
                )
                return cur.fetchone()

    def claim_decision(
        self,
        thread_id: str,
        decision: Literal["approve", "reject"],
        user_id: str,
    ) -> dict | None:
        target_status = "EXECUTING" if decision == "approve" else "REJECTED"
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE incidents
                    SET status = %s,
                        approved_by = %s,
                        decision_at = NOW(),
                        updated_at = NOW()
                    WHERE thread_id = %s
                      AND status = 'PENDING_APPROVAL'
                      AND slack_message_ts IS NOT NULL
                      AND (expires_at IS NULL OR expires_at > NOW())
                    RETURNING *
                    """,
                    (target_status, user_id, thread_id),
                )
                return cur.fetchone()

    def complete_incident(
        self,
        thread_id: str,
        status: Literal["SUCCEEDED", "FAILED"],
        remediation_output: str,
        post_restart_stats: str | None = None,
    ) -> dict | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE incidents
                    SET status = %s,
                        remediation_output = %s,
                        post_restart_stats = %s,
                        remediation_completed_at = NOW(),
                        updated_at = NOW()
                    WHERE thread_id = %s
                    RETURNING *
                    """,
                    (status, remediation_output, post_restart_stats, thread_id),
                )
                return cur.fetchone()

    def resolve_by_fingerprint(self, fingerprint: str) -> dict | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE incidents
                    SET status = 'RESOLVED',
                        updated_at = NOW()
                    WHERE fingerprint = %s
                      AND status = 'PENDING_APPROVAL'
                    RETURNING *
                    """,
                    (fingerprint,),
                )
                return cur.fetchone()

    def expire_stale_incidents(self) -> list[dict]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE incidents
                    SET status = 'EXPIRED',
                        updated_at = NOW()
                    WHERE status = 'PENDING_APPROVAL'
                      AND expires_at IS NOT NULL
                      AND expires_at <= NOW()
                    RETURNING *
                    """
                )
                return list(cur.fetchall())

    def get_by_thread_id(self, thread_id: str) -> dict | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM incidents WHERE thread_id = %s",
                    (thread_id,),
                )
                return cur.fetchone()
