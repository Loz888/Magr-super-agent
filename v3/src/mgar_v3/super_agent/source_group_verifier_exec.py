"""Start the separately installed Harness CLI with an independently pinned runtime tree."""

import hashlib
import importlib.util
import subprocess
import sys
from pathlib import Path


def installed_matches(
    checkout: Path, revision: str, package: Path, *, harness: bool = False,
) -> bool:
    """Compare installed executable sources with named committed blobs."""
    tree = subprocess.check_output(
        ["git", "-C", str(checkout), "ls-tree", "-rz", revision, "--", "v3/src/mgar_v3"],
        stderr=subprocess.DEVNULL, timeout=30,
    )
    blobs = {}
    for row in tree.split(b"\0"):
        if row:
            header, path = row.split(b"\t", 1)
            blobs[path.decode().removeprefix("v3/src/mgar_v3/")] = header.split()[-1].decode()
    executable = {".py", ".mjs", ".cjs", ".go"}
    required = {name for name in blobs if Path(name).suffix in executable}
    if harness:
        # These offline evaluation modules are excluded by the Harness release wheel.
        # Every executable file actually installed is still checked below.
        trimmed = ("coordination_eval/", "benchmark/", "evaluation/", "quality_eval/")
        included = {
            "benchmark/__init__.py", "benchmark/domain.py", "benchmark/store.py",
            "evaluation/__init__.py", "evaluation/domain.py", "evaluation/store.py",
            "quality_eval/__init__.py", "quality_eval/h12_structural_probe.py",
        }
        required = {name for name in required if not name.startswith(trimmed) or name in included}
    required.update({"__init__.py", "cli.py", "domain.py"})
    # Check the installed code, including editable installs. Git IDs are generated
    # from the named committed objects, independently of the checkout's worktree.
    for file in package.rglob("*"):
        relative = file.relative_to(package).as_posix()
        if file.suffix not in executable or relative.startswith("_release/"):
            continue
        data = file.read_bytes()
        blob = b"blob " + str(len(data)).encode() + b"\0" + data
        if hashlib.sha1(blob).hexdigest() != blobs.get(relative):
            return False
        required.discard(relative)
    return not required


def main() -> int:
    checkout, revision, *args = sys.argv[1:]
    spec = importlib.util.find_spec("mgar_v3")
    if not spec or not spec.origin:
        return 3
    package = Path(spec.origin).resolve().parent
    if not installed_matches(Path(checkout), revision, package, harness=True):
        return 3
    from mgar_v3.cli import main as harness_main

    return harness_main(["harness", *args])


if __name__ == "__main__":
    raise SystemExit(main())
