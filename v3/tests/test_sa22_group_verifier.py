"""Independent group results traverse the coding worker, held Engine and separate Harness."""

from uuid import uuid4

import pytest
import sa22_coding_support as support
from sa06_support import payload, signed
from sa22_group_verifier_support import LOCK, PYTHON, configure_verifier

from mgar_v3.domain import DomainError, digest
from mgar_v3.super_agent.source_group_verifier import save_result


@pytest.mark.skipif(not (LOCK.is_file() and PYTHON.is_file()),
                    reason="requires built R03 lock and a separate installed Harness")
@pytest.mark.parametrize("independent,unrelated", [(False, False), (True, False), (True, True)],
                         ids=["worker-only", "independent", "unrelated-requirement"])
def test_workspace_bound_group_result(engine, tmp_path, monkeypatch, independent, unrelated):
    configure_verifier(engine, tmp_path, monkeypatch, independent)
    env = support.coding_environment(
        engine, tmp_path, task_status=independent,
        additional_topics=("Ot_Group",) if independent else (),
        native_thread_id="Ot_Group" if independent else None,
    )
    try:
        identifier = env.input_id
        if unrelated:
            # Same repo, Worker, final patch and existing tests; only the original task differs.
            message = payload(message_id="Om-Unrelated-" + uuid4().hex,
                              body="请修复 src/calc.py 中货币金额格式化丢失小数位的问题 @_user_1")
            message["event"]["message"]["thread_id"] = "Ot_Group"
            received = env.runtime.receive(signed(env.source, message))
            assert received.disposition == "accepted"
            identifier = received.input_ids[0]
        target = env.experiment.submit(identifier)
        try:
            result = env.experiment.run_one()
        except DomainError as exc:
            with engine.transaction() as conn:
                assignment = conn.execute(
                    "SELECT state,reason_code FROM app.sa_scheduler_assignments WHERE run_id=%s",
                    (target["run_id"],),
                ).fetchone()
            pytest.fail(f"Worker boundary {exc.code}, assignment {assignment}")

        assert result["run_id"] == target["run_id"]
        status = "verified" if independent and not unrelated else "incomplete"
        assert result["verification"] == status, result.get("independent_evidence")
        with engine.transaction() as conn:
            row = conn.execute("SELECT * FROM app.sa_group_repair_results WHERE run_id=%s",
                               (result["run_id"],)).fetchone()
        assert row["final_tree_sha256"] == result["tree_after"]
        assert row["status"] == status and row["ticket_id"] == target["ticket_id"]
        assert "return sum(values)" in row["patch"]
        with open(result["artifact_directory"] + "/patch.diff") as delivery:
            assert delivery.read() == row["patch"]
        report = row["report"]
        if independent:
            with engine.transaction() as conn:
                notices = conn.execute(
                    "SELECT i.content_class,a.payload FROM app.sa_notification_intents i "
                    "JOIN app.actions a USING(action_id) WHERE i.run_id=%s ORDER BY i.created_at",
                    (target["run_id"],),
                ).fetchall()
            assert [n["content_class"] for n in notices] == ["coding_admission", "coding_result"]
            if unrelated:
                assert report["checks"][0]["requirement_id"] == "requirement-scope"
                assert "与本任务需求匹配的冻结回归" in notices[1]["payload"]["body"]
                assert "已验证，待审查" not in notices[1]["payload"]["body"]
                return
            assert "已验证，待审查" in notices[1]["payload"]["body"]
            assert f"/source/coding/reviews/{target['run_id']}" in notices[1]["payload"]["body"]
            assert report["request"]["final_tree"] == result["tree_after"]
            assert report["request"]["ticket_id"] == str(target["ticket_id"])
            assert all(len(report[key]) == 64 for key in ("baseline_ref", "final_ref"))
        else:
            assert report["checks"][0]["status"] == "missing"
    finally:
        env.close()


def test_old_verified_result_cannot_be_committed_for_a_new_tree():
    run, ticket, coding = uuid4(), uuid4(), uuid4()
    old = {"run_id": str(run), "ticket_id": str(ticket), "coding_id": str(coding),
           "repository": "example/test", "execution_epoch": 1, "final_tree": "a" * 64}
    with pytest.raises(DomainError) as caught:
        save_result(None, project_id="demo", run_id=run, ticket_id=ticket, coding_id=coding,
                    attempt_id=uuid4(), epoch=2, tree="b" * 64, repository="example/test",
                    patch="new change", report={"status": "verified", "request": old,
                                               "request_sha256": digest(old)})
    assert caught.value.code == "GROUP_REPAIR_STALE_RESULT"
