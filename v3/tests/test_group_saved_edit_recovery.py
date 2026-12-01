"""SIGKILL after the committed edit, then reopen the same task on a fresh Engine."""

import hashlib
import json
import os
import signal
import traceback
from multiprocessing import get_context

import httpx
import pytest
import sa22_coding_support as support
from sa13_runtime_support import BAD, GOOD
from sa22_group_verifier_support import LOCK, PYTHON, configure_verifier

from mgar_v3.coordination.engine import Engine
from mgar_v3.super_agent import source_group_recovery
from mgar_v3.super_agent.source_case_experiments import SourceCaseExperiments
from mgar_v3.super_agent.source_coding_experiment import SourceCodingExperiment
from mgar_v3.super_agent.source_coding_runtime import SourceCodingRuntime


@pytest.mark.skipif(not (LOCK.is_file() and PYTHON.is_file()), reason="requires pinned R03/Harness")
@pytest.mark.parametrize("lost_second_receipt", [False, True], ids=["saved", "unknown-charge"])
def test_saved_edit_survives_worker_sigkill_through_verified_delivery_plan(
    engine,
    tmp_path,
    monkeypatch,
    lost_second_receipt,
):
    configure_verifier(engine, tmp_path, monkeypatch)
    wire = tmp_path / "model-calls"
    holder = {}
    marker = tmp_path / "committed.json"

    def provider(request):
        with wire.open("a") as stream:
            stream.write("model call\n")
        if lost_second_receipt and marker.exists():
            os.kill(os.getpid(), signal.SIGKILL)
        edit = dict(
            path="src/calc.py",
            expected_sha256=hashlib.sha256(BAD.encode()).hexdigest(),
            content=GOOD,
        )
        call = {
            "id": "save-edit",
            "type": "function",
            "function": {
                "name": "apply_edits",
                "arguments": json.dumps({"expected_tree": holder["tree"], "edits": [edit]}),
            },
        }
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                    }
                ],
            },
        )

    env = support.coding_environment(
        engine,
        tmp_path,
        supplier_hook=provider,
        task_status=True,
        additional_topics=("Ot_Group",),
        native_thread_id="Ot_Group",
    )
    old = env.experiment
    target = old.submit(env.input_id)
    source = old.profile.repository
    holder["tree"] = source.materialized_tree_sha256
    # Each process starts a new PG session and installs the original operator configuration.
    # The child and restarting controller share no Engine connection or live Worker object.
    settings, storage = engine.settings, engine.artifacts
    runtime = old.runtime_profile
    engine.close()

    def start():
        fresh = Engine(settings, storage)
        fresh.source_ingress.cipher = engine.source_ingress.cipher
        fresh.source_coding.cipher = engine.source_coding.cipher
        runtime.driver.scheduler = fresh.source_scheduler
        fresh.source_scheduler.driver = runtime.driver
        fresh.source_coding.register_profile(old.profile)
        fresh.source_coding.runtime = SourceCodingRuntime(fresh.source_coding, runtime)
        for profile in engine.source_notifications._profiles.values():
            fresh.source_notifications.register_profile(profile)
        return fresh, SourceCaseExperiments(
            fresh,
            {},
            SourceCodingExperiment(
                fresh, old.cookie, old.profile, runtime, old.registry, old.artifacts
            ),
        )

    def kill_worker():
        try:
            fresh, manager = start()
            saved = source_group_recovery.committed_edit

            def kill(session, operation, tree, receipt):
                saved(session, operation, tree, receipt)
                assert fresh.connection.info.transaction_status.name == "IDLE"
                marker.write_text(
                    json.dumps(
                        {
                            "run_id": str(session.request.run_id),
                            "operation_id": str(operation["operation_id"]),
                            "tree": tree,
                            "epoch": session.request.epoch,
                        }
                    )
                )
                if not lost_second_receipt:
                    os.kill(os.getpid(), signal.SIGKILL)

            source_group_recovery.committed_edit = kill
            manager.run_one()
            raise AssertionError("Did not reach the committed edit")
        except Exception:
            (tmp_path / "child-failure").write_text(traceback.format_exc())
            raise

    worker = get_context("fork").Process(target=kill_worker)
    worker.start()
    worker.join(180)
    if worker.is_alive():
        worker.kill()
        worker.join()
        pytest.fail("Timed out before edit was saved")
    failure = tmp_path / "child-failure"
    assert worker.exitcode == -signal.SIGKILL, failure.read_text() if failure.exists() else None
    edit = json.loads(marker.read_text())
    fresh, manager = start()
    try:
        with fresh.transaction() as conn:
            ledger = conn.execute(
                "SELECT * FROM app.usage_calls WHERE run_id=%s ORDER BY step_key",
                (target["run_id"],),
            ).fetchall()
            assert len(ledger) == 1 + lost_second_receipt and ledger[0]["status"] == "known"
            if lost_second_receipt:
                assert ledger[1]["status"] == "reserved" and ledger[1]["reserved_micros"] > 0
                ledger[1]["status"] = "unknown"
        fresh.recover()
        recovered = manager.run_one()
        assert recovered and recovered["run_id"] == target["run_id"]
        assert str(recovered["run_id"]) == edit["run_id"]
        assert recovered["epoch"] == edit["epoch"] + 1
        assert recovered["verification"] == ("incomplete" if lost_second_receipt else "verified")
        assert manager.run_one() is None
        assert wire.read_text().splitlines() == ["model call"] * len(ledger)
        with fresh.transaction() as conn:
            assert (
                conn.execute(
                    "SELECT * FROM app.usage_calls WHERE run_id=%s ORDER BY step_key",
                    (target["run_id"],),
                ).fetchall()
                == ledger
            )
            result = conn.execute(
                "SELECT * FROM app.sa_group_repair_results WHERE run_id=%s", (target["run_id"],)
            ).fetchone()
            assert (
                "return sum(values)" in result["patch"]
                and result["final_tree_sha256"] == edit["tree"]
            )
            if lost_second_receipt:
                assert conn.execute(
                    "SELECT state FROM app.sa_coding_operations WHERE kind='model' "
                    "AND usage_call_id=%s",
                    (ledger[1]["call_id"],),
                ).fetchall() == [{"state": "unknown"}]
            else:
                assert result["report"]["request"]["ticket_id"] == str(target["ticket_id"])
                assert result["report"]["request"]["execution_epoch"] == recovered["epoch"]
            assert conn.execute(
                "SELECT content_class FROM app.sa_notification_intents WHERE run_id=%s "
                "ORDER BY created_at",
                (target["run_id"],),
            ).fetchall() == [
                {"content_class": "coding_admission"},
                {"content_class": "coding_result"},
            ]
            assert (
                conn.execute(
                    "SELECT state FROM app.sa_coding_operations WHERE operation_id=%s",
                    (edit["operation_id"],),
                ).fetchone()["state"]
                == "known"
            )
    finally:
        fresh.close()
        env.close()
