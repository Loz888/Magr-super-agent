"""Read a saved group repair under current repository and original source authority."""

import json
from typing import Any
from uuid import UUID

from mgar_v3.coordination.engine import Engine
from mgar_v3.domain import DomainError
from mgar_v3.super_agent.source_group_replies import can_review, current_result
from mgar_v3.super_agent.source_recall_access import RecallAccess, RecallCaller
from mgar_v3.super_agent.source_recall_rules import denied
from mgar_v3.super_agent.source_recall_store import RecallStore
from mgar_v3.super_agent.source_review_readers import ReviewReader


def _text(result: dict[str, Any]) -> str:
    return (
        f"任务 {result['ticket_id']}\nRun {result['run_id']}\n仓库 {result['repository']}\n"
        f"最终代码树 {result['final_tree_sha256']}\n独立验证 {result['status']}\n\n"
        + json.dumps(result["report"], ensure_ascii=False, indent=2)
        + "\n\n"
        + str(result["patch"])
    )


def repair_review(engine: Engine, cookie: str, run_id: UUID) -> str:
    with engine.transaction() as conn:
        access = RecallAccess(engine, conn, RecallCaller("owner", cookie))
        run, _ = RecallStore(access)._run(run_id, content=True)
        result = current_result(conn, run)
        if result is None or not can_review(
            engine, conn, result, access.source(result["input_id"])
        ):
            raise denied()
        access.check()
        return _text(result)


def requester_review(engine: Engine, reader: ReviewReader, run_id: UUID) -> str:
    if (
        reader.project_id != engine.settings.project_id
        or reader.repository != engine.settings.repository.lower()
    ):
        raise denied()
    with engine.transaction() as conn:
        binding = conn.execute(
            "SELECT input_id FROM app.sa_coding_bindings WHERE run_id=%s AND project_id=%s "
            "AND source_instance_id=%s AND identity_id=%s AND state='admitted'",
            (run_id, reader.project_id, reader.source_instance_id, reader.identity_id),
        ).fetchone()
        if binding is None:
            raise denied()
        try:
            source = engine.source_correlations._input(conn, binding["input_id"])
            thread = source.item.event.source_thread
            roles, _ = engine.source_policies._roles(conn, source.item.event.sender, thread, None)
            run = engine._run(conn, run_id)
            if (
                "requester" not in roles
                or source.row["identity_id"] != reader.identity_id
                or thread.scope.source_instance_id != reader.source_instance_id
                or thread.scope.source_kind != "feishu"
                or run["repository"].lower() != reader.repository
            ):
                raise denied()
            result = current_result(conn, run)
            if result is None or not can_review(engine, conn, result, source):
                raise denied()
        except DomainError:
            # All nonexistent, expired and out-of-scope tasks share the same response.
            raise denied() from None
        return _text(result)
