from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sa22_coding_support import coding_environment

from mgar_v3.domain import DomainError
from mgar_v3.super_agent.source_coding_trial import current_trial
from mgar_v3.super_agent.source_group_grants import GroupGrantChange, project_grant
from mgar_v3.super_agent.source_group_service import GroupConfig, GroupService, create_application


def test_project_grant_renewal_and_revocation_keep_historical_trial_and_budget(engine, tmp_path):
    env = coding_environment(engine, tmp_path)
    try:
        profile = env.experiment.profile
        cookie = env.experiment.cookie
        trial_id = profile.trial_id
        initial = project_grant(engine, cookie, trial_id)
        assert initial["project_grant"] is None
        deadline = datetime.now(UTC) + timedelta(days=5)
        decision = GroupGrantChange(
            expected_revision=0,
            enabled=True,
            valid_until=deadline,
            review_ref="owner project approval",
        )
        approved = project_grant(engine, cookie, trial_id, decision)
        assert approved["revision"] == 1
        assert approved["trial"]["valid_until"] == initial["trial"]["valid_until"] < deadline
        with engine.transaction() as conn:
            assert current_trial(engine, conn, profile)["valid_until"] == deadline
        with pytest.raises(DomainError, match="current grant revision"):
            project_grant(engine, cookie, trial_id, decision)
        closed = project_grant(
            engine,
            cookie,
            trial_id,
            decision.model_copy(
                update={"expected_revision": 1, "enabled": False, "review_ref": "owner revoke"}
            ),
        )
        assert closed["revision"] == 2
        with engine.transaction() as conn, pytest.raises(DomainError, match="owner trial required"):
            current_trial(engine, conn, profile)
        assert (
            closed["trial"]["maximum_project_micros"] == initial["trial"]["maximum_project_micros"]
        )
    finally:
        env.close()


def test_shadow_controller_restarts_against_same_postgres(settings, tmp_path, monkeypatch):
    config = tmp_path / "group.json"
    config.write_text('{"mode":"shadow"}')
    config.chmod(0o600)
    monkeypatch.setenv("MGAR_GROUP_CONFIG", str(config))
    monkeypatch.setenv("MGAR_V3_DATABASE_URL", settings.database_url.get_secret_value())
    monkeypatch.setenv("MGAR_V3_ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    for _ in range(2):
        app = create_application()
        with TestClient(app):
            group = app.state.group_service
            assert group.engine is app.state.engine and group.manager is None
            state = group.readiness()
            assert state["mode"] == "shadow" and not state["can_reply"]
            assert not state["platform_connected"] and not state["has_coding_slot"]


def test_service_drains_only_new_active_inputs_and_observes_disabled_worker(engine, tmp_path):
    from mgar_v3.sources.feishu_store import FeishuSources
    from mgar_v3.super_agent.source_case_experiments import SourceCaseExperiments
    from mgar_v3.super_agent.source_group_service import GroupSource

    env = coding_environment(engine, tmp_path)
    try:
        experiment = env.experiment
        with engine.transaction() as conn:
            current = current_trial(engine, conn, experiment.profile)
            ingress = conn.execute(
                "SELECT * FROM app.source_ingress_controls WHERE source_instance_id=%s",
                (current["source_instance_id"],),
            ).fetchone()
        sources = FeishuSources(engine)
        feishu, _ = sources.current(current["source_instance_id"])
        source = GroupSource(
            source_id=current["source_instance_id"],
            config_revision=feishu["revision"],
            generation=ingress["generation"],
            repository=experiment.profile.repository.repository,
            base_commit=experiment.profile.repository.base_commit,
            receive_from=current["valid_from"] - timedelta(minutes=2),
            receive_until=current["valid_until"],
            review_ref="controlled",
            owner_cookie=experiment.cookie,
            ingress_body_key="unused-by-injected-controlled-runtime",
            app_secret="controlled",
            encrypt_key="controlled",
            verification_token="controlled",
        )
        group = GroupService(engine, GroupConfig(mode="active", source=source))
        group.manager = SourceCaseExperiments(engine, {}, experiment)
        group.runtime = env.runtime if hasattr(env, "runtime") else None
        if group.runtime is None:
            group.connect_source()
        assert group.readiness()["worker_reason"] == "worker_disabled"
        group.route_one()
        with engine.transaction() as conn:
            row = conn.execute(
                "SELECT action,ticket_id FROM app.sa_group_routes WHERE input_id=%s",
                (env.input_id,),
            ).fetchone()
        assert row and row["action"] == "create" and row["ticket_id"]
        group.route_one()
        assert group.position is None
    finally:
        env.close()


def test_daemon_restores_exact_registered_profile_without_renewing_authority(engine, tmp_path):
    from cryptography.fernet import Fernet
    from pydantic import SecretStr
    from sa06_support import SENDER_ID
    from sa07_support import PRICE
    from sa13_runtime_support import COMMAND, IMAGE, git

    from mgar_v3.super_agent.source_group_service import GroupProfile, GroupSource

    env = coding_environment(engine, tmp_path)
    engine.settings.deepseek_api_key = SecretStr("controlled-unused")
    initial, restarted = None, None
    try:
        exp = env.experiment
        frozen = GroupProfile(
            actor_id=SENDER_ID,
            source_root=env.original,
            state_root=tmp_path / "group-registry",
            upstream_tree=git(env.original, "rev-parse", "HEAD^{tree}"),
            repository_id=1,
            image_id=IMAGE,
            price=PRICE,
            h12_evidence_sha256="1" * 64,
            objective="Export regression",
            baseline_command=COMMAND,
            read_paths=("src", "tests"),
            write_paths=("src",),
            working_directory="src",
            maximum_project_micros=2000000,
        )
        source = GroupSource(
            source_id=env.runtime.source_id,
            config_revision=env.runtime.revision,
            generation=env.runtime.generation,
            repository=exp.profile.repository.repository,
            base_commit=exp.profile.repository.base_commit,
            receive_from=datetime.now(UTC),
            receive_until=datetime.now(UTC) + timedelta(days=3),
            review_ref="controlled",
            owner_cookie=exp.cookie,
            app_secret="controlled",
            verification_token="controlled",
            encrypt_key="controlled",
            ingress_body_key=Fernet.generate_key().decode(),
            profile=frozen,
        )
        config = GroupConfig(mode="active", source=source, worker_enabled=True)
        initial = GroupService(engine, config)
        assert initial.bind_worker() is None
        identity = initial.bind_worker(install=True)
        assert initial.bind_worker(install=True) == identity
        before = project_grant(engine, exp.cookie, identity)
        restarted = GroupService(engine, config)
        assert restarted.bind_worker() == identity
        assert (
            restarted.manager.default.profile.repository
            == initial.manager.default.profile.repository
        )
        assert (
            restarted.manager.default.profile.acceptance_sha256
            == initial.manager.default.profile.acceptance_sha256
        )
        assert before == project_grant(engine, exp.cookie, identity)
        assert env.requests == []
    finally:
        for group in (initial, restarted):
            if group and group.model_http:
                group.model_http.close()
        env.close()


def test_socket_failure_is_visible_and_never_starts_another_client(engine):
    import asyncio

    group = GroupService(engine, GroupConfig())

    async def deny():
        raise DomainError("FEISHU_RECONNECT_DENIED", "Current grant revoked", 403)

    async def exercise():
        task = asyncio.create_task(deny())
        task.add_done_callback(group.socket_finished)
        await asyncio.gather(task, return_exceptions=True)
        assert group.readiness()["errors"]["socket"] == "FEISHU_RECONNECT_DENIED"
        assert group.readiness()["platform_connected"] is False

    asyncio.run(exercise())
