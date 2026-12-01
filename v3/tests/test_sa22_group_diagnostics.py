from uuid import uuid4

from sa06_support import payload, signed
from sa22_coding_support import coding_environment

from mgar_v3.super_agent.source_case_experiments import SourceCaseExperiments
from mgar_v3.super_agent.source_group_diagnostics import group_diagnostics
from mgar_v3.super_agent.source_group_routing import route_group_input
from mgar_v3.super_agent.source_notification_domain import ACTION_TYPE


def test_diagnostics_count_scoped_delays_pending_costs_and_outbox_outcomes(engine, tmp_path):
    env = coding_environment(
        engine,
        tmp_path,
        task_status=True,
        additional_topics=("Ot_Diagnostics1", "Ot_Diagnostics2"),
        native_thread_id="Ot_Diagnostics1",
    )
    try:
        source = env.source.source_id
        manager = SourceCaseExperiments(engine, {}, env.experiment)

        def route(input_id):
            return route_group_input(
                engine,
                env.source.cookie,
                input_id,
                source_id=source,
                repository=engine.settings.repository,
                base_commit=env.experiment.profile.repository.base_commit,
                submit=manager.admit,
                shadow=False,
            )

        first = route(env.input_id)
        second = payload(message_id="Om_Diagnostics2", body="@_user_1 请修复另一个导出问题")
        second["event"]["message"]["thread_id"] = "Ot_Diagnostics2"
        receipt = env.runtime.webhook(signed(env.source, second))
        route(receipt["receipt"]["input_ids"][0])
        initial = group_diagnostics(engine, source, "active")
        assert initial["ingress"]["received_to_routed_seconds"] >= 0
        assert initial["ingress"]["last_routed_at"] <= initial["observed_at"]
        assert initial["queue"]["queued"] == 2 and initial["queue"]["oldest_wait_seconds"] >= 0
        assert initial["replies"]["pending"] == 2
        for unknown in (True, False):
            claim = engine.claim_effect("live", (ACTION_TYPE,))
            assert claim
            engine.effect_result(
                claim["action_id"], claim["lease_token"], unknown=unknown, failed=not unknown
            )

        # Retained controlled billing facts: one outstanding charge and one unknown.
        # This read-side test does not call a provider or authorize a refund.
        with engine.transaction() as conn:
            for state, amount in (("unknown", 325), ("reserved", 125), ("known", 55)):
                conn.execute(
                    "INSERT INTO app.usage_calls(call_id,run_id,step_key,status,reserved_micros,"
                    "settled_micros) VALUES (%s,%s,%s,%s,%s,%s)",
                    (
                        uuid4(),
                        first["run_id"],
                        "diagnostics-" + state,
                        state,
                        amount,
                        amount if state == "known" else None,
                    ),
                )
        view = group_diagnostics(engine, source, "active")
        assert view["coding_model"] == {
            "unknown_calls": 1,
            "unknown_reserved_micros": 325,
            "outstanding_reserved_micros": 450,
        }
        assert view["replies"]["pending"] == 0
        assert view["replies"]["unknown"] == view["replies"]["failed"] == 1
        assert view["replies"]["latest_failure_code"] == "rejected"
        assert view["replies"]["latest_failure_at"] <= view["observed_at"]
        empty = group_diagnostics(engine, uuid4(), "active")
        assert empty["queue"] == {"queued": 0, "oldest_wait_seconds": None}
        assert empty["ingress"] == {"received_to_routed_seconds": None, "last_routed_at": None}
        assert empty["coding_model"]["outstanding_reserved_micros"] == 0
        assert empty["replies"]["unknown"] == 0 and empty["replies"]["latest_failure_code"] is None
    finally:
        env.close()
