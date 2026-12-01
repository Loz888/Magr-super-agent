"""Two Feishu topics can share a worker profile without sharing a receipt or charge."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sa06_support import CHAT_ID, SENDER_ID, payload, signed
from sa13_runtime_support import GOOD
from sa22_coding_support import coding_environment
from sa22_group_verifier_support import LOCK, PYTHON, configure_verifier

from mgar_v3.effects.dispatcher import Dispatcher
from mgar_v3.super_agent.source_case_experiments import SourceCaseExperiments
from mgar_v3.super_agent.source_feishu_channel import FeishuNotificationTransport


@pytest.mark.skipif(
    not (LOCK.is_file() and PYTHON.is_file()),
    reason="requires built R03 lock and separate installed Harness",
)
def test_two_senders_interleaved_admission_worker_and_lost_ack(engine, tmp_path, monkeypatch):
    second_sender = "Ou_Second-Group-User"
    configure_verifier(engine, tmp_path, monkeypatch)
    edits = {}
    env = coding_environment(
        engine,
        tmp_path,
        task_status=True,
        edit_for_input=lambda input_id: edits[input_id],
        additional_topics=("Ot_First", "Ot_Second"),
        additional_senders=(second_sender,),
        native_thread_id="Ot_First",
    )
    edits[env.input_id] = GOOD
    manager = SourceCaseExperiments(engine, {}, env.experiment)
    entered, resume, claimed, delivered = Event(), Event(), Event(), Event()
    claim = engine.source_scheduler.claim

    def held_claim(*args, **kwargs):
        entered.set()
        assert resume.wait(20)
        assignment = claim(*args, **kwargs)
        claimed.set()
        assert delivered.wait(30)
        return assignment

    monkeypatch.setattr(engine.source_scheduler, "claim", held_claim)
    try:
        first = manager.admit(env.input_id)
        second_message = payload(
            sender=second_sender, message_id="Om_Second", body="请修复 src/calc.py 的错误 @_user_1"
        )
        second_message["event"]["message"]["thread_id"] = "Ot_Second"
        delivery = signed(env.source, second_message)
        with ThreadPoolExecutor(max_workers=1) as executor:
            worker = executor.submit(manager.run_one)
            try:
                assert entered.wait(10)
                receipt = env.runtime.receive(delivery)
                (second_input,) = receipt.input_ids
                edits[second_input] = GOOD.replace("sum(values)", "sum(values, start=0)")
                answer = manager(second_input)
                second = manager.admit(second_input)
                assert str(second["ticket_id"]) in answer and str(first["ticket_id"]) not in answer
                assert second["ticket_id"] != first["ticket_id"]
                replay = env.runtime.receive(delivery)
                assert replay.input_ids == receipt.input_ids
                assert manager(replay.input_ids[0]) == answer
                assert not env.requests
                with engine.transaction() as conn:
                    rows = conn.execute(
                        "SELECT b.ticket_id,b.run_id,b.profile_sha256,"
                        "i.metadata->'event'->'source_thread'->>'conversation_id' AS chat,"
                        "i.metadata->'event'->'source_thread'->>'native_thread_id' AS topic,"
                        "i.sender_ref->>'actor_id' AS sender FROM app.sa_coding_bindings b "
                        "JOIN app.source_ingress_inputs i "
                        "USING(input_id,source_instance_id,project_id)"
                    ).fetchall()
                    assert {
                        (r["chat"], r["topic"], r["sender"], r["run_id"], r["ticket_id"])
                        for r in rows
                    } == {
                        (CHAT_ID, "Ot_First", SENDER_ID, first["run_id"], first["ticket_id"]),
                        (
                            CHAT_ID,
                            "Ot_Second",
                            second_sender,
                            second["run_id"],
                            second["ticket_id"],
                        ),
                    }
                    assert len({r["profile_sha256"] for r in rows}) == 1
                    assert (
                        conn.execute("SELECT count(*) AS n FROM app.sa_scheduler_queue").fetchone()[
                            "n"
                        ]
                        == 2
                    )
            finally:
                resume.set()
            try:
                assert claimed.wait(30)
                dispatcher = Dispatcher(
                    engine, FeishuNotificationTransport(engine.source_notifications)
                )
                assert {dispatcher.tick(), dispatcher.tick()} == {
                    first["action_id"],
                    second["action_id"],
                }
                sends = [
                    call
                    for call in env.conversation.platform_calls
                    if call["path"].endswith("/reply")
                ]
                assert len(sends) == 2
                for call in sends:
                    ticket = (
                        second["ticket_id"] if "/Om_Second/" in call["path"] else first["ticket_id"]
                    )
                    assert (
                        call["body"]["reply_in_thread"]
                        and str(ticket) in json.loads(call["body"]["content"])["text"]
                    )
            finally:
                delivered.set()
            completed = worker.result()
        assert completed["input_id"] == env.input_id and completed["run_id"] == first["run_id"]
        assert completed["verification"] == "verified", completed.get("independent_evidence")
        assert dispatcher.tick() is not None
        other = manager.run_one()
        assert other["input_id"] == second_input and other["run_id"] == second["run_id"]
        assert other["verification"] == "verified", other.get("independent_evidence")
        assert completed["changed"] and other["changed"]
        assert dispatcher.tick() is not None
        sends = [
            call for call in env.conversation.platform_calls if call["path"].endswith("/reply")
        ]
        assert len(sends) == 4
        for call in sends[2:]:
            target = second if "/Om_Second/" in call["path"] else first
            text = json.loads(call["body"]["content"])["text"]
            assert call["body"]["reply_in_thread"] and str(target["ticket_id"]) in text
            assert (
                "已验证，待审查" in text
                and "/source/coding/reviews/" + str(target["run_id"]) in text
            )
        assert len({call["path"] for call in sends[2:]}) == 2
        assert manager(replay.input_ids[0]) == answer and manager.run_one() is None
        with engine.transaction() as conn:
            results = conn.execute(
                "SELECT g.*,e.safe_payload->>'patch_sha256' AS diff_sha256 "
                "FROM app.sa_group_repair_results g JOIN app.run_events e USING(run_id) "
                "WHERE e.kind='source_trial_artifact_available' ORDER BY run_id"
            ).fetchall()
            assert len(results) == 2
            for result in results:
                target = first if result["run_id"] == first["run_id"] else second
                evidence = result["report"]
                assert result["status"] == "verified" and result["ticket_id"] == target["ticket_id"]
                assert evidence["request"]["coding_id"] == str(target["coding_id"])
                assert evidence["request"]["run_id"] == str(target["run_id"])
                assert evidence["request"]["final_tree"] == result["final_tree_sha256"]
                assert len(evidence["final_ref"]) == len(evidence["baseline_ref"]) == 64
                assert result["diff_sha256"] == hashlib.sha256(result["patch"].encode()).hexdigest()
            assert len({r["final_tree_sha256"] for r in results}) == 2
            assert len({r["diff_sha256"] for r in results}) == 2
            assert len({r["report"]["final_ref"] for r in results}) == 2
            calls = conn.execute(
                "SELECT run_id,count(*) AS n,sum(settled_micros) AS paid,"
                "bool_and(status='known') AS settled FROM app.usage_calls GROUP BY run_id"
            ).fetchall()
            assert {r["run_id"] for r in calls} == {first["run_id"], second["run_id"]}
            assert sum(r["n"] for r in calls) == len(env.requests)
            assert all(r["paid"] > 0 and r["settled"] for r in calls)
            assert (
                conn.execute("SELECT count(*) AS n FROM app.sa_scheduler_assignments").fetchone()[
                    "n"
                ]
                == 2
            )
    finally:
        resume.set()
        delivered.set()
        env.close()
