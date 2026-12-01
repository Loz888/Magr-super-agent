"""Deterministic Feishu group routing over canonical ingress and the existing coding queue."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from mgar_v3.domain import DomainError, digest
from mgar_v3.super_agent.fast_path_rules import parse_intent
from mgar_v3.super_agent.policy_domain import PolicyDefinition, PolicyFacts
from mgar_v3.super_agent.source_coding_domain import CodingCancelRequest

if TYPE_CHECKING:
    from datetime import datetime

    from mgar_v3.coordination.engine import Connection, Engine
    from mgar_v3.sources.ingress_domain import ItemMetadata
    from mgar_v3.super_agent.source_coding_domain import CodingMandate
    from mgar_v3.super_agent.source_correlation import _Input

Row = dict[str, Any]
Action = Literal["create", "attach", "status", "cancel", "clarify", "ignore"]
_ID = re.compile(r"(?<![0-9a-f-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-f-])", re.I)
_MENTION = re.compile(r"^\s*(?:@_user_\d+\s*|@\s+)")
_VERB = r"(?:修复|修改|实现|新增|编写|重构|添加|修一下|修好)"
_REQUEST = re.compile(
    r"^(?:/code\b|/编码|/mgar repair(?:\s|$)|(?:请(?:你)?(?:帮我)?|帮我|麻烦(?:你)?(?:帮我)?)"
    + _VERB
    + r"|fix\b|implement\b)",
    re.I,
)
_TRAILING = re.compile(
    r"[，,。；;！!]\s*(?:麻烦(?:你)?(?:帮我)?|请(?:你)?(?:帮我)?|帮我)"
    + r"(?:修一下|修复(?:一下)?|修好|改一下)[吧呀啊呢]?[。.!！]?\s*$"
)
_STATUS = re.compile(
    r"^(?:任务状态|查(?:询|一下)?(?:任务)?(?:状态|进度)|(?:这个|那个|这项|该)?(?:任务)?"
    r"(?:进度|状态)(?:如何|怎么样|怎样|到哪了|呢)?|做到哪了|修好了吗|做完了吗|"
    r"(?:这个|那个|之前的|上次的)(?:问题|任务)(?:好了没有|完成了吗|怎么样了))"
    r"[\s？?。！!:：]*(?:[（(][^()（）]{1,80}[)）])?$",
    re.I,
)
_CANCEL = re.compile(
    r"^(?:/mgar\s+cancel|(?:请)?取消(?:这个|该|当前)?(?:任务)?|停止(?:这个)?任务)"
    r"[\s。!！:：]*$",
    re.I,
)
_SUPPLEMENT = re.compile(
    r"^(?:我(?:来|再)?|请)?(?:补充|再补充|更正|纠正)|"
    r"^(?:复现步骤|日志如下|报错如下|测试结果|运行结果|错误信息|环境信息)[\s:：,，。]|"
    r"(?:刚才(?:的)?(?:任务|问题)|原(?:来的)?任务|上(?:次|面)(?:的|那条)|同一话题|上条消息|前一次|"
    r"刚才提到的|之前(?:说的|提到的)|(?:这次|第二次)(?:测试|运行)|"
    r"同一(?:问题|任务|\s*Issue)|原话题|(?:这|该)(?:份)?(?:日志|堆栈|错误输出)|复现步骤[：:])"
)


_READ_ONLY = re.compile(
    r"^(?:请(?:你)?(?:帮我)?|帮我|麻烦(?:你)?)(?:调查|解释|检查|分析|查清|定位|整理|查阅|查看)"
)


def is_repair_request(text: str) -> bool:
    """Recognize direct instructions; a copied quote or an embedded example is not an order."""
    text = text.strip()
    if _REQUEST.match(text):
        return True
    if any(mark in text for mark in ('"', "'", "“", "”", "「", "」", "：", ":", "\n")):
        return False
    return bool(_TRAILING.search(text))


def read_only_request(item: ItemMetadata, text: str) -> bool:
    return bool(_READ_ONLY.match(_MENTION.sub("", text.strip()))) or parse_intent(
        item, text
    ).command in {"ask", "investigate"}


def group_intent(item: ItemMetadata, text: str) -> tuple[Action, UUID | None]:
    """Called only with approved source metadata and body. Parse original Router commands first."""
    if item.operation == "edit":
        return "attach", None
    native = parse_intent(item, text)
    value = _MENTION.sub("", text.strip()).strip()
    value = re.sub(r"(?:\s+|^)@_user_\d+\s*$", "", value).strip()
    ids = {UUID(v) for v in _ID.findall(value)}
    if len(ids) > 1:
        return "clarify", None
    target = next(iter(ids), None)
    without_id = _ID.sub("", value).strip()
    if native.control_action == "cancel" or _CANCEL.fullmatch(without_id):
        return "cancel", target
    if _STATUS.fullmatch(without_id):
        return "status", target
    if value.startswith(("任务状态", "/mgar cancel", "取消任务")):
        return "clarify", None
    if native.command == "repair" or _REQUEST.match(value):
        return "create", None
    if _SUPPLEMENT.search(without_id) or (
        item.event.reply_to_entity_id
        and target is None
        and value.startswith(("另外", "还会", "出错", "还有"))
    ):
        return "attach", target
    if is_repair_request(value):
        return "create", None
    if _READ_ONLY.match(value) or native.command in {"ask", "investigate"}:
        return "clarify", None
    return "ignore", None


def _target(
    conn: Connection,
    source: _Input,
    repository: str,
    identifier: UUID | None,
    *,
    delegated_control: bool = False,
) -> Row | None:
    event = source.item.event
    thread = event.source_thread
    # Native IDs and reply entities are meaningful only within this installation/chat.
    parent = event.entity_id if source.item.operation == "edit" else event.reply_to_entity_id
    if not (identifier or parent or thread.native_thread_id):
        return None
    filters = [
        "b.project_id=%s",
        "b.source_instance_id=%s",
        "h.repository=%s",
        "i.metadata #>> '{event,source_thread,conversation_id}'=%s",
    ]
    values: list[Any] = [
        source.ref.project_id,
        source.ref.source_instance_id,
        repository,
        thread.conversation_id,
    ]
    if delegated_control and identifier:
        filters.append(
            "(b.identity_id=%s OR EXISTS (SELECT 1 FROM app.source_role_bindings rb "
            "JOIN app.source_task_controllers t USING(binding_id,project_id) WHERE rb.active "
            "AND t.active AND rb.identity_id=%s AND rb.conversation_key=%s "
            "AND t.ticket_id=b.ticket_id AND t.project_id=b.project_id))"
        )
        values.extend(
            [source.row["identity_id"], source.row["identity_id"], thread.conversation_key]
        )
    else:
        filters.append("b.identity_id=%s")
        values.append(source.row["identity_id"])
    if identifier:
        filters.append("(b.ticket_id=%s OR b.run_id=%s)")
        values.extend([identifier, identifier])
    if thread.native_thread_id:
        filters.append(
            "coalesce(i.metadata #>> '{event,source_thread,native_thread_id}',"
            "i.metadata #>> '{event,entity_id}')=%s"
        )
        values.append(thread.native_thread_id)
    if parent:
        filters.append(
            "(i.metadata #>> '{event,entity_id}'=%s OR EXISTS (SELECT 1 FROM "
            "app.sa_group_routes p JOIN app.source_ingress_inputs x USING(input_id) WHERE "
            "p.mode='active' AND p.run_id=b.run_id AND x.metadata #>> '{event,entity_id}'=%s))"
        )
        values.extend([parent, parent])
    rows = conn.execute(
        "SELECT b.ticket_id,b.run_id,b.coding_id,b.revision,b.state,r.execution_epoch,r.status "
        "FROM app.sa_coding_bindings b JOIN app.source_ingress_inputs i USING(input_id) "
        "JOIN app.runs r ON r.run_id=b.run_id JOIN app.threads h ON h.thread_id=b.thread_id "
        "WHERE " + " AND ".join(filters) + " LIMIT 2",
        values,
    ).fetchall()
    return rows[0] if len(rows) == 1 else None


def _metadata_allowed(
    engine: Engine, conn: Connection, row: Row, repository: str, base_commit: str, shadow: bool
) -> bool:
    item, grant = engine.source_ingress._readable(conn, row)
    event = item.event
    if (
        event.scope.source_kind != "feishu"
        or event.provenance != "verified_source"
        or event.addressed != "mention"
        or event.sender.actor_kind != "human"
        or event.historical_backfill
        or item.operation not in {"create", "edit"}
        or (not shadow and row["context_only"] and item.operation != "edit")
    ):
        return False
    if (
        item.operation == "edit"
        and conn.execute(
            "SELECT 1 FROM app.sa_fast_path_origins WHERE input_id=%s "
            "AND (historical OR buffered OR gap OR old)",
            (row["input_id"],),
        ).fetchone()
    ):
        return False
    rule = engine.source_policies._current(conn, grant["policy_id"])
    policy = PolicyDefinition.model_validate(rule["definition"])
    roles, _ = engine.source_policies._roles(conn, event.sender, event.source_thread, None)
    boundaries = policy.execution.repositories
    within_repository = any(
        r.repository.lower() == repository and r.base_sha == base_commit for r in boundaries
    )
    if not boundaries and repository == engine.settings.repository.lower():
        # Shadow has no execution grant. A read-only project may still answer its own
        # existing tickets if the owner kept a live notification permission.
        within_repository = shadow or bool(
            policy.notification.enabled
            and conn.execute(
                "SELECT 1 FROM app.sa_coding_bindings b JOIN app.threads h USING(thread_id) "
                "WHERE b.project_id=%s AND b.source_instance_id=%s AND b.identity_id=%s "
                "AND h.repository=%s LIMIT 1",
                (row["project_id"], row["source_instance_id"], row["identity_id"], repository),
            ).fetchone()
        )
    return bool(
        not rule["revoked"]
        and policy.mode != "disabled"
        and (shadow or policy.mode != "shadow")
        and {"requester", "context_provider"}.issubset(roles)
        and repository == engine.settings.repository.lower()
        and within_repository
    )


def _save(
    conn: Connection, row: Row, mode: str, action: Action, reason: str, target: Row | None = None
) -> Row:
    ids = target or {}
    saved = conn.execute(
        "INSERT INTO app.sa_group_routes(input_id,project_id,source_instance_id,mode,action,"
        "reason,coding_id,ticket_id,run_id,action_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "RETURNING *",
        (
            row["input_id"],
            row["project_id"],
            row["source_instance_id"],
            mode,
            action,
            reason,
            ids.get("coding_id"),
            ids.get("ticket_id"),
            ids.get("run_id"),
            ids.get("action_id"),
        ),
    ).fetchone()
    assert saved is not None
    return saved


def route_group_input(
    engine: Engine,
    cookie: str,
    input_id: UUID,
    *,
    source_id: UUID,
    repository: str,
    base_commit: str,
    submit: Callable[[UUID], Row] | None = None,
    shadow: bool = True,
) -> Row:
    """Classify a retained Feishu input after permission checks and commit its effects once."""
    from mgar_v3.super_agent.source_replies import queue_reply

    mode = "shadow" if shadow else "active"
    with engine.transaction() as conn:
        engine.source_coding._console(conn, cookie)
        row = conn.execute(
            "SELECT * FROM app.source_ingress_inputs WHERE input_id=%s AND project_id=%s "
            "AND source_instance_id=%s FOR UPDATE",
            (input_id, engine.settings.project_id, source_id),
        ).fetchone()
        if row is None:
            raise DomainError("GROUP_INPUT_UNKNOWN", "Canonical input unavailable", 404)
        prior = conn.execute(
            "SELECT * FROM app.sa_group_routes WHERE input_id=%s AND mode=%s", (input_id, mode)
        ).fetchone()
        try:
            allowed = _metadata_allowed(engine, conn, row, repository, base_commit, shadow)
        except DomainError:
            allowed = False
        if prior is not None:
            if allowed:
                return prior
            return {
                "input_id": input_id,
                "mode": mode,
                "action": "ignore",
                "reason": "source_denied",
            }
        if not allowed:
            return _save(conn, row, mode, "ignore", "source_denied")
        source = engine.source_correlations._input(conn, input_id)
        action, identifier = group_intent(source.item, source.text)
        target = None
        reason = "explicit_intent"
        if action == "clarify" and read_only_request(source.item, source.text):
            reason = "read_only_request"
        if action in {"status", "attach", "cancel"}:
            target = _target(
                conn, source, repository, identifier, delegated_control=action == "cancel"
            )
            if target is None:
                action, reason = "clarify", "target_required"
        if action == "cancel" and target is not None:
            event = source.item.event
            roles, controlled = engine.source_policies._roles(
                conn, event.sender, event.source_thread, target["ticket_id"]
            )
            decision = engine.source_policies._evaluate(
                source.definition,
                "admission",
                event.sender,
                event.source_thread,
                PolicyFacts(
                    event_kind=event.event_kind,
                    request_kind="follow_up",
                    ticket_id=target["ticket_id"],
                    repository=repository,
                ),
                roles,
                engine.source_ingress.now(conn),
                controlled,
            )
            if not (decision.allowed or shadow and decision.would_allow):
                action, reason, target = "clarify", "control_denied", None
        if action == "create" and not shadow:
            if submit is None or source.definition.mode != "auto_repair":
                action, reason = "clarify", "coding_unavailable"
            else:
                target = submit(input_id)
                if not target or not all(
                    target.get(k) for k in ("coding_id", "ticket_id", "run_id")
                ):
                    raise DomainError("GROUP_BINDING_MISSING", "No durable coding binding", 409)
        if target is not None and not shadow:
            if action == "attach":
                engine._event(
                    conn,
                    target["run_id"],
                    "source_group_context_attached",
                    input_id=str(input_id),
                    version=source.ref.version_fingerprint,
                    source_state_sha256=source.ref.state_sha256,
                )
            if action == "cancel" and target["state"] == "admitted":
                engine.source_coding.cancel(
                    cookie,
                    CodingCancelRequest(
                        request_id=input_id,
                        coding_id=target["coding_id"],
                        run_id=target["run_id"],
                        expected_epoch=target["execution_epoch"],
                        expected_revision=target["revision"],
                        review_ref="authorized-source-group-control",
                    ),
                )
        saved = _save(conn, row, mode, action, reason, target)
        if not shadow and action in {"clarify", "status", "attach", "cancel"}:
            reply = queue_reply(engine, cookie, input_id, group_response=True)
            saved["action_id"] = reply["action_id"]
            conn.execute(
                "UPDATE app.sa_group_routes SET action_id=%s WHERE input_id=%s AND mode='active'",
                (reply["action_id"], input_id),
            )
        return saved


def _group_route(conn: Connection, source: _Input) -> Row | None:
    return conn.execute(
        "SELECT * FROM app.sa_group_routes WHERE input_id=%s AND source_instance_id=%s "
        "AND project_id=%s AND mode='active' AND action IN "
        "('clarify','attach','status','cancel')",
        (source.ref.input_id, source.ref.source_instance_id, source.ref.project_id),
    ).fetchone()


def group_reply_allowed(engine: Engine, conn: Connection, source: _Input) -> bool:
    route = _group_route(conn, source)
    event = source.item.event
    if (
        route is None
        or event.scope.source_kind != "feishu"
        or event.addressed != "mention"
        or event.sender.actor_kind != "human"
        or event.provenance != "verified_source"
        or event.historical_backfill
        or source.definition.mode not in {"auto_repair", "auto_investigate"}
    ):
        return False
    if route["action"] == "clarify":
        return True
    target = _target(
        conn,
        source,
        engine.settings.repository.lower(),
        route["ticket_id"],
        delegated_control=route["action"] == "cancel",
    )
    return target is not None and target["run_id"] == route["run_id"]


def group_reply_text(engine: Engine, conn: Connection, cookie: str, source: _Input) -> str:
    from mgar_v3.super_agent import source_trial_status

    route = _group_route(conn, source)
    if route is None or not group_reply_allowed(engine, conn, source):
        raise DomainError("GROUP_REPLY_SCOPE", "No current authorized group route", 403)
    ticket = str(route["ticket_id"])
    if route["action"] == "status":
        return source_trial_status.reply(engine, conn, cookie, source, ticket)
    if route["action"] == "attach":
        return f"已将本条补充记录到任务 {ticket}。"
    if route["action"] == "cancel":
        return f"已取消任务 {ticket} 的编码授权。"
    if route["reason"] == "control_denied":
        return "当前发言人没有该任务的取消权限。"
    if route["reason"] == "read_only_request":
        return "本群后台入口处理编码和已有任务。源码调查或解释请使用已授权的仓库只读问答入口。"
    if route["reason"] == "coding_unavailable":
        return "当前群尚未启用编码受理。"
    return "请提供任务号，或回复原始任务消息并说明要查询、补充或取消的任务。"


def group_context(
    engine: Engine,
    conn: Connection,
    mandate: CodingMandate,
    *,
    through: datetime | None = None,
) -> tuple[tuple[str, ...], str]:
    """Load bounded follow-ups as untrusted context only with current model-input permission."""
    rows = conn.execute(
        "SELECT i.*,e.safe_payload->>'source_state_sha256' AS frozen_state FROM "
        "app.sa_group_routes g JOIN app.source_ingress_inputs i USING(input_id) "
        "JOIN app.run_events e ON e.run_id=g.run_id AND e.kind='source_group_context_attached' "
        "AND e.safe_payload->>'input_id'=g.input_id::text WHERE g.run_id=%s AND "
        "g.mode='active' AND g.action='attach' AND g.created_at<=coalesce(%s,clock_timestamp()) "
        "ORDER BY g.created_at DESC,g.input_id LIMIT 8",
        (mandate.target.run_id, through),
    ).fetchall()
    texts, refs = [], []
    for row in reversed(rows):
        if row["identity_id"] != mandate.origin.identity_id or not row["frozen_state"]:
            continue
        try:
            _, grant = engine.source_ingress._readable(conn, row)
            if not grant["model_input"]:
                continue
            src = engine.source_correlations._input(conn, row["input_id"])
        except DomainError:
            continue  # Redacted/superseded follow-ups may no longer enter a model call.
        if src.ref.state_sha256 == row["frozen_state"]:
            texts.append(src.text[:1000])
            refs.append(src.ref.model_dump(mode="json"))
    revision = digest([mandate.context_sha256, refs]) if refs else mandate.context_sha256
    return tuple(texts), revision
