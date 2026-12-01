"""Public summaries of an admitted coding task and its persisted independent result."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal

from mgar_v3.domain import DomainError, digest
from mgar_v3.super_agent.source_coding_domain import within
from mgar_v3.super_agent.source_notification_domain import NotificationFacts
from mgar_v3.super_agent.source_notification_store import denied

if TYPE_CHECKING:
    from mgar_v3.coordination.engine import Connection, Engine
    from mgar_v3.super_agent.source_correlation import _Input

Row = dict[str, Any]
_MISSING = {
    "requirement-scope": "与本任务需求匹配的冻结回归",
    "baseline": "基线报告",
    "baseline-red": "原缺陷复现",
    "final": "最终树报告",
    "existing-regression": "原有回归",
    "target-behavior": "目标缺陷回归",
    "comparison": "两次运行的环境和用例比对",
    "environment": "隔离环境",
    "source": "固定代码树",
}


def current_result(conn: Connection, run: Row) -> Row | None:
    # A clean owner drain fences the Worker, not its already-recorded sealed tree.
    # A restarted Worker must instead present the recovery event for this exact epoch.
    row = conn.execute(
        "SELECT g.*,b.input_id FROM app.sa_group_repair_results g "
        "JOIN app.sa_coding_bindings b USING(project_id,run_id,coding_id,ticket_id) "
        "JOIN app.sa_coding_attempts a USING(project_id,run_id,coding_id,attempt_id) "
        "JOIN app.sa_scheduler_assignments s USING(project_id,run_id,assignment_id) "
        "JOIN app.runs r ON r.run_id=g.run_id AND r.ticket_id=g.ticket_id "
        "WHERE g.project_id=%s AND g.run_id=%s AND g.ticket_id=%s "
        "AND lower(g.repository)=lower(%s) AND b.state='admitted' "
        "AND a.attempt_id=(SELECT latest.attempt_id FROM app.sa_coding_attempts latest "
        "WHERE latest.coding_id=b.coding_id ORDER BY latest.created_at DESC,"
        "latest.attempt_id DESC LIMIT 1) AND ("
        "(g.execution_epoch=a.execution_epoch AND r.execution_epoch=g.execution_epoch) OR "
        "(r.status='paused' AND r.execution_epoch=g.execution_epoch+1 "
        "AND g.execution_epoch=a.execution_epoch AND s.state='released' "
        "AND s.reason_code='OWNER_DRAIN' AND s.quiescent_at IS NOT NULL AND EXISTS("
        "SELECT 1 FROM app.sa_coding_events e WHERE e.coding_id=g.coding_id "
        "AND e.attempt_id=g.attempt_id AND e.event_type='ATTEMPT_RESULT_RECORDED' "
        "AND e.details->>'tree_sha256'=g.final_tree_sha256 AND e.created_at<=s.fenced_at)) OR "
        "(r.status='paused' AND r.execution_epoch=g.execution_epoch AND "
        "g.execution_epoch=a.execution_epoch+1 AND s.state='released' AND s.quiescent_at "
        "IS NOT NULL AND s.reason_code IN ('PROCESS_RESTARTED','LEASE_EXPIRED') "
        "AND EXISTS(SELECT 1 FROM app.run_events e WHERE e.run_id=g.run_id AND "
        "e.kind='group_repair_recovered' AND e.safe_payload->>'attempt_id'=g.attempt_id::text "
        "AND e.safe_payload->>'epoch'=g.execution_epoch::text "
        "AND e.safe_payload->>'tree_sha256'=g.final_tree_sha256 "
        "AND e.safe_payload->>'operation_id' IS NOT NULL)))",
        (run["project_id"], run["run_id"], run["ticket_id"], run["repository"]),
    ).fetchone()
    if row and row["status"] in {"verified", "failed"}:
        scope = row["report"].get("matched_requirement_sha256")
        if not isinstance(scope, str) or not re.fullmatch(r"[a-f0-9]{64}", scope):
            from mgar_v3.super_agent.source_group_verifier import unmatched_requirement

            # Keep historical CAS links and source tree available for review.
            # A legacy independent report did not bind the frozen user requirement.
            return {**row, "status": "incomplete",
                    "report": {**row["report"], **unmatched_requirement()}}
    return row


def can_review(engine: Engine, conn: Connection, row: Row, source: _Input) -> bool:
    if "read_repository" not in source.definition.execution.capabilities:
        return False
    mandate = engine.source_coding.mandate(conn, row["coding_id"])
    if mandate.repository.repository != row["repository"].lower():
        return False
    try:
        roots = engine.source_coding._policy_paths(source, mandate)
    except DomainError:
        return False
    return all(within(path, roots) for path in mandate.grant.write_paths)


def result_summary(row: Row, *, reviewable: bool, public_origin: str | None) -> str:
    status = row["status"]
    if status == "verified":
        summary = "已验证，待审查。基线已复现，最终补丁和原有回归均通过。"
    elif status == "failed":
        summary = "独立回归未通过，补丁仍需修复。"
    else:
        summary = "补丁已生成，待独立验证。" if row["patch"] else "待独立验证。"
        checks = (row["report"] or {}).get("checks") or []
        missing = [
            _MISSING.get(item.get("requirement_id"), "独立验证记录")
            for item in checks
            if item.get("status") == "missing"
        ]
        summary += "缺少：" + "、".join(dict.fromkeys(missing or ["独立验证记录"])) + "。"
    if reviewable:
        lines = row["patch"].splitlines()
        # Count only unified diff hunk lines, excluding file headers.
        additions = deletions = 0
        in_hunk = False
        for line in lines:
            if line.startswith("diff --git "):
                in_hunk = False
            elif line.startswith("@@ "):
                in_hunk = True
            elif in_hunk:
                additions += int(line.startswith("+"))
                deletions += int(line.startswith("-"))
        if lines:
            summary += f" 补丁新增 {additions} 行，删除 {deletions} 行。"
        if status == "verified":
            path = "/source/coding/reviews/" + str(row["run_id"])
            summary += (
                "\n审查入口：" + public_origin + path
                if public_origin
                else "\n本机审查路径：" + path
            )
    return summary


def coding_facts(
    engine: Engine, conn: Connection, run: Row, kind: Literal["coding_admission", "coding_result"]
) -> NotificationFacts:
    binding = conn.execute(
        "SELECT coding_id,input_id,request_sha256 FROM app.sa_coding_bindings "
        "WHERE project_id=%s AND run_id=%s AND ticket_id=%s AND state='admitted'",
        (run["project_id"], run["run_id"], run["ticket_id"]),
    ).fetchone()
    if binding is None or run["repository"].lower() != engine.settings.repository.lower():
        raise denied("CODING_TASK_REQUIRED")
    cause = [kind, str(binding["coding_id"]), binding["request_sha256"]]
    if kind == "coding_admission":
        body = "已受理编码请求。可在原话题用任务号查询进度。"
    else:
        result = current_result(conn, run)
        if (
            result is None
            and conn.execute(
                "SELECT 1 FROM app.sa_scheduler_assignments WHERE project_id=%s AND run_id=%s "
                "AND execution_epoch=%s AND state='draining' AND reason_code='OWNER_DRAIN'",
                (run["project_id"], run["run_id"], run["execution_epoch"] - 1),
            ).fetchone()
        ):
            raise denied("DEFERRED", 429)
        if result is None:
            raise denied("CODING_RESULT_REQUIRED", 409)
        source = engine.source_correlations._input(conn, binding["input_id"])
        body = result_summary(
            result,
            reviewable=can_review(engine, conn, result, source),
            public_origin=engine.settings.web_public_origin,
        )
        cause.extend([result["request_sha256"], result["status"], digest(result["report"])])
    return NotificationFacts(
        run_id=run["run_id"],
        ticket_id=run["ticket_id"],
        execution_epoch=run["execution_epoch"],
        input_revision=run["input_revision"],
        thread_revision=run["thread_revision"],
        state=run["status"],
        content_class=kind,
        cause_sha256=digest(cause),
        coding_summary=body,
    )
