"""Route two distinct repairs to their own frozen probes across a real Worker restart."""

import hashlib
import json
import os
import secrets
import signal
import traceback
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context

import httpx
import pytest
import sa22_coding_support as support
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sa06_support import payload, signed
from sa22_group_verifier_support import (
    FIRST_REQUEST,
    LOCK,
    PYTHON,
    configure_verifier,
)

from mgar_v3.coordination.engine import Engine
from mgar_v3.effects.dispatcher import Dispatcher
from mgar_v3.super_agent import source_group_recovery
from mgar_v3.super_agent.source_case_experiments import SourceCaseExperiments
from mgar_v3.super_agent.source_coding_api import register
from mgar_v3.super_agent.source_coding_experiment import SourceCodingExperiment
from mgar_v3.super_agent.source_coding_runtime import SourceCodingRuntime
from mgar_v3.super_agent.source_feishu_channel import FeishuNotificationTransport
from mgar_v3.super_agent.source_group_routing import route_group_input
from mgar_v3.super_agent.source_group_verifier import (
    FrozenRepairProbe,
    RepairVerifierConfig,
    requirement_sha256,
)

RANGE_REQUEST = "请修复闭区间结果遗漏结束值的问题，保留递增顺序 @_user_1"
SOURCE = (
    "def total(values):\n    return sum(values) - 2\n\n\n"
    "def inclusive_range(start, end):\n    return list(range(start, end))\n"
)
SMOKE = """import sys, unittest
sys.path.insert(0, '..')
from src.calc import total, inclusive_range
class Smoke(unittest.TestCase):
    def test_total_returns_integer(self):
        self.assertIsInstance(total([2, 3]), int)
    def test_descending_interval_is_empty(self):
        self.assertEqual(inclusive_range(4, 2), [])
"""
RANGE_PROBE = """import hashlib,json,subprocess,sys
from pathlib import Path
child = subprocess.run([sys.executable, '-I', '-B', '-c',
    "import sys;sys.path.append('/workspace');from src.calc import inclusive_range;"
    "print(inclusive_range(2,4))"],
    capture_output=True,timeout=10)
state = 'error'
if child.returncode == 0 and not child.stderr:
    state = {b'[2, 3]\\n':'assertion_failed',b'[2, 3, 4]\\n':'passed'}.get(child.stdout,'error')
print('HARNESS_PUBLIC_PROBE_V1 '+json.dumps({'plan_id':'inclusive-range',
    'asset_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    'cases':[{'id':'includes-end','status':state}]}))
sys.exit(0 if state=='passed' else 1)
"""


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


RANGE = FrozenRepairProbe(
    probe_asset_sha256=sha(RANGE_PROBE),
    probe_id="inclusive-range",
    case_ids=("includes-end",),
    expected_failure_id="includes-end",
    requirement_sha256s=(requirement_sha256(RANGE_REQUEST),),
)


def test_legacy_profile_bytes_and_unambiguous_probe_selection(tmp_path):
    common = dict(
        python=tmp_path,
        harness_checkout=tmp_path,
        state_root=tmp_path,
        probe_root=tmp_path,
        image_lock=tmp_path,
        repository="example/test",
        base_commit="a" * 40,
        baseline_tree="b" * 64,
        super_agent_commit="c" * 40,
        harness_commit="d" * 40,
        image_id="sha256:" + "1" * 64,
        existing_tests_hash="2" * 64,
        probe_asset_sha256="3" * 64,
        probe_id="sums",
        case_ids=("one",),
        expected_failure_id="one",
        requirement_sha256s=(requirement_sha256(FIRST_REQUEST),),
    )
    previous = RepairVerifierConfig(**common)
    assert "additional_probes" not in previous.model_dump(mode="json")
    current = RepairVerifierConfig(**common, additional_probes=(RANGE,))
    assert current.for_requirement(requirement_sha256(FIRST_REQUEST)).probe_id == "sums"
    assert current.for_requirement(requirement_sha256(RANGE_REQUEST)).probe_id == "inclusive-range"
    assert current.for_requirement(requirement_sha256("请修复另外一个问题")) is None
    for hashes in ((), common["requirement_sha256s"]):
        ambiguous = RANGE.model_copy(update={"requirement_sha256s": hashes})
        with pytest.raises(ValidationError, match="exclusively assigned"):
            RepairVerifierConfig(**common, additional_probes=(ambiguous,))


def reopen(original, env):
    fresh = Engine(original.settings, original.artifacts)
    fresh.source_ingress.cipher = original.source_ingress.cipher
    fresh.source_coding.cipher = original.source_coding.cipher
    old = env.experiment
    runtime = old.runtime_profile
    runtime.driver.scheduler = fresh.source_scheduler
    fresh.source_scheduler.driver = runtime.driver
    fresh.source_coding.register_profile(old.profile)
    fresh.source_coding.runtime = SourceCodingRuntime(fresh.source_coding, runtime)
    for profile in original.source_notifications._profiles.values():
        channel = type(profile.channel)(fresh, profile.scope, lambda: env.source.secrets)
        fresh.source_notifications.register_profile(replace(profile, channel=channel))
    restored = SourceCodingExperiment(
        fresh, old.cookie, old.profile, runtime, old.registry, old.artifacts
    )
    return fresh, SourceCaseExperiments(fresh, {}, restored)


def view_as_members(engine, rows, tmp_path, monkeypatch):
    origin = "https://reviews.example.org"
    acl = tmp_path / "readers.json"
    tokens = [secrets.token_urlsafe(32) for _ in rows]
    readers = [
        dict(
            identity_id=str(row["identity_id"]),
            source_instance_id=str(row["source_instance_id"]),
            project_id=engine.settings.project_id,
            repository=engine.settings.repository,
            valid_until=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            token_sha256=sha(token),
        )
        for row, token in zip(rows, tokens, strict=True)
    ]
    assert len({r["identity_id"] for r in readers}) == 2
    acl.write_text(json.dumps(dict(schema_version="sa22-review-readers-v1", readers=readers)))
    acl.chmod(0o600)
    monkeypatch.setattr(engine.settings, "web_public_origin", origin)
    monkeypatch.setattr(engine.settings, "group_review_readers_file", acl)
    app = FastAPI()
    register(app, lambda: engine, lambda: None)
    urls = [f"/source/coding/reviews/{row['run_id']}" for row in rows]
    with TestClient(app, base_url=origin) as client:
        for n, (reader, token) in enumerate(zip(readers, tokens, strict=True)):
            auth = (reader["identity_id"], token)
            own = client.get(urls[n], auth=auth)
            assert own.status_code == 200 and own.text.endswith(rows[n]["patch"])
            assert client.get(urls[1 - n], auth=auth).status_code == 404


@pytest.mark.skipif(not (LOCK.is_file() and PYTHON.is_file()), reason="requires pinned R03/Harness")
def test_two_different_defects_survive_worker_restart_and_reach_each_requester(
    engine,
    tmp_path,
    monkeypatch,
    record_testsuite_property,
):
    configure_verifier(engine, tmp_path, monkeypatch, additional=((RANGE, RANGE_PROBE),))
    monkeypatch.setattr(
        support, "FILES", {**support.FILES, "src/calc.py": SOURCE, "tests/test_calc.py": SMOKE}
    )
    physical = tmp_path / "controlled-model-calls"
    changes = {
        FIRST_REQUEST: SOURCE.replace("sum(values) - 2", "sum(values)"),
        RANGE_REQUEST: SOURCE.replace("list(range(start, end))", "list(range(start, end + 1))"),
    }

    def supplier(request):
        messages = json.loads(request.content)["messages"]
        user_text = "\n".join(m["content"] for m in messages if m["role"] == "user")
        [issue] = [phrase for phrase in changes if phrase.split(" @_user_")[0] in user_text]
        with physical.open("a") as wire:
            print(requirement_sha256(issue), file=wire)
        calls = [
            (
                "apply_edits",
                {
                    "expected_tree": env.experiment.profile.repository.materialized_tree_sha256,
                    "edits": [
                        {
                            "path": "src/calc.py",
                            "expected_sha256": sha(SOURCE),
                            "content": changes[issue],
                        }
                    ],
                },
            ),
            ("run_tests", {"argv": list(support.COMMAND), "cwd": "src", "timeout_seconds": 20}),
        ]
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": name,
                                    "type": "function",
                                    "function": {"name": name, "arguments": json.dumps(args)},
                                }
                                for name, args in calls
                            ],
                        },
                    }
                ],
            },
        )

    env = support.coding_environment(
        engine,
        tmp_path,
        supplier_hook=supplier,
        task_status=True,
        body_ttl_seconds=600,
        native_thread_id="Ot_Sum",
        additional_topics=("Ot_Sum", "Ot_Range"),
        additional_senders=("Ou_RangeReporter",),
    )
    fresh = None
    try:
        manager = SourceCaseExperiments(engine, {}, env.experiment)
        message = payload(sender="Ou_RangeReporter", message_id="Om_RangeEnd", body=RANGE_REQUEST)
        message["event"]["message"]["thread_id"] = "Ot_Range"
        incoming = signed(env.source, message)
        ids = (env.input_id, env.runtime.receive(incoming).input_ids[0])
        assert env.runtime.receive(incoming).input_ids == (ids[1],)
        targets = [
            route_group_input(
                engine,
                env.source.cookie,
                input_id,
                source_id=env.source.source_id,
                repository=engine.settings.repository,
                base_commit=env.experiment.profile.repository.base_commit,
                submit=manager.admit,
                shadow=False,
            )
            for input_id in ids
        ]
        assert all(t["action"] == "create" for t in targets)
        assert len({t["ticket_id"] for t in targets}) == len({t["run_id"] for t in targets}) == 2
        dispatcher = Dispatcher(engine, FeishuNotificationTransport(engine.source_notifications))
        assert {dispatcher.tick(), dispatcher.tick()} == {t["action_id"] for t in targets}
        first = manager.run_one()
        assert first["run_id"] == targets[0]["run_id"] and first["verification"] == "verified", (
            first
        )
        assert dispatcher.tick()
        engine.close()

        def child():
            try:
                child_engine, worker = reopen(engine, env)
                committed = source_group_recovery.committed_edit

                def crash(session, operation, tree, receipt):
                    committed(session, operation, tree, receipt)
                    assert session.request.run_id == targets[1]["run_id"]
                    assert child_engine.connection.info.transaction_status.name == "IDLE"
                    os.kill(os.getpid(), signal.SIGKILL)

                source_group_recovery.committed_edit = crash
                worker.run_one()
                raise AssertionError("Second worker did not reach its durable edit")
            except Exception:
                (tmp_path / "child-failure").write_text(traceback.format_exc())
                raise

        process = get_context("fork").Process(target=child)
        process.start()
        process.join(180)
        if process.is_alive():
            process.kill()
            process.join()
            pytest.fail("Timed out waiting for the second edit")
        failure = tmp_path / "child-failure"
        assert process.exitcode == -signal.SIGKILL, (
            failure.read_text() if failure.exists() else None
        )
        fresh, manager = reopen(engine, env)
        fresh.recover()
        recovered = manager.run_one()
        assert recovered and recovered["run_id"] == targets[1]["run_id"]
        assert recovered["epoch"] == 2 and recovered["verification"] == "verified", recovered
        assert manager.run_one() is None
        dispatcher = Dispatcher(fresh, FeishuNotificationTransport(fresh.source_notifications))
        assert dispatcher.tick() and dispatcher.tick() is None
        assert physical.read_text().splitlines() == list(map(requirement_sha256, changes))
        sends = [c for c in env.conversation.platform_calls if c["path"].endswith("/reply")]
        assert len(sends) == 4 and all(c["body"]["reply_in_thread"] for c in sends)
        proof = {}
        rows = []
        for n, (topic, issue, plan) in enumerate(
            (("Ot_Sum", FIRST_REQUEST, "sums"), ("Ot_Range", RANGE_REQUEST, "inclusive-range"))
        ):
            t = targets[n]
            with fresh.transaction() as conn:
                row = conn.execute(
                    "SELECT g.*,b.identity_id,b.source_instance_id,b.profile_sha256 FROM "
                    "app.sa_group_repair_results g JOIN app.sa_coding_bindings b "
                    "USING(coding_id,run_id) WHERE g.run_id=%s",
                    (t["run_id"],),
                ).fetchone()
                [bill] = conn.execute(
                    "SELECT status,settled_micros FROM app.usage_calls WHERE run_id=%s",
                    (t["run_id"],),
                ).fetchall()
            rows.append(row)
            report = row["report"]
            assert row["status"] == "verified" and row["ticket_id"] == t["ticket_id"]
            assert report["matched_requirement_sha256"] == requirement_sha256(issue)
            assert report["request"]["probe"]["plan_id"] == plan
            assert report["request"]["execution_epoch"] == n + 1
            assert all(c["status"] == "passed" for c in report["checks"])
            assert bill["status"] == "known" and bill["settled_micros"] > 0
            replies = [
                c for c in sends if str(t["ticket_id"]) in json.loads(c["body"]["content"])["text"]
            ]
            assert len(replies) == 2 and replies[0]["path"] == replies[1]["path"]
            assert ("/Om_RangeEnd/" in replies[1]["path"]) == (n == 1)
            assert "已验证，待审查" in json.loads(replies[1]["body"]["content"])["text"]
            assert str(t["run_id"]) in json.loads(replies[1]["body"]["content"])["text"]
            (tmp_path / f"{topic}.patch").write_text(row["patch"])
            proof[topic] = dict(
                input_id=str(ids[n]),
                ticket_id=str(t["ticket_id"]),
                run_id=str(t["run_id"]),
                requirement=issue,
                probe=plan,
                report=report,
                patch_sha256=sha(row["patch"]),
                controlled_reply=replies[1]["path"],
                controlled_sends=len(replies),
                controlled_calls=1,
                simulated_settled_micros=bill["settled_micros"],
            )
        assert rows[0]["profile_sha256"] == rows[1]["profile_sha256"]
        assert rows[0]["final_tree_sha256"] != rows[1]["final_tree_sha256"]
        assert "+    return sum(values)" in rows[0]["patch"]
        assert "+    return list(range(start, end + 1))" in rows[1]["patch"]
        view_as_members(fresh, rows, tmp_path, monkeypatch)
        proof["member_access"] = {"own_http": [200, 200], "other_topic_http": [404, 404]}
        proof["worker"] = {
            "second_worker_exit": process.exitcode,
            "recovery_epoch": recovered["epoch"],
            "profile_sha256": rows[0]["profile_sha256"],
            "real_model_calls": 0,
        }
        record_testsuite_property("group_distinct_repairs", json.dumps(proof, ensure_ascii=False))
    finally:
        if fresh:
            fresh.close()
        env.close()
