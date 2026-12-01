"""Verifier release labels must match the actually installed business code."""

from sa13_runtime_support import git

from mgar_v3.super_agent.source_group_verifier_exec import installed_matches


def test_changed_added_or_missing_service_bytes_do_not_match_release(tmp_path):
    pkg = tmp_path / "v3/src/mgar_v3"
    (pkg / "super_agent").mkdir(parents=True)
    for filename in ("__init__.py", "cli.py", "domain.py", "super_agent/service.py"):
        (pkg / filename).write_text("value = 1\n")
    git(tmp_path, "init", "--quiet")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "--quiet", "-m", "Frozen installation")
    commit = git(tmp_path, "rev-parse", "HEAD")
    assert installed_matches(tmp_path, commit, pkg)

    extra = pkg / "extra.py"
    extra.write_text("pass\n")
    assert not installed_matches(tmp_path, commit, pkg)
    extra.unlink()
    service = pkg / "super_agent/service.py"
    service.write_text("value = 2\n")
    assert not installed_matches(tmp_path, commit, pkg)
    service.unlink()
    assert not installed_matches(tmp_path, commit, pkg)


def test_legacy_freeze_and_unrelated_request_cannot_verify_same_tree(tmp_path):
    from sa22_group_verifier_support import FIRST_REQUEST, SECOND_REQUEST

    from mgar_v3.domain import digest
    from mgar_v3.harness.contracts import WorkspaceSnapshot
    from mgar_v3.super_agent.source_group_verifier import (
        RepairVerifierConfig,
        evaluate_candidate,
        requirement_sha256,
    )

    original = requirement_sha256(FIRST_REQUEST)
    equivalent = requirement_sha256(FIRST_REQUEST.replace("@_user_1", "@_user_2"))
    other = requirement_sha256("请修复金额字符串格式化的精度错误")
    assert original == equivalent and original != other
    config = RepairVerifierConfig(
        python=tmp_path, harness_checkout=tmp_path, state_root=tmp_path,
        probe_root=tmp_path, image_lock=tmp_path, repository="example/demo",
        base_commit="1" * 40, baseline_tree="b" * 64, super_agent_commit="2" * 40,
        harness_commit="3" * 40, image_id="sha256:" + "4" * 64, existing_tests_hash="5" * 64,
        probe_asset_sha256="6" * 64, probe_id="sums", case_ids=("one",), expected_failure_id="one",
    )
    scoped = RepairVerifierConfig.model_validate({
        **config.model_dump(),
        "requirement_sha256s": [original, requirement_sha256(SECOND_REQUEST)],
    })
    assert "requirement_sha256s" not in config.model_dump()
    assert digest(scoped.model_dump(mode="json")) != digest(config.model_dump(mode="json"))
    tree = WorkspaceSnapshot(workspace_id="same", tree_hash="f" * 64,
                             files={"src/calc.py": "def total(values): return sum(values)"})
    request = {"baseline_tree": config.baseline_tree, "final_tree": tree.tree_hash}
    for deployment, scope in ((config, original), (scoped, other)):
        result = evaluate_candidate(deployment, tmp_path / "base", tree, request, requirement=scope)
        assert result["status"] == "incomplete"
        assert result["checks"][0]["requirement_id"] == "requirement-scope"
        assert not (tmp_path / digest(request)).exists()


def test_requirement_digest_preserves_code_identifiers_and_whitespace():
    from mgar_v3.super_agent.source_group_verifier import requirement_sha256

    source = "修复 @cache 装饰器，保留字符串 'a  b'"
    assert requirement_sha256("@_user_9 " + source) == requirement_sha256(source + " @_user_1")
    assert requirement_sha256(source) != requirement_sha256(source.replace("@cache", "@timeout"))
    assert requirement_sha256(source) != requirement_sha256(source.replace("a  b", "a b"))
