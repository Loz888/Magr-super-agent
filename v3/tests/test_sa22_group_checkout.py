import pytest
from sa13_runtime_support import git

from mgar_v3.domain import DomainError
from mgar_v3.harness.workspace import _scan, _tree_hash
from mgar_v3.super_agent.source_group_checkout import GroupProjection, check_checkout


def checkout(root, repo, content):
    root.mkdir()
    git(root, "init", "--quiet")
    git(root, "remote", "add", "origin", "https://github.com/" + repo + ".git")
    (root / "code.py").write_text(content)
    (root / ".gitignore").write_text("private-ignored.txt\n")
    git(root, "add", ".")
    git(root, "commit", "--quiet", "-m", "freeze reviewed input")
    return git(root, "rev-parse", "HEAD"), git(root, "rev-parse", "HEAD^{tree}")


def test_owner_install_checks_actual_origin_head_mode_and_all_broker_visible_bytes(tmp_path):
    root, state = tmp_path / "repo", tmp_path / "state"
    commit, tree = checkout(root, "example/service", "n = 1\n")

    def verify():
        return check_checkout(root, state, "example/service", commit, tree, None)

    assert verify() == (commit, _tree_hash(_scan(root)[0]))
    for repository, base, git_tree in (
        ("other/service", commit, tree),
        ("example/service", "0" * 40, tree),
        ("example/service", commit, "0" * 40),
    ):
        with pytest.raises(DomainError, match="Checkout differs"):
            check_checkout(root, state, repository, base, git_tree, None)
    ignored = root / "private-ignored.txt"
    ignored.write_text("operator was not approving this input")
    with pytest.raises(DomainError, match="Checkout differs"):
        verify()
    ignored.unlink()
    code = root / "code.py"
    code.chmod(0o755)
    with pytest.raises(DomainError, match="Checkout differs"):
        verify()
    code.chmod(0o644)
    git(root, "update-index", "--assume-unchanged", "code.py")
    code.write_text("n = 2\n")
    with pytest.raises(DomainError, match="Checkout differs"):
        verify()


def test_projection_requires_both_approved_upstream_and_exact_materialized_freeze(tmp_path):
    root, projected, state = tmp_path / "upstream", tmp_path / "projection", tmp_path / "state"
    commit, tree = checkout(root, "example/service", "n = 1\n")
    local_commit, _ = checkout(projected, "example/local-projection", "n = 2\n")
    files_digest = _tree_hash(_scan(projected)[0])
    freeze = GroupProjection(
        upstream_checkout=root,
        materialized_commit=local_commit,
        materialized_tree_sha256=files_digest,
    )

    def verify(spec):
        return check_checkout(projected, state, "example/service", commit, tree, spec)

    assert verify(freeze) == (local_commit, files_digest)
    for change in (
        {"materialized_commit": commit},
        {"materialized_tree_sha256": "0" * 64},
        {"upstream_checkout": projected},
    ):
        with pytest.raises(DomainError, match="Checkout differs"):
            verify(freeze.model_copy(update=change))
    with pytest.raises(DomainError, match="Checkout differs"):
        verify(None)
