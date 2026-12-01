from uuid import uuid4

import pytest
from sa06_support import payload, signed
from sa22_coding_support import coding_environment

from mgar_v3.super_agent.source_group_routing import group_context, route_group_input


def incoming(env, text, *, topic=None, parent=None):
    raw = payload(message_id="om-" + uuid4().hex, body="@_user_1 " + text)
    if topic:
        raw["event"]["message"]["thread_id"] = topic
    if parent:
        raw["event"]["message"]["parent_id"] = parent
    response = env.runtime.receive(signed(env.source, raw))
    assert response.disposition == "accepted"
    return response.input_ids[0]


def test_shadow_replay_group_cases_and_wrong_repository_gate(engine, tmp_path, monkeypatch):
    env = coding_environment(engine, tmp_path, task_status=True)
    try:
        options = dict(
            source_id=env.source.source_id,
            repository=engine.settings.repository,
            base_commit=env.experiment.profile.repository.base_commit,
        )
        cases = [
            ("请修复导出少一行", "create"),
            ("导出时少了最后一行，麻烦帮我修一下", "create"),
            ("请解释如何修改导出逻辑", "clarify"),
            ("周末一起吃午饭吗？", "ignore"),
            ("日志说：“导出时少一行，麻烦帮我修一下”", "ignore"),
            ("任务进度怎么样？", "clarify"),
            ("补充：复现文件在附件", "clarify"),
            ("/mgar cancel " + str(uuid4()), "clarify"),
        ]
        for text, expected in cases:
            identifier = incoming(env, text)
            route = route_group_input(engine, env.source.cookie, identifier, **options)
            assert route["action"] == expected and route["mode"] == "shadow", text
            assert route["action_id"] is None
        with engine.transaction() as conn:
            assert conn.execute("SELECT count(*) AS n FROM app.sa_group_routes").fetchone()[
                "n"
            ] == len(cases)
            for name in ("sa_coding_bindings", "usage_calls", "sa_notification_intents"):
                assert conn.execute(f"SELECT count(*) AS n FROM app.{name}").fetchone()["n"] == 0
        stranger = env.runtime.receive(
            signed(
                env.source,
                payload(
                    sender="ou_unregistered",
                    message_id="om-stranger",
                    body="@_user_1 请修复导出少一行",
                ),
            )
        )
        assert stranger.disposition == "rejected"
        blocked = incoming(env, "请修复导出少一行")
        monkeypatch.setattr(
            engine.source_correlations,
            "_input",
            lambda *args: pytest.fail("unauthorized body was decoded"),
        )
        gate = route_group_input(
            engine, env.source.cookie, blocked, **{**options, "repository": "other/project"}
        )
        assert gate["action"] == "ignore" and gate["reason"] == "source_denied"
        assert not env.requests
    finally:
        env.close()


def test_group_status_context_and_cancel_recheck(engine, tmp_path):
    env = coding_environment(engine, tmp_path, task_status=True)
    try:
        options = dict(
            source_id=env.source.source_id,
            repository=engine.settings.repository,
            base_commit=env.experiment.profile.repository.base_commit,
            submit=env.experiment.submit,
            shadow=False,
        )

        def route(input_id):
            return route_group_input(engine, env.source.cookie, input_id, **options)

        admitted = route(env.input_id)
        assert admitted["action"] == "create"
        assert route(env.input_id)["ticket_id"] == admitted["ticket_id"]
        ticket = str(admitted["ticket_id"])
        linked = route(incoming(env, "补充：按第二个按钮触发 " + ticket))
        assert linked["action"] == "attach" and linked["run_id"] == admitted["run_id"]
        with engine.transaction() as conn:
            mandate = engine.source_coding.mandate(conn, admitted["coding_id"])
            texts, revision = group_context(engine, conn, mandate)
            assert len(texts) == 1 and "按第二个按钮" in texts[0]
            assert revision != mandate.context_sha256
        for text, action in [
            ("进度怎么样？ " + ticket, "status"),
            ("进度怎么样？", "clarify"),
            ("取消任务 " + ticket, "clarify"),
        ]:
            identifier = incoming(env, text)
            result = route(identifier)
            assert result["action"] == action and result["action_id"]
            assert route(identifier)["action_id"] == result["action_id"]
        with engine.transaction() as conn:
            assert (
                conn.execute(
                    "SELECT count(*) AS n FROM app.sa_coding_bindings WHERE state='admitted'"
                ).fetchone()["n"]
                == 1
            )
            assert (
                conn.execute(
                    "SELECT count(*) AS n FROM app.run_events "
                    "WHERE kind='source_group_context_attached'"
                ).fetchone()["n"]
                == 1
            )
            assert conn.execute("SELECT count(*) AS n FROM app.usage_calls").fetchone()["n"] == 0
    finally:
        env.close()
