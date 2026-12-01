"""A read-only, single-statement snapshot for one group source and project."""

from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

if TYPE_CHECKING:
    from mgar_v3.coordination.engine import Engine


def group_diagnostics(
    engine: "Engine", source_id: UUID, mode: Literal["shadow", "active"]
) -> dict[str, Any]:
    with engine.transaction() as conn:
        row = conn.execute(
            """
            WITH scope(project_id, source_instance_id) AS (VALUES (%s::text, %s::uuid)),
            latest_route AS (
                SELECT r.created_at, extract(epoch FROM r.created_at-i.received_at) AS seconds
                FROM scope JOIN app.sa_group_routes r USING (project_id,source_instance_id)
                JOIN app.source_ingress_inputs i USING (project_id,source_instance_id,input_id)
                WHERE r.mode=%s ORDER BY r.created_at DESC,r.input_id LIMIT 1
            ), queued AS (
                SELECT count(*) AS queued,
                       extract(epoch FROM statement_timestamp()-min(q.enqueued_at)) AS oldest
                FROM scope JOIN app.sa_scheduler_queue q USING (project_id,source_instance_id)
                WHERE q.state='queued'
            ), model_cost AS (
                SELECT count(*) FILTER (WHERE c.status='unknown') AS unknown_calls,
                       coalesce(sum(c.reserved_micros)
                           FILTER (WHERE c.status='unknown'),0)::bigint AS unknown_micros,
                       coalesce(sum(c.reserved_micros),0)::bigint AS outstanding_micros
                FROM app.usage_calls c
                WHERE c.status IN ('reserved','unknown') AND EXISTS (
                    SELECT 1 FROM scope JOIN app.sa_coding_bindings b
                    USING (project_id,source_instance_id) WHERE b.run_id=c.run_id
                )
            ), intents AS (
                SELECT i.action_id FROM scope JOIN app.sa_notification_intents i
                USING (project_id,source_instance_id)
            ), replies AS (
                SELECT count(*) FILTER (WHERE o.status IN ('ready','dispatching')) AS pending,
                       count(*) FILTER (WHERE o.status='failed') AS failed,
                       count(*) FILTER (WHERE o.status='outcome_unknown') AS unknown
                FROM intents JOIN app.outbox o USING (action_id)
            ), last_failure AS (
                SELECT observed_at, code FROM (
                    SELECT r.observed_at, coalesce(a.reason_code, r.outcome) AS code
                    FROM intents JOIN app.sa_notification_receipts r USING (action_id)
                    JOIN app.actions a USING (action_id)
                    WHERE r.outcome IN ('rejected','unknown')
                    UNION ALL
                    SELECT e.created_at,e.reason_code
                    FROM scope JOIN app.sa_notification_events e
                    USING (project_id,source_instance_id)
                    WHERE e.kind IN ('blocked','recovered')
                ) failures ORDER BY observed_at DESC,code LIMIT 1
            )
            SELECT statement_timestamp() AS observed_at, queued.*, model_cost.*, replies.*,
                   (SELECT seconds FROM latest_route)::float8 AS received_to_routed_seconds,
                   (SELECT created_at FROM latest_route) AS last_routed_at,
                   (SELECT code FROM last_failure) AS latest_reply_failure_code,
                   (SELECT observed_at FROM last_failure) AS latest_reply_failure_at
            FROM queued,model_cost,replies
            """,
            (engine.settings.project_id, source_id, mode),
        ).fetchone()
        assert row is not None
        return {
            "observed_at": row["observed_at"],
            "ingress": {
                "last_routed_at": row["last_routed_at"],
                "received_to_routed_seconds": row["received_to_routed_seconds"],
            },
            "queue": {
                "queued": row["queued"],
                "oldest_wait_seconds": float(row["oldest"]) if row["oldest"] is not None else None,
            },
            "coding_model": {
                "unknown_calls": row["unknown_calls"],
                "unknown_reserved_micros": row["unknown_micros"],
                "outstanding_reserved_micros": row["outstanding_micros"],
            },
            "replies": {
                "pending": row["pending"],
                "failed": row["failed"],
                "unknown": row["unknown"],
                "latest_failure_code": row["latest_reply_failure_code"],
                "latest_failure_at": row["latest_reply_failure_at"],
            },
        }
