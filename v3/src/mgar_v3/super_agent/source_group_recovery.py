"""Finish a durably saved edit from the original, fenced Worker workspace."""

from __future__ import annotations

import fcntl
import os
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from uuid import UUID

from mgar_v3.domain import DomainError, digest
from mgar_v3.super_agent.source_coding_domain import within
from mgar_v3.super_agent.source_group_routing import group_context
from mgar_v3.super_agent.source_group_verifier import (
    current_requirement,
    evaluate_candidate,
    missing,
    repair_request,
    review_patch,
    save_result,
    unmatched_requirement,
)

if TYPE_CHECKING:
    from mgar_v3.coordination.engine import Connection, Row
    from mgar_v3.super_agent.source_coding_experiment import SourceCodingExperiment
    from mgar_v3.super_agent.source_coding_runtime import _Attempt


def committed_edit(
    session: _Attempt,
    operation: Row,
    tree: str,
    operation_receipt: str,
) -> None:
    """Commit the operation receipt and its recovery evidence in the same transaction."""
    core, request = session.core, session.request
    config = session.profile.repair_verifier
    with core.engine.transaction() as conn:
        mandate, _ = core.current(conn, session.bearer, request, tree_sha256=tree)
        session.journal._known(conn, operation, "ok", operation_receipt)
        if not conn.execute(
            "SELECT 1 FROM app.run_events WHERE run_id=%s AND kind='group_edit_saved' "
            "AND safe_payload->>'operation_id'=%s",
            (request.run_id, str(operation["operation_id"])),
        ).fetchone():
            _, context = group_context(core.engine, conn, mandate)
            core.engine._event(
                conn,
                request.run_id,
                "group_edit_saved",
                operation_id=str(operation["operation_id"]),
                attempt_id=str(session.journal.attempt_id),
                epoch=request.epoch,
                tree_sha256=tree,
                operation_receipt=operation_receipt,
                context_sha256=context,
                patch_sha256=sha256(review_patch(session.raw, mandate.grant).encode()).hexdigest(),
                verifier_freeze=digest(config.model_dump(mode="json")) if config else None,
                requirement_sha256=current_requirement(core, conn, mandate) if config else None,
            )


def _eligible(
    experiment: SourceCodingExperiment,
    conn: Connection,
    attempt_id: UUID,
) -> Row | None:
    engine = experiment.engine
    row = conn.execute(
        "SELECT a.*,b.ticket_id,b.input_id,s.queue_id,r.execution_epoch AS current_epoch,"
        "e.safe_payload AS edit FROM app.sa_coding_attempts a "
        "JOIN app.sa_coding_bindings b USING(project_id,coding_id,run_id) "
        "JOIN app.runs r USING(run_id,ticket_id) "
        "JOIN app.sa_scheduler_assignments s USING(assignment_id,run_id,project_id) "
        "CROSS JOIN LATERAL (SELECT safe_payload FROM app.run_events WHERE run_id=r.run_id "
        "AND kind='group_edit_saved' AND safe_payload->>'attempt_id'=a.attempt_id::text "
        "ORDER BY event_id DESC LIMIT 1) e "
        "JOIN app.sa_coding_operations o ON o.operation_id=(e.safe_payload->>'operation_id')::uuid "
        "AND o.attempt_id=a.attempt_id AND o.state='known' AND o.result_code='ok' "
        "AND o.result_sha256=e.safe_payload->>'operation_receipt' "
        "WHERE a.attempt_id=%s AND b.project_id=%s AND b.profile_sha256=%s "
        "AND b.state='admitted' AND r.status='paused' AND s.state='released' "
        "AND s.quiescence_sha256 IS NOT NULL AND s.reason_code IN ('PROCESS_RESTARTED',"
        "'LEASE_EXPIRED') AND r.execution_epoch=a.execution_epoch+1 "
        "AND NOT EXISTS (SELECT 1 FROM app.sa_coding_attempts next "
        "WHERE next.coding_id=a.coding_id "
        "AND next.execution_epoch>a.execution_epoch) "
        "AND NOT EXISTS (SELECT 1 FROM app.sa_group_repair_results g WHERE g.run_id=a.run_id)",
        (attempt_id, engine.settings.project_id, experiment.profile.profile_sha256),
    ).fetchone()
    if row is None:
        return None
    scheduler = engine.source_scheduler
    engine.source_coding._console(conn, experiment.cookie)
    scheduler._configuration(conn, active=True)
    if scheduler._usage(conn).slots:
        return None
    run = engine._run(conn, row["run_id"])
    queue = scheduler._queue_row(conn, row["queue_id"])
    engine.source_coding.source_authority(conn, run, queue)
    _, mandate = engine.source_coding._mandate(conn, row["run_id"])
    _, context = group_context(engine, conn, mandate)
    if context != row["edit"]["context_sha256"]:
        return None
    if experiment.runtime_profile.repair_verifier:
        row["requirement_sha256"] = current_requirement(engine.source_coding, conn, mandate)
    return row


def _recover(experiment: SourceCodingExperiment, attempt_id: UUID) -> dict[str, Any] | None:
    engine = experiment.engine
    with engine.transaction() as conn:
        row = _eligible(experiment, conn, attempt_id)
        if row is None:
            return None
        # Lease expiry can fence the assignment while the controller remains online.
        # Preserve the original dispatch IDs and reservations just as startup recovery does.
        if row["state"] in {"ready", "running"}:
            core = engine.source_coding
            core._fence(conn, core.binding(conn, row["coding_id"]), "LEASE_EXPIRED")
        for call in conn.execute(
            "UPDATE app.usage_calls SET status='unknown' WHERE run_id=%s AND status='reserved' "
            "RETURNING call_id",
            (row["run_id"],),
        ).fetchall():
            engine._event(conn, row["run_id"], "model_usage_unknown", call_id=str(call["call_id"]))
        unresolved = conn.execute(
            "SELECT 1 FROM app.usage_calls WHERE run_id=%s AND status IN ('reserved','unknown') "
            "UNION ALL SELECT 1 FROM app.sa_coding_operations WHERE attempt_id=%s "
            "AND state IN ('running','unknown') AND (kind='model' OR capability='write') LIMIT 1",
            (row["run_id"], attempt_id),
        ).fetchone()
    driver = experiment.runtime_profile.driver
    raw = experiment.registry.open_task_workspace(driver.registration, str(row["assignment_id"]))
    descriptor = os.open(raw.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        if any(not within(path, experiment.profile.grant.read_paths) for path in raw._baseline):
            raise DomainError("GROUP_RECOVERY_SCOPE", "Saved workspace exceeds the read scope", 403)
        snapshot = raw.snapshot()
        patch = review_patch(raw, experiment.profile.grant)
        edit = row["edit"]
        if (
            raw.manifest.task_id != str(row["assignment_id"])
            or snapshot.tree_hash != edit["tree_sha256"]
            or sha256(patch.encode()).hexdigest() != edit["patch_sha256"]
            or raw.manifest.baseline_hash != experiment.profile.repository.materialized_tree_sha256
        ):
            raise DomainError(
                "GROUP_RECOVERY_TREE", "Saved workspace differs from edit receipt", 409
            )
        registry = experiment.runtime_profile.repair_verifier
        config = registry.for_requirement(row["requirement_sha256"]) if registry else None
        report = missing("Independent verifier was not frozen before the original Worker edit")
        if unresolved:
            report = missing("Pending model cost or edit outcome requires reconciliation")
        elif registry and (
            row["requirement_sha256"] != edit.get("requirement_sha256")
            or config is None
        ):
            report = unmatched_requirement()
        elif (registry and config
              and digest(registry.model_dump(mode="json")) == edit["verifier_freeze"]):
            baseline = (
                config.state_root
                / str(row["run_id"])
                / str(row["coding_id"])
                / ("base-" + config.baseline_tree)
            )
            if baseline.is_dir():
                request = repair_request(
                    config,
                    ticket_id=row["ticket_id"],
                    run_id=row["run_id"],
                    coding_id=row["coding_id"],
                    epoch=row["current_epoch"],
                    tree=snapshot.tree_hash,
                )
                report = evaluate_candidate(config, baseline, snapshot, request,
                                            requirement=row["requirement_sha256"])
        with engine.transaction() as conn:
            current = _eligible(experiment, conn, attempt_id)
            if (
                current is None
                or current["edit"] != edit
                or current.get("requirement_sha256") != row.get("requirement_sha256")
                or current["current_epoch"] != row["current_epoch"]
                or raw.tree_hash() != snapshot.tree_hash
            ):
                return None
            save_result(
                conn,
                project_id=row["project_id"],
                run_id=row["run_id"],
                ticket_id=row["ticket_id"],
                coding_id=row["coding_id"],
                attempt_id=attempt_id,
                epoch=row["current_epoch"],
                tree=snapshot.tree_hash,
                repository=experiment.profile.repository.repository,
                patch=patch,
                report=report,
            )
            engine._event(
                conn,
                row["run_id"],
                "group_repair_recovered",
                operation_id=edit["operation_id"],
                attempt_id=str(attempt_id),
                epoch=row["current_epoch"],
                tree_sha256=snapshot.tree_hash,
            )
            engine.source_notifications.plan_coding_result(conn, row["run_id"])
        return {
            "run_id": row["run_id"],
            "ticket_id": row["ticket_id"],
            "coding_id": row["coding_id"],
            "input_id": row["input_id"],
            "epoch": row["current_epoch"],
            "changed": bool(patch),
            "verification": report["status"],
            "reason_code": "saved_edit_recovered",
            "business_task_completed": False,
        }
    finally:
        os.close(descriptor)


def recover_one(experiment: SourceCodingExperiment) -> dict[str, Any] | None:
    engine = experiment.engine
    with engine.transaction() as conn:
        candidates = conn.execute(
            "SELECT DISTINCT a.attempt_id FROM app.sa_coding_attempts a "
            "JOIN app.sa_coding_bindings b USING(project_id,coding_id,run_id) "
            "JOIN app.run_events e ON e.run_id=a.run_id AND e.kind='group_edit_saved' "
            "AND e.safe_payload->>'attempt_id'=a.attempt_id::text "
            "WHERE b.project_id=%s AND b.profile_sha256=%s AND b.state='admitted' "
            "AND NOT EXISTS (SELECT 1 FROM app.sa_group_repair_results g WHERE g.run_id=a.run_id) "
            "ORDER BY a.attempt_id",
            (engine.settings.project_id, experiment.profile.profile_sha256),
        ).fetchall()
    if candidates:
        engine.source_scheduler.maintain()
    for candidate in candidates:
        try:
            result = _recover(experiment, candidate["attempt_id"])
            if result is not None:
                return result
        except DomainError:
            # An obsolete grant/workspace cannot block a different original task.
            continue
    return None
