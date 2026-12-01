"""Re-open the current Run's saved patch under the original owner's repository ACL."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from sa13_support import setup

from mgar_v3.domain import digest
from mgar_v3.super_agent.source_coding_api import register
from mgar_v3.web_access import SESSION_COOKIE


def stored_result(engine, tmp_path):
    env = setup(engine, tmp_path)
    patch = "+the corrected last row\n"
    report = {"status": "verified", "baseline_ref": digest("baseline")}
    with engine.transaction() as conn:
        attempt = engine.source_coding.begin_attempt(conn, env.worker["bearer"], env.run_request)
        conn.execute(
            "INSERT INTO app.sa_group_repair_results(project_id,run_id,ticket_id,coding_id,"
            "attempt_id,execution_epoch,final_tree_sha256,status,repository,patch,report,"
            "request_sha256) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                env.target.project_id,
                env.target.run_id,
                env.target.ticket_id,
                env.mandate.coding_id,
                attempt["attempt_id"],
                env.run_request.epoch,
                digest("final tree"),
                "verified",
                env.mandate.repository.repository,
                patch,
                Jsonb(report),
                digest("request"),
            ),
        )
    return env, patch, report


def test_review_serves_only_the_current_authorized_result(engine, tmp_path):
    env, patch, report = stored_result(engine, tmp_path)
    app = FastAPI()
    register(app, lambda: engine, lambda: None)
    path = f"/source/coding/reviews/{env.target.run_id}"
    with TestClient(app) as client:
        assert client.get(path).status_code == 401
        client.cookies.set(SESSION_COOKIE, env.cookie)
        assert client.get(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 401
        response = client.get(path)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.text.endswith(patch) and report["baseline_ref"] in response.text
        assert "独立验证 incomplete" in response.text and "requirement-scope" in response.text
        with engine.transaction() as conn:
            conn.execute("UPDATE app.sa_group_repair_results SET execution_epoch=execution_epoch+1")
        assert client.get(path).status_code == 404
        with engine.transaction() as conn:
            conn.execute("UPDATE app.sa_group_repair_results SET execution_epoch=execution_epoch-1")
            conn.execute(
                "UPDATE app.source_ingress_bodies SET expires_at=clock_timestamp() "
                "WHERE input_id=%s",
                (env.input_id,),
            )
        response = client.get(path)
        assert response.status_code == 404 and patch not in response.text


def test_two_requesters_open_only_their_own_worker_patches_and_revoke_individually(
    engine, tmp_path, monkeypatch
):
    import hashlib
    import json
    import secrets
    from datetime import UTC, datetime, timedelta

    from sa06_support import payload, signed
    from sa22_coding_support import coding_environment

    other = "Ou_Repair-Reviewer-B"
    env = coding_environment(
        engine,
        tmp_path,
        task_status=True,
        additional_senders=(other,),
        additional_topics=("Ot_A", "Ot_B"),
        native_thread_id="Ot_A",
    )
    try:
        second = payload(sender=other, message_id="Om_ReviewB", body="请修复 src/calc.py @_user_1")
        second["event"]["message"]["thread_id"] = "Ot_B"
        receipt = env.runtime.receive(signed(env.source, second))
        targets = [env.experiment.submit(i) for i in (env.input_id, receipt.input_ids[0])]
        results = [env.experiment.run_one(), env.experiment.run_one()]
        assert {r["run_id"] for r in results if r["changed"]} == {t["run_id"] for t in targets}
        acl = tmp_path / "reviewers.json"
        monkeypatch.setattr(engine.settings, "group_review_readers_file", acl)
        origin = "https://reviews.example.org"
        monkeypatch.setattr(engine.settings, "web_public_origin", origin)
        tokens = [secrets.token_urlsafe(32) for _ in targets]
        readers = []
        with engine.transaction() as conn:
            for target, token in zip(targets, tokens, strict=True):
                row = conn.execute(
                    "SELECT b.identity_id,b.source_instance_id,g.patch "
                    "FROM app.sa_coding_bindings b "
                    "JOIN app.sa_group_repair_results g USING(coding_id,run_id) WHERE b.run_id=%s",
                    (target["run_id"],),
                ).fetchone()
                assert "return sum(values)" in row["patch"]
                readers.append(
                    {
                        "identity_id": str(row["identity_id"]),
                        "source_instance_id": str(row["source_instance_id"]),
                        "project_id": engine.settings.project_id,
                        "repository": engine.settings.repository,
                        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                        "valid_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                    }
                )
        assert readers[0]["identity_id"] != readers[1]["identity_id"]

        def save(rows):
            acl.write_text(
                json.dumps({"schema_version": "sa22-review-readers-v1", "readers": rows})
            )
            acl.chmod(0o600)

        save(readers)
        app = FastAPI()
        register(app, lambda: engine, lambda: None)
        urls = [f"/source/coding/reviews/{t['run_id']}" for t in targets]
        logins = [(row["identity_id"], token) for row, token in zip(readers, tokens, strict=True)]
        with TestClient(app, base_url=origin) as browser:
            assert browser.get(urls[0]).headers["www-authenticate"].startswith("Basic ")
            for n in range(2):
                response = browser.get(urls[n], auth=logins[n])
                assert response.status_code == 200, response.text
                assert str(targets[n]["ticket_id"]) in response.text
                assert "return sum(values)" in response.text
                assert response.headers["cache-control"] == "no-store"
                forbidden = browser.get(urls[1 - n], auth=logins[n])
                assert forbidden.status_code == 404 and "return sum(values)" not in forbidden.text
            # These credentials grant no owner session and only travel over the configured origin.
            assert not browser.cookies
            assert (
                browser.get("http://reviews.example.org" + urls[0], auth=logins[0]).status_code
                == 401
            )
            assert (
                browser.get("https://foreign.example.org" + urls[0], auth=logins[0]).status_code
                == 401
            )
            acl.chmod(0o644)
            assert browser.get(urls[0], auth=logins[0]).status_code == 401
            save(readers[1:])
            assert browser.get(urls[0], auth=logins[0]).status_code == 401
            assert browser.get(urls[1], auth=logins[1]).status_code == 200
            with engine.transaction() as conn:
                conn.execute(
                    "UPDATE app.source_ingress_bodies SET expires_at=clock_timestamp() "
                    "WHERE input_id=%s",
                    (receipt.input_ids[0],),
                )
            assert browser.get(urls[1], auth=logins[1]).status_code == 404
    finally:
        env.close()


def test_tls_gateway_forwards_review_login_only_to_the_exact_read_route(tmp_path):
    import ssl

    import httpx
    from fastapi import Request
    from sa20_process_support import certificate, listener

    from mgar_v3.super_agent.source_operations_gateway import GatewayConfiguration, create_gateway
    from mgar_v3.super_agent.source_review_readers import permitted_origin

    app = FastAPI()
    origin = "https://reviews.example.org"

    @app.get("/{path:path}")
    def observed(path: str, request: Request):
        return {
            "credential": request.headers.get("authorization") == "Basic controlled",
            "marked": request.headers.getlist("x-mgar-review-tls") == ["1"],
            "origin": permitted_origin(request, origin),
        }

    cert, key = certificate(tmp_path)
    with listener(app) as upstream:
        config = GatewayConfiguration(
            public_origin=origin, api_url=upstream, certificate=cert, private_key=key
        )
        with listener(create_gateway(config), certificate=cert, private_key=key) as gateway:
            with httpx.Client(
                base_url=gateway,
                verify=ssl.create_default_context(cafile=str(cert)),
                trust_env=False,
                headers={
                    "Host": "reviews.example.org",
                    "Authorization": "Basic controlled",
                    "X-MGAR-Review-TLS": "1",
                },
            ) as browser:
                path = "/source/coding/reviews/11111111-1111-4111-8111-111111111111"
                assert browser.get(path).json() == {
                    "credential": True,
                    "marked": True,
                    "origin": True,
                }
                for other in ("/", "/api/v3/auth/session", path + "/other", path + "?x=1"):
                    assert browser.get(other).json() == {
                        "credential": False,
                        "marked": False,
                        "origin": False,
                    }
                assert (
                    browser.get(path, headers={"Authorization": "Bearer fake"}).status_code == 401
                )


def test_feishu_user_navigation_can_challenge_and_read_while_embedded_requests_are_denied(
    engine, tmp_path, monkeypatch
):
    import hashlib
    import json
    import secrets
    from datetime import UTC, datetime, timedelta

    env, patch, _ = stored_result(engine, tmp_path)
    origin = "https://reviews.example.org"
    password = secrets.token_urlsafe(32)
    identity = str(env.mandate.origin.identity_id)
    acl = tmp_path / "reviewers.json"
    acl.write_text(
        json.dumps(
            {
                "schema_version": "sa22-review-readers-v1",
                "readers": [
                    {
                        "identity_id": identity,
                        "source_instance_id": str(env.mandate.origin.input.source_instance_id),
                        "project_id": engine.settings.project_id,
                        "repository": engine.settings.repository,
                        "token_sha256": hashlib.sha256(password.encode()).hexdigest(),
                        "valid_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                    }
                ],
            }
        )
    )
    acl.chmod(0o600)
    monkeypatch.setattr(engine.settings, "group_review_readers_file", acl)
    monkeypatch.setattr(engine.settings, "web_public_origin", origin)
    app = FastAPI()
    register(app, lambda: engine, lambda: None)
    path = f"/source/coding/reviews/{env.target.run_id}"
    click = {
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-User": "?1",
    }
    with TestClient(app, base_url=origin) as browser:
        prompt = browser.get(path, headers=click)
        assert prompt.status_code == 401 and prompt.headers["www-authenticate"].startswith("Basic ")
        authenticated = browser.get(path, headers=click, auth=(identity, password))
        assert authenticated.status_code == 200 and authenticated.text.endswith(patch)
        for change in (
            {"Sec-Fetch-Dest": "iframe"},
            {"Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "script"},
            {"Sec-Fetch-User": "?0"},
        ):
            embedded = browser.get(path, headers={**click, **change}, auth=(identity, password))
            assert embedded.status_code == 401 and patch not in embedded.text
            assert "www-authenticate" not in embedded.headers
