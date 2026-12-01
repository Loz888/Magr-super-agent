"""Replay the public SA22 development draft through the Feishu group intent classifier."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from sa22_routing_inputs import DRAFT_SHA256, REPOSITORY, development_inputs, draft_rows

from mgar_v3.sources.ingress_domain import ItemMetadata
from mgar_v3.super_agent.source_group_routing import group_intent


def predict(row):
    # Inputs come from the existing public fixture renderer. Labels are loaded only by replay().
    f = row["event_facts"]
    scope, actor, event = f["scope"], f["trusted_actor"], f["event"]
    if row["source_kind"] != "feishu":
        return "not_run", None, "outside_feishu_group_scope"
    if not (
        actor["binding_active"]
        and actor["kind"] == "human"
        and {"context_provider", "requester"} <= set(actor["current_roles"])
        and f["current_policy"]["receive_enabled"]
        and scope["source_enabled"]
        and REPOSITORY in scope["repository_scope"]
        and event["ttl_valid"]
        and f["addressing"]["verified_direct_or_mention"]
        and not event["deleted"]
        and not event["duplicate_basis"]
        and not event["already_consumed"]
        and event["origin"] != "historical_backfill"
    ):
        return "ignore", None, "metadata_gate"
    install = dict(
        source_kind="feishu",
        source_instance_id=uuid5(NAMESPACE_URL, scope["installation"]),
        tenant_id=scope["tenant"],
        installation_id=scope["installation"],
    )
    item = ItemMetadata.model_validate(
        dict(
            entity_namespace="message",
            operation="create",
            event=dict(
                scope=install,
                project_id="sa22-public-dev",
                source_revision=1,
                delivery_id=event["event_id"],
                remote_event_id=event["canonical_id"],
                entity_id=event["canonical_id"],
                entity_revision={"origin": "derived", "value": "1"},
                event_kind=event["type"],
                source_thread=dict(
                    scope=install,
                    conversation_id=scope["conversation_id"],
                    native_thread_id=scope["native_thread_id"],
                ),
                sender=dict(
                    scope=install, actor_id=actor["actor_id"], actor_kind="human", id_type="open_id"
                ),
                addressed="mention",
                occurred_at=row["occurred_at"],
                received_at=row["occurred_at"],
                verification_ref="synthetic-development-fixture",
                provenance="verified_source",
            ),
        )
    )
    action, identifier = group_intent(item, row["text"])
    if action in {"status", "attach", "cancel"}:
        targets = [
            t
            for t in f["task_registry"]
            if t["active"]
            and t["repository"] == REPOSITORY
            and t["installation"] == scope["installation"]
            and t["conversation_id"] == scope["conversation_id"]
            and (identifier is None or str(identifier) == t["ticket_id"])
        ]
        if len(targets) != 1:
            return "ask", None, "ambiguous_or_missing_target"
        if action == "cancel" and not f["controller_membership"]["active"]:
            return "ask", None, "controller_permission_missing"
        return "attach", targets[0]["ticket_id"], action
    return ("ask" if action == "clarify" else action), None, "group_intent"


def replay():
    outcomes = {r["case_id"]: predict(r) for r in development_inputs()}
    cases = []
    for row in draft_rows():
        action, target, reason = outcomes[row["case_id"]]
        expected = row["expected_action"]
        correct = action == expected and (action != "attach" or target == row["task_ref"])
        cases.append(
            dict(
                case_id=row["case_id"],
                predicted=action,
                expected=expected,
                predicted_target=target,
                expected_target=row["task_ref"],
                reason=reason,
                outcome="not_run" if action == "not_run" else "match" if correct else "mismatch",
            )
        )
    return dict(
        schema="sa22-public-group-routing-development-v1",
        dataset_sha256=DRAFT_SHA256,
        classifier_sha256=hashlib.sha256(
            (
                Path(__file__).resolve().parents[1]
                / "src/mgar_v3/super_agent/source_group_routing.py"
            ).read_bytes()
        ).hexdigest(),
        scope="public synthetic development inputs; Feishu group repair intents only",
        operator_review="PENDING",
        independent_holdout="NOT_RUN",
        model_calls=0,
        counts=dict(Counter(c["outcome"] for c in cases)),
        cases=cases,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    report = replay()
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
