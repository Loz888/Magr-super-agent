"""Cloud connection ownership, durable offline intervals and bounded SDK recovery."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sa06_support import payload, setup
from test_super_agent_sa06_sdk import ProtocolRuntime, Socket, frame

from mgar_v3.domain import DomainError
from mgar_v3.sources.feishu_runtime import FeishuRuntime
from mgar_v3.sources.feishu_sdk import FeishuSocketClient


def test_recent_native_mention_from_recorded_outage_needs_new_confirmation(engine):
    env = setup(engine, mode="auto_investigate")
    env.runtime.socket_connected()
    env.runtime.socket_lost()
    start = datetime.now(UTC) - timedelta(seconds=45)
    with engine.transaction() as conn:
        conn.execute(
            "UPDATE app.feishu_source_health SET gap_started_at=%s "
            "WHERE source_instance_id=%s", (start, env.source_id)
        )
    # Recreate the controller after the socket loss, losing its in-memory epoch.
    runtime = FeishuRuntime(env.sources, env.source_id, env.runtime.revision,
                            env.runtime.generation, env.secrets, env.activation,
                            transport=httpx.MockTransport(env.handler))
    epoch = runtime.socket_connected()

    def receive(when):
        message = payload(message_id="om_" + uuid4().hex)
        timestamp = str(int(when.timestamp() * 1000))
        message["event"]["message"].update(create_time=timestamp, update_time=timestamp)
        return runtime.receive_socket(json.dumps(message).encode(), uuid4().hex, epoch)

    delayed = receive(start + timedelta(seconds=1))
    fresh = receive(datetime.now(UTC))
    with engine.transaction() as conn:
        for receipt, context in ((delayed, True), (fresh, False)):
            assert receipt.committed
            row = conn.execute(
                "SELECT context_only FROM app.source_ingress_inputs WHERE input_id=%s",
                (receipt.input_ids[0],),
            ).fetchone()
            assert row["context_only"] is context
        gaps = conn.execute(
            "SELECT declaration FROM app.source_ingress_gaps WHERE source_instance_id=%s "
            "AND declaration->>'reason'='no_replay'", (env.source_id,)
        ).fetchall()
        assert len(gaps) == 1
        assert datetime.fromisoformat(gaps[0]["declaration"]["started_at"]) == start
    assert runtime.status()["gap_started_at"] is None


@pytest.mark.parametrize("outcome", ["success", "exhausted", "revoked"])
def test_reconnect_backoff_checks_current_grant_after_every_delay(monkeypatch, outcome):
    async def run():
        runtime = ProtocolRuntime()
        runtime.activation.mode = "live"
        allowed = True
        client = FeishuSocketClient(runtime, live_gate=lambda: allowed)
        delays = []
        attempts = 0

        async def delay(seconds):
            nonlocal allowed
            delays.append(seconds)
            if outcome == "revoked":
                allowed = False

        async def connect():
            nonlocal attempts
            attempts += 1
            if attempts == 1 or outcome == "exhausted":
                raise ConnectionError("controlled outage")

        monkeypatch.setattr(asyncio, "sleep", delay)
        monkeypatch.setattr(client, "_connect", connect)
        client._reconnect_interval = 50
        if outcome == "success":
            await client._reconnect()
            assert delays == [50, 100] and attempts == 2
        else:
            with pytest.raises(DomainError) as error:
                await client._reconnect()
            if outcome == "revoked":
                assert delays == [50] and attempts == 0
                assert error.value.code == "FEISHU_LIVE_NOT_AUTHORIZED"
            else:
                assert delays == [50, 100, 120] and attempts == 3
                assert error.value.code == "FEISHU_RECONNECT_EXHAUSTED"

    asyncio.run(run())


def test_managed_receiver_reconnects_and_cancels_its_heartbeat(monkeypatch):
    async def run():
        runtime = ProtocolRuntime()
        runtime.activation.mode = "live"
        client = FeishuSocketClient(runtime, live_gate=lambda: True)
        connected, restored, heartbeat_stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def ping():
            try:
                await asyncio.Event().wait()
            finally:
                heartbeat_stopped.set()

        async def connect():
            connected.set()

        async def reconnect():
            restored.set()

        disconnect = AsyncMock()
        monkeypatch.setattr(client, "_connect", connect)
        monkeypatch.setattr(client, "_reconnect", reconnect)
        monkeypatch.setattr(client, "_ping_loop", ping)
        monkeypatch.setattr(client, "_disconnect", disconnect)
        managed = asyncio.create_task(client.serve_live())
        await asyncio.wait_for(connected.wait(), 2)
        client._managed_loss.set()
        await asyncio.wait_for(restored.wait(), 2)
        managed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await managed
        assert heartbeat_stopped.is_set()
        assert client._managed_loss is None
        disconnect.assert_awaited_once()

    asyncio.run(run())


def test_managed_fragment_gap_wakes_supervisor():
    async def run():
        now = [0.0]
        runtime = ProtocolRuntime()
        client = FeishuSocketClient(runtime, clock=lambda: now[0])

        class Receiver(Socket):
            async def recv(self):
                now[0] = 6.0
                return frame(b"partial", count=2, seq=1)

        client.connect_controlled(Receiver())
        await client.feed_frame(frame(b"x", count=2))
        client._managed_loss = asyncio.Event()
        await client._receive_message_loop()
        assert client._managed_loss.is_set() and client._conn is None
        assert runtime.gaps == ["FEISHU_FRAGMENT_EXPIRED"]

    asyncio.run(run())


def test_endpoint_discovery_is_bounded_and_rechecks_revocation(monkeypatch):
    from lark_oapi.ws import Client

    async def run():
        runtime = ProtocolRuntime()
        runtime.activation.mode = "live"
        allowed = True

        async def discovery(_self, url, *, headers, json):
            nonlocal allowed
            assert url == "https://open.feishu.cn/callback/ws/endpoint"
            assert _self.timeout.connect <= 10
            allowed = False
            return httpx.Response(200, request=httpx.Request("POST", url), json={
                "code": 0, "data": {"URL": "wss://socket.example/ws?device_id=t&service_id=1"}
            })

        async def handshake(self):
            self._get_conn_url()
            pytest.fail("revocation during discovery must fence the SDK handshake")

        monkeypatch.setattr(httpx.AsyncClient, "post", discovery)
        monkeypatch.setattr(Client, "_connect", handshake)
        client = FeishuSocketClient(runtime, live_gate=lambda: allowed)
        with pytest.raises(DomainError) as caught:
            await client._connect()
        assert caught.value.code == "FEISHU_LIVE_NOT_AUTHORIZED" and client._endpoint is None

    asyncio.run(run())
