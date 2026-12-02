"""One-host Feishu composition. All business operations use the API's sole Engine."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx
from fastapi import FastAPI
from pydantic import AwareDatetime, Field, SecretStr

from mgar_v3.coordination.engine import Engine
from mgar_v3.domain import DomainError, Model, digest
from mgar_v3.effects.dispatcher import Dispatcher
from mgar_v3.settings import Settings
from mgar_v3.sources.domain import ActorRef
from mgar_v3.sources.feishu_domain import FeishuActivation, FeishuSecrets
from mgar_v3.sources.feishu_runtime import FeishuRuntime
from mgar_v3.sources.feishu_store import FeishuSources
from mgar_v3.sources.ingress_crypto import BodyCipher
from mgar_v3.super_agent.budget_domain import PriceQuote
from mgar_v3.super_agent.source_case_experiments import SourceCaseExperiments, build_case_experiment
from mgar_v3.super_agent.source_coding_live_model import ExperimentalDeepSeekModel
from mgar_v3.super_agent.source_coding_trial import current_trial
from mgar_v3.super_agent.source_feishu_channel import (
    FeishuNotificationChannel,
    FeishuNotificationTransport,
)
from mgar_v3.super_agent.source_group_checkout import GroupProjection, check_checkout
from mgar_v3.super_agent.source_group_diagnostics import group_diagnostics
from mgar_v3.super_agent.source_group_verifier import RepairVerifierConfig
from mgar_v3.super_agent.source_notification_ports import NotificationProfile
from mgar_v3.super_agent.source_operations_client import private_model

logger = logging.getLogger(__name__)
Sha = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class GroupProfile(Model):
    actor_id: str
    additional_actor_ids: tuple[str, ...] = ()
    source_root: Path
    projection: GroupProjection | None = Field(default=None, exclude_if=lambda value: value is None)
    state_root: Path
    upstream_tree: Sha
    repository_id: int = Field(gt=0)
    image_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    price: PriceQuote
    h12_evidence_sha256: Hash
    objective: str = Field(min_length=1)
    baseline_command: tuple[str, ...] = Field(min_length=1)
    read_paths: tuple[str, ...] = Field(min_length=1)
    write_paths: tuple[str, ...] = Field(min_length=1)
    working_directory: str = "."
    maximum_project_micros: Literal[2000000, 10000000]
    repair_verifier: RepairVerifierConfig | None = None


class GroupSource(Model):
    source_id: UUID
    config_revision: int = Field(ge=1)
    generation: int = Field(ge=1)
    repository: str
    base_commit: Sha
    receive_from: AwareDatetime
    receive_until: AwareDatetime
    review_ref: str = Field(min_length=1, max_length=256)
    owner_cookie: SecretStr
    ingress_body_key: SecretStr
    app_secret: SecretStr
    verification_token: SecretStr
    encrypt_key: SecretStr
    live_socket: bool = False
    profile: GroupProfile | None = None


class GroupConfig(Model):
    mode: Literal["shadow", "active"] = "shadow"
    intake_enabled: bool = True
    admission_enabled: bool = True
    worker_enabled: bool = False
    dispatcher_enabled: bool = False
    source: GroupSource | None = None
    poll_seconds: float = Field(default=2, ge=0.05, le=60)


class GroupService:
    def __init__(self, engine: Engine, config: GroupConfig):
        self.engine, self.config = engine, config
        self.manager: SourceCaseExperiments | None = None
        self._profile_lock = threading.Lock()
        self.runtime: FeishuRuntime | None = None
        self.channel: NotificationProfile | None = None
        self.model_http: httpx.Client | None = None
        self.errors: dict[str, str] = {}
        self.position: tuple[datetime, UUID] | None = None

    def source(self) -> GroupSource:
        if self.config.source is None:
            raise DomainError("GROUP_SOURCE_UNCONFIGURED", "No owner-selected Feishu source", 409)
        return self.config.source

    def connect_source(self) -> None:
        source = self.source()
        self.engine.source_ingress.cipher = BodyCipher(
            source.ingress_body_key.get_secret_value().encode("ascii")
        )
        sources = FeishuSources(self.engine)
        _, fs = sources.current(source.source_id)
        instance = sources.identities.registry.get_instance(source.source_id)
        if len(fs.chat_ids) != 1 or source.repository != self.engine.settings.repository:
            raise DomainError("GROUP_SCOPE", "One authorized group and repository required", 403)
        secret = FeishuSecrets(
            source.app_secret.get_secret_value(),
            source.verification_token.get_secret_value(),
            source.encrypt_key.get_secret_value(),
        )
        self.runtime = FeishuRuntime(
            sources,
            source.source_id,
            source.config_revision,
            source.generation,
            secret,
            FeishuActivation(
                source.source_id,
                source.config_revision,
                source.generation,
                source.receive_until,
                frozenset({"socket", "health"}),
                source.review_ref,
                "live",
            ),
        )
        channel = FeishuNotificationChannel(self.engine, instance.scope, lambda: secret)
        self.channel = NotificationProfile(
            instance.scope,
            instance.revision,
            ActorRef(
                scope=instance.scope, id_type="open_id", actor_id=fs.bot_open_id, actor_kind="bot"
            ),
            instance.channel_capabilities,
            channel,
            mode="live",
        )
        self.engine.source_notifications.register_profile(self.channel)

    def bind_worker(self, *, install: bool = False) -> UUID | None:
        with self._profile_lock:
            if self.manager is not None:
                return self.manager.default.profile.trial_id
            return self._bind_worker(install=install)

    def _bind_worker(self, *, install: bool) -> UUID | None:
        """Only an explicit Owner POST can create authority. Startup restores its exact bytes."""
        source = self.source()
        profile = source.profile
        if profile is None:
            return None
        manifest = digest(
            [
                source.source_id.hex,
                source.repository,
                source.base_commit,
                profile.model_dump(mode="json"),
            ]
        )
        with self.engine.transaction() as conn:
            current = conn.execute(
                "SELECT * FROM app.sa_coding_trial_authorizations WHERE project_id=%s "
                "AND source_instance_id=%s AND manifest_sha256=%s AND base_commit=%s "
                "ORDER BY created_at DESC LIMIT 1",
                (self.engine.settings.project_id, source.source_id, manifest, source.base_commit),
            ).fetchone()
        if current is None and not install:
            return None
        materialized = check_checkout(
            profile.source_root,
            profile.state_root,
            source.repository,
            source.base_commit,
            profile.upstream_tree,
            profile.projection,
        )
        if not self.engine.settings.deepseek_api_key:
            raise DomainError("GROUP_MODEL_UNCONFIGURED", "Model credential unavailable", 409)
        if self.model_http is None:
            self.model_http = httpx.Client(trust_env=False, follow_redirects=False, timeout=60)
        model = ExperimentalDeepSeekModel(
            self.model_http,
            self.engine.settings.deepseek_api_key.get_secret_value(),
            profile.price,
            thinking_mode="enabled",
            reasoning_effort="max",
        )
        experiment = build_case_experiment(
            self.engine,
            source.owner_cookie.get_secret_value(),
            source_id=source.source_id,
            actor_id=profile.actor_id,
            additional_actor_ids=profile.additional_actor_ids,
            source_root=profile.source_root,
            root=profile.state_root,
            upstream_commit=source.base_commit,
            upstream_tree=profile.upstream_tree,
            image_id=profile.image_id,
            price=profile.price,
            model=model,
            expires=current["valid_until"] if current else datetime.now(UTC) + timedelta(hours=23),
            manifest_sha256=manifest,
            h12_evidence_sha256=profile.h12_evidence_sha256,
            objective=profile.objective,
            baseline_command=profile.baseline_command,
            read_paths=profile.read_paths,
            write_paths=profile.write_paths,
            working_directory=profile.working_directory,
            repository_id=profile.repository_id,
            maximum_project_micros=profile.maximum_project_micros,
            existing_trial=current,
            expected_materialized=materialized,
            repair_verifier=profile.repair_verifier,
        )
        self.manager = SourceCaseExperiments(self.engine, {}, experiment)
        return experiment.profile.trial_id

    def readiness(self) -> dict[str, Any]:
        source, now = self.config.source, datetime.now(UTC)
        receive, coding, reply, slot = False, False, False, False
        reason = "GROUP_SOURCE_UNCONFIGURED"
        connected = False
        if source is not None and self.runtime is not None:
            connected = self.runtime.proof._epoch is not None
            try:
                self.runtime.current("socket")
                receive = source.receive_from <= now < source.receive_until
                reason = "ready" if receive else "outside_receive_window"
            except DomainError as exc:
                reason = exc.code
            with self.engine.transaction() as conn:
                if self.manager:
                    try:
                        current_trial(self.engine, conn, self.manager.default.profile)
                        coding = True
                        scheduler = self.engine.source_scheduler
                        limits = scheduler._configuration(conn, active=True).configuration.limits
                        occupied = scheduler._usage(conn)
                        resources = self.manager.default.profile.grant.resources
                        slot = (
                            limits.source_slots > 0
                            and occupied.slots < limits.slots
                            and occupied.cpu_millis + resources.cpu_millis <= limits.cpu_millis
                            and occupied.memory_mib + resources.memory_mib <= limits.memory_mib
                        )
                    except DomainError as exc:
                        reason = exc.code
                try:
                    config, settings = self.engine.source_notifications._config(
                        conn, source.source_id
                    )
                    self.engine.source_notifications._policy(
                        conn, settings, source.source_id, config["signed_by"]
                    )
                    reply = bool(
                        settings.enabled
                        and self.channel
                        and settings.profile_sha256 == self.channel.profile_sha256
                        and self.engine.settings.allow_external_write
                    )
                except DomainError:
                    pass
        active = self.config.mode == "active"
        scope: dict[str, Any] | None = None
        if source:
            scope = {
                "source_id": str(source.source_id),
                "repository": source.repository,
                "base_commit": source.base_commit,
                "receive_from": source.receive_from,
                "receive_until": source.receive_until,
            }
            if source.profile:
                profile = source.profile
                scope.update(
                    {
                        "actor_ids": [profile.actor_id, *profile.additional_actor_ids],
                        "read_paths": list(profile.read_paths),
                        "write_paths": list(profile.write_paths),
                        "command": list(profile.baseline_command),
                        "image_id": profile.image_id,
                        "maximum_project_micros": profile.maximum_project_micros,
                        "independent_verifier": bool(
                            profile.repair_verifier and (profile.repair_verifier.requirement_sha256s
                                                       or profile.repair_verifier.additional_probes)
                        ),
                    }
                )
        return {
            "mode": self.config.mode,
            "scope": scope,
            "diagnostics": group_diagnostics(self.engine, source.source_id, self.config.mode)
            if source
            else None,
            "platform_connected": connected and "socket" not in self.errors,
            "can_accept": bool(
                receive
                and connected
                and "socket" not in self.errors
                and active
                and self.config.intake_enabled
                and self.config.admission_enabled
                and coding
            ),
            "has_coding_slot": bool(active and self.config.worker_enabled and coding and slot),
            "can_reply": bool(active and self.config.dispatcher_enabled and reply),
            "reason": reason,
            "worker_reason": (
                "shadow"
                if not active
                else "worker_disabled"
                if not self.config.worker_enabled
                else "authorization_unavailable"
                if not coding
                else "waiting_capacity"
                if not slot
                else "ready"
            ),
            "reply_reason": (
                "shadow"
                if not active
                else "dispatcher_disabled"
                if not self.config.dispatcher_enabled
                else "permission_unavailable"
                if not reply
                else "ready"
            ),
            "errors": dict(self.errors),
        }

    def route_one(self) -> None:
        from mgar_v3.super_agent.source_group_routing import route_group_input

        source = self.source()
        if not self.config.intake_enabled or not self.runtime:
            return
        self.runtime.current("socket")
        using_shadow = self.config.mode == "shadow"
        start, after_id = self.position or (source.receive_from, UUID(int=0))
        with self.engine.transaction() as conn:
            row = conn.execute(
                "SELECT i.input_id,i.received_at FROM app.source_ingress_inputs i WHERE "
                "i.project_id=%s AND i.source_instance_id=%s AND i.received_at >= %s "
                "AND i.received_at < %s AND i.unavailable_at IS NULL "
                "AND i.metadata_expires_at>now() "
                "AND (i.received_at,i.input_id)>(%s,%s) AND NOT EXISTS "
                "(SELECT 1 FROM app.sa_group_routes r WHERE r.input_id=i.input_id "
                "AND (r.mode=%s OR r.mode='shadow')) ORDER BY i.received_at,i.input_id LIMIT 1",
                (
                    self.engine.settings.project_id,
                    source.source_id,
                    source.receive_from,
                    source.receive_until,
                    start,
                    after_id,
                    self.config.mode,
                ),
            ).fetchone()
        if row is None:
            self.position = None
            return
        # A refused input must not monopolize the head of the queue. The next sweep revisits it.
        self.position = row["received_at"], row["input_id"]
        submit = None
        if not using_shadow and self.config.admission_enabled and self.manager is not None:
            with self.engine.transaction() as conn:
                try:
                    current_trial(self.engine, conn, self.manager.default.profile)
                    submit = self.manager.admit
                except DomainError:
                    pass
        route_group_input(
            self.engine,
            source.owner_cookie.get_secret_value(),
            row["input_id"],
            source_id=source.source_id,
            repository=source.repository,
            base_commit=source.base_commit,
            submit=submit,
            shadow=using_shadow,
        )

    def work_one(self) -> None:
        if self.config.mode == "active" and self.config.worker_enabled and self.manager:
            self.manager.run_one()

    def dispatch_one(self) -> None:
        if self.config.mode == "active" and self.config.dispatcher_enabled and self.channel:
            transport = FeishuNotificationTransport(self.engine.source_notifications)
            Dispatcher(self.engine, transport).tick()

    def socket_finished(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        code = error.code if isinstance(error, DomainError) else "FEISHU_SOCKET_STOPPED"
        self.errors["socket"] = code
        logger.warning("group socket stopped: %s", code)
        if self.runtime and self.runtime.proof._epoch is not None:
            self.runtime.socket_lost(code)

    async def poll(self, operation: Callable[[], None], stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.to_thread(operation)
                self.errors.pop(operation.__name__, None)
            except Exception as exc:
                code = getattr(exc, "code", type(exc).__name__)
                if self.errors.get(operation.__name__) != code:
                    logger.warning("group operation %s: %s", operation.__name__, code)
                self.errors[operation.__name__] = code
            try:
                await asyncio.wait_for(stop.wait(), self.config.poll_seconds)
            except TimeoutError:
                pass


def create_application() -> FastAPI:
    from mgar_v3.api import create_app

    path = Path(os.environ["MGAR_GROUP_CONFIG"])
    config = private_model(path, GroupConfig)
    settings = Settings()
    if (settings.artifact_root.parent / "restore-hold.json").exists():
        raise RuntimeError("Review restored instance before group service activation")
    app = create_app(settings, run_background=False)
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def grouped(application: FastAPI) -> AsyncIterator[None]:
        async with lifespan(application):
            service = GroupService(application.state.engine, config)
            application.state.group_service = service
            stop = asyncio.Event()
            tasks: list[asyncio.Task[None]] = []
            socket_task = None
            try:
                if config.source is not None:
                    try:
                        service.connect_source()
                        service.bind_worker()
                    except DomainError as exc:
                        service.errors["worker_profile"] = exc.code
                    tasks = [
                        asyncio.create_task(service.poll(operation, stop))
                        for operation in (service.route_one, service.work_one, service.dispatch_one)
                    ]
                    if config.source.live_socket and service.runtime:
                        from mgar_v3.sources.feishu_sdk import FeishuSocketClient

                        client = FeishuSocketClient(
                            service.runtime,
                            live_gate=lambda: (
                                not stop.is_set()
                                and config.source is not None
                                and config.source.receive_from <= datetime.now(UTC)
                            ),
                        )
                        socket_task = asyncio.create_task(client.serve_live())
                        socket_task.add_done_callback(service.socket_finished)
                yield
            finally:
                stop.set()
                if socket_task:
                    socket_task.cancel()
                    await asyncio.gather(socket_task, return_exceptions=True)
                await asyncio.gather(*tasks)
                if service.model_http:
                    service.model_http.close()

    app.router.lifespan_context = grouped
    return app
