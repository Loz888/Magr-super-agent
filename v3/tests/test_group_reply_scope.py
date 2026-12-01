"""Two independently permitted topics in one Feishu group retain their own reply address."""

from uuid import uuid4

import pytest
from sa06_support import payload, signed
from sa22_reply_support import compose

from mgar_v3.domain import DomainError
from mgar_v3.effects.dispatcher import Dispatcher
from mgar_v3.super_agent.policy_domain import PolicyRevoke
from mgar_v3.super_agent.source_replies import queue_reply


def message(env, topic):
    raw = payload(message_id="om-" + topic, event_id=str(uuid4()))
    raw["event"]["message"]["thread_id"] = topic
    receipt = env.source.runtime.receive(signed(env.source, raw))
    assert receipt.disposition == "accepted"
    return receipt.input_ids[0]


def test_two_allowed_topics_return_to_original_messages_and_recheck_on_send(engine):
    env = compose(engine, additional_topics=("topic-A", "topic-B"))
    first = message(env, "topic-A")
    second = message(env, "topic-B")
    a = queue_reply(engine, env.source.cookie, first)
    b = queue_reply(engine, env.source.cookie, second)
    assert a["action_id"] != b["action_id"]
    assert queue_reply(engine, env.source.cookie, second)["action_id"] == b["action_id"]

    dispatcher = Dispatcher(engine, env.transport)
    for _ in range(2):
        assert dispatcher.tick() in (a["action_id"], b["action_id"])
    sends = [call for call in env.calls if call.url.path.endswith("/reply")]
    assert {call.url.path for call in sends} == {
        "/open-apis/im/v1/messages/om-topic-A/reply",
        "/open-apis/im/v1/messages/om-topic-B/reply",
    }
    assert len(sends) == 2
    assert all(body["reply_in_thread"] for body in env.request_payloads() if "msg_type" in body)
    with pytest.raises(DomainError):
        queue_reply(engine, env.source.cookie, message(env, "topic-unapproved"))

    third = queue_reply(engine, env.source.cookie, env.input_id)
    engine.source_policies.revoke(
        env.source.cookie,
        env.source.policy_id,
        PolicyRevoke(expected_revision=2, review_ref="group-owner-withdrew-permission"),
    )
    dispatcher.tick()
    assert len(env.calls) == 4
    with engine.transaction() as conn:
        action, _ = engine._action(conn, third["action_id"])
        assert action["status"] in {"cancelled", "failed"}


def test_worker_cleanup_preserves_result_and_query_after_delivery_failure(engine, tmp_path):
    from sa22_coding_support import coding_environment

    from mgar_v3.effects.dispatcher import DefinitiveFailure
    from mgar_v3.super_agent import source_trial_status
    from mgar_v3.super_agent.source_feishu_channel import FeishuNotificationTransport

    env = coding_environment(
        engine,
        tmp_path,
        task_status=True,
        additional_topics=("Ot_Group",),
        native_thread_id="Ot_Group",
    )
    try:
        target = env.experiment.submit(env.input_id)
        completion = env.experiment.run_one()
        assert completion["changed"] and completion["run_id"] == target["run_id"]
        with engine.transaction() as conn:
            rows = conn.execute(
                "SELECT i.action_id,i.content_class,a.status,a.payload FROM "
                "app.sa_notification_intents i JOIN app.actions a USING(action_id) "
                "WHERE i.run_id=%s ORDER BY i.created_at",
                (target["run_id"],),
            ).fetchall()
            assert [(row["content_class"], row["status"]) for row in rows] == [
                ("coding_admission", "ready"),
                ("coding_result", "ready"),
            ]
            assert str(target["ticket_id"]) in rows[0]["payload"]["body"]
            assert "待独立验证" in rows[1]["payload"]["body"]
            repeated = engine.source_notifications.plan_coding_result(conn, target["run_id"])
            assert repeated and repeated["action_id"] == rows[1]["action_id"]
            assert not repeated["created"]

        class RejectResult(FeishuNotificationTransport):
            def send(self, action):
                if action["action_id"] == rows[1]["action_id"]:
                    # Pass through the same held-Engine authority proof before simulating
                    # a definitive controlled platform refusal.
                    self._prepare(action)
                    raise DefinitiveFailure("Controlled message refusal")
                return super().send(action)

        dispatcher = Dispatcher(engine, RejectResult(engine.source_notifications))
        assert dispatcher.tick() == rows[0]["action_id"]
        # The original controller's minimum gap is one second per topic.
        import time

        time.sleep(1.1)
        assert dispatcher.tick() == rows[1]["action_id"]
        with engine.transaction() as conn:
            action, _ = engine._action(conn, rows[1]["action_id"])
            assert action["status"] == "failed"
            source = engine.source_correlations._input(conn, env.input_id)
            answer = source_trial_status.reply(
                engine, conn, env.source.cookie, source, str(target["ticket_id"])
            )
            assert "待独立验证" in answer and "回复发送失败" in answer
    finally:
        env.close()


def test_review_link_uses_configured_https_origin_and_current_repository_scope():
    from mgar_v3.super_agent.source_group_replies import result_summary

    run = uuid4()
    result = {
        "run_id": run,
        "status": "verified",
        "repository": "example/project",
        "report": {},
        "patch": "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-bug\n+fix\n",
    }
    origin = "https://reviews.example.org"
    allowed = result_summary(result, reviewable=True, public_origin=origin)
    assert f"{origin}/source/coding/reviews/{run}" in allowed
    assert "新增 1 行，删除 1 行" in allowed
    assert "本机审查路径" in result_summary(result, reviewable=True, public_origin=None)
    denied = result_summary(result, reviewable=False, public_origin=origin)
    assert str(run) not in denied and "新增" not in denied and origin not in denied
