"""Freeze the controlled sum regression in the independent Harness checkout."""

import hashlib
import json
import os
from pathlib import Path

import sa22_coding_support as support
from sa13_runtime_support import git

from mgar_v3.domain import digest
from mgar_v3.harness.workspace import _scan, _tree_hash
from mgar_v3.super_agent.source_group_verifier import RepairVerifierConfig, requirement_sha256

ROOT = Path(__file__).resolve().parents[1]
HARNESS = Path(os.environ.get("SA22_HARNESS_CHECKOUT", ROOT.parents[1] / "MAGR-Harness"))
PYTHON = Path(
    os.environ.get("SA22_HARNESS_PYTHON", HARNESS / "v3/.local/evaluation-venv/bin/python")
)
LOCK = ROOT / ".local/r03/sandbox-lock.json"
FIRST_REQUEST = "请修复 src/calc.py 中 total 的计算错误，保持测试不变 @_user_1"
SECOND_REQUEST = "请修复 src/calc.py 的 total 求和错误，单元素 [3] 应返回 3 @_user_1"
PROBE = """import hashlib,json,subprocess,sys
from pathlib import Path
from uuid import uuid4
child = subprocess.run([sys.executable, '-I', '-B', '-c',
    "import sys;sys.path.append('/workspace');from src.calc import total;print(total([3]))"],
    capture_output=True)
state = 'error'
if child.returncode == 0 and not child.stderr:
    state = {b'1\\n':'assertion_failed', b'3\\n':'passed'}.get(child.stdout, 'error')
print('HARNESS_PUBLIC_PROBE_V1 '+json.dumps({'plan_id':'sums',
    'asset_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    'cases':[{'id':'one','status':state}]}))
sys.exit(0 if state=='passed' else 1)
"""


def configure_verifier(engine, tmp_path, monkeypatch, independent=True, *, additional=()):
    built = json.loads(LOCK.read_bytes())["image_id"]
    monkeypatch.setattr(support, "IMAGE", built)
    install = support.install_coding_trial

    def configured(*args, **kwargs):
        source = kwargs["source_root"]
        files = _scan(source)[0]
        registry = tmp_path / "probes"
        sha = hashlib.sha256(PROBE.encode()).hexdigest()
        asset = registry / sha / "probe.py"
        asset.parent.mkdir(parents=True)
        asset.write_text(PROBE)
        for probe, code in additional:
            assert hashlib.sha256(code.encode()).hexdigest() == probe.probe_asset_sha256
            extra = registry / probe.probe_asset_sha256 / "probe.py"
            extra.parent.mkdir()
            extra.write_text(code)
        if independent:
            kwargs["repair_verifier"] = RepairVerifierConfig(
                python=PYTHON,
                harness_checkout=HARNESS,
                state_root=tmp_path / "evidence",
                probe_root=registry,
                image_lock=LOCK,
                repository=engine.settings.repository,
                base_commit=kwargs["upstream_commit"],
                baseline_tree=_tree_hash(files),
                super_agent_commit=git(ROOT, "rev-parse", "HEAD"),
                harness_commit=git(HARNESS, "rev-parse", "HEAD"),
                image_id=built,
                existing_tests_hash=digest(
                    {
                        "tests/test_calc.py": files["tests/test_calc.py"],
                        "::test-configuration-paths": digest([]),
                    }
                ),
                probe_asset_sha256=sha,
                probe_id="sums",
                case_ids=("one",),
                expected_failure_id="one",
                requirement_sha256s=tuple(
                    requirement_sha256(text) for text in (FIRST_REQUEST, SECOND_REQUEST)
                ),
                additional_probes=tuple(probe for probe, _ in additional),
            )
        return install(*args, **kwargs)

    monkeypatch.setattr(support, "install_coding_trial", configured)
