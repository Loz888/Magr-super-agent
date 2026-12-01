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
