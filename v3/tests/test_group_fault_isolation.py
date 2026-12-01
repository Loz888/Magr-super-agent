"""An accepted model request with a lost reply retains its own cost, then frees one slot."""

import hashlib
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

import httpx
import pytest
from sa06_support import payload, signed
from sa22_coding_support import coding_environment

from mgar_v3.domain import DomainError
from mgar_v3.super_agent.source_coding_domain import CodingCancelRequest
from mgar_v3.super_agent.source_trial_status import reply


def test_revoked_unknown_call_does_not_hold_other_topics_slot(engine, tmp_path):
    accepted = []
    original = {}
    second_sender = "Ou_Group-Fault-B"

    class DropReceipt(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            accepted.append(hashlib.sha256(raw).hexdigest())
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), DropReceipt)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = None
    try:
        with httpx.Client(trust_env=False, timeout=5) as peer:

            def supplier(request):
                with engine.transaction() as conn:
                    [active] = conn.execute(
                        "SELECT b.run_id,b.coding_id,b.revision,a.execution_epoch "
                        "FROM app.sa_coding_bindings b JOIN app.sa_scheduler_assignments a "
                        "USING(project_id,run_id) WHERE a.state='active'"
                    ).fetchall()
                if active["run_id"] != first["run_id"]:
                    return None  # Use the ordinary controlled repair for B.
                assert not accepted
                with engine.transaction() as conn:
                    [call] = conn.execute(
                        "SELECT c.call_id,c.reserved_micros,o.operation_id FROM app.usage_calls c "
                        "JOIN app.sa_coding_operations o ON o.usage_call_id=c.call_id "
                        "WHERE c.run_id=%s AND o.state='running'",
                        (active["run_id"],),
                    ).fetchall()
                    original.update(call)
                try:
                    return peer.post(
                        f"http://127.0.0.1:{server.server_port}/completions",
                        content=request.content,
                    )
                except httpx.RemoteProtocolError:
                    # The server consumed A's complete bytes. Revoke only A before the
                    # absent response reaches the model adapter; B's policy remains current.
                    assert accepted == [hashlib.sha256(request.content).hexdigest()]
                    assert env is not None
                    engine.source_coding.cancel(
                        env.source.cookie,
                        CodingCancelRequest(
                            request_id=uuid4(),
                            run_id=active["run_id"],
                            coding_id=active["coding_id"],
                            expected_revision=active["revision"],
                            expected_epoch=active["execution_epoch"],
                            review_ref="A-only-cancel-after-provider-acceptance",
                        ),
                    )
                    raise

            env = coding_environment(
                engine,
                tmp_path,
                task_status=True,
                supplier_hook=supplier,
                additional_senders=(second_sender,),
                additional_topics=("Ot_A", "Ot_B"),
                native_thread_id="Ot_A",
            )
            second_message = payload(
                sender=second_sender,
                message_id="Om_FaultB",
                body="请修复 src/calc.py 总和计算 @_user_1",
            )
            second_message["event"]["message"]["thread_id"] = "Ot_B"
            (second_input,) = env.runtime.receive(signed(env.source, second_message)).input_ids
            first = env.experiment.submit(env.input_id)
            second = env.experiment.submit(second_input)
            assert second["ticket_id"] != first["ticket_id"]
            with pytest.raises(DomainError):
                env.experiment.run_one()
            completed = env.experiment.run_one()
            assert completed["input_id"] == second_input and completed["changed"]
            assert (
                completed["run_id"] == second["run_id"]
                and completed["ticket_id"] == second["ticket_id"]
            )
            assert env.experiment.run_one() is None

            with engine.transaction() as conn:
                [a_call] = conn.execute(
                    "SELECT call_id,status,reserved_micros,settled_micros FROM app.usage_calls "
                    "WHERE run_id=%s",
                    (first["run_id"],),
                ).fetchall()
                assert a_call["status"] == "unknown" and a_call["settled_micros"] is None
                assert a_call["call_id"] == original["call_id"]
                assert a_call["reserved_micros"] == original["reserved_micros"] > 0
                operations = conn.execute(
                    "SELECT operation_id,kind,state,capability FROM app.sa_coding_operations "
                    "WHERE run_id=%s AND (kind='model' OR capability='write')",
                    (first["run_id"],),
                ).fetchall()
                assert [(o["operation_id"], o["kind"], o["state"]) for o in operations] == [
                    (original["operation_id"], "model", "unknown")
                ]
                assert (
                    conn.execute(
                        "SELECT state FROM app.sa_coding_bindings WHERE coding_id=%s",
                        (first["coding_id"],),
                    ).fetchone()["state"]
                    == "revoked"
                )
                [work] = conn.execute(
                    "SELECT ticket_id,patch,status FROM app.sa_group_repair_results "
                    "WHERE run_id IN (%s,%s)",
                    (first["run_id"], second["run_id"]),
                ).fetchall()
                assert (
                    work["ticket_id"] == second["ticket_id"]
                    and "return sum(values)" in work["patch"]
                )
                source = engine.source_correlations._input(conn, second_input)
                assert "补丁已生成" in reply(
                    engine, conn, env.source.cookie, source, str(second["ticket_id"])
                )
                slots = conn.execute(
                    "SELECT run_id,state,quiescent_at,released_at,created_at "
                    "FROM app.sa_scheduler_assignments ORDER BY created_at"
                ).fetchall()
                assert [row["run_id"] for row in slots] == [first["run_id"], second["run_id"]]
                assert all(row["state"] == "released" and row["quiescent_at"] for row in slots)
                assert slots[0]["released_at"] <= slots[1]["created_at"]
                b_calls = conn.execute(
                    "SELECT status,settled_micros FROM app.usage_calls WHERE run_id=%s",
                    (second["run_id"],),
                ).fetchall()
                assert b_calls and all(
                    c["status"] == "known" and c["settled_micros"] > 0 for c in b_calls
                )
                assert len(accepted) == 1 and len(env.requests) == 1 + len(b_calls)
    finally:
        if env is not None:
            env.close()
        server.shutdown()
        server.server_close()
        thread.join(5)
