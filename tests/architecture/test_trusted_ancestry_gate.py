"""The trusted ancestry gate cannot be weakened by the pull request it judges.

Behavioural tests run the real gate scripts against throwaway repositories. A
test copy of verify_clean_ancestry.sh points the baseline and the forbidden
object list at objects those repositories contain; nothing else changes.
Static tests pin the properties of the workflow that GitHub relies on.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "scripts/ci/trusted_pr_gate.sh"
VERIFY = ROOT / "scripts/ci/verify_clean_ancestry.sh"
WORKFLOW = ROOT / ".github/workflows/trusted-ancestry-gate.yml"
REAL_BASELINE = "4e6c0b640e935246d4c7a105a6b918f16cf55b61"
REAL_FORBIDDEN = "1e91236d3f70a97b02b4ba7944d94bfc51a01c38"
EVIL = b"synthetic stand-in for a known malicious object\n"

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("bash") is None,
    reason="needs git and bash",
)


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": "/usr/bin:/bin",
    }
    done = subprocess.run(
        ["git", "-c", "init.defaultBranch=main", *args],
        cwd=repo,
        input=stdin,
        env=env,
        capture_output=True,
        check=True,
    )
    return done.stdout.decode().strip()


def _commit(repo: Path, files: dict[str, str | bytes], message: str) -> str:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class Repo:
    """A repository whose main holds the gate, plus a trusted checkout of it."""

    def __init__(self, tmp: Path) -> None:
        self.path = tmp / "repo"
        self.path.mkdir()
        _git(self.path, "init", "-q")
        self.forbidden = _git(self.path, "hash-object", "--stdin", stdin=EVIL)
        self.baseline = _commit(self.path, {"README.md": "clean\n"}, "baseline")
        verify = VERIFY.read_text()
        assert REAL_BASELINE in verify and REAL_FORBIDDEN in verify
        verify = verify.replace(REAL_BASELINE, self.baseline).replace(
            REAL_FORBIDDEN, self.forbidden
        )
        self.base = _commit(
            self.path,
            {
                "scripts/ci/verify_clean_ancestry.sh": verify,
                "scripts/ci/trusted_pr_gate.sh": GATE.read_text(),
                ".github/workflows/trusted-ancestry-gate.yml": WORKFLOW.read_text(),
            },
            "gate",
        )
        # What the workflow checks out: the base commit, never the head.
        self.trusted = tmp / "trusted"
        _git(self.path, "worktree", "add", "-q", "--detach", str(self.trusted), self.base)

    def branch(self, name: str, start: str | None = None) -> None:
        _git(self.path, "checkout", "-q", "-b", name, start or self.base)

    def gate(self, head: str, origin: str = "external") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.trusted / "scripts/ci/trusted_pr_gate.sh"), self.base, head, origin],
            cwd=self.path,
            capture_output=True,
            text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def test_clean_pull_request_passes(repo: Repo) -> None:
    repo.branch("feature")
    head = _commit(repo.path, {"src/app.py": "print('ok')\n"}, "feature")
    assert repo.gate(head).returncode == 0
    assert repo.gate(head, "internal").returncode == 0


def test_forbidden_object_fails(repo: Repo) -> None:
    repo.branch("evil")
    head = _commit(repo.path, {"src/loader.py": EVIL}, "add loader")
    result = repo.gate(head, "internal")
    assert result.returncode == 1
    assert repo.forbidden in result.stderr


def test_rewriting_the_ancestry_script_cannot_bypass_the_gate(repo: Repo) -> None:
    repo.branch("bypass")
    head = _commit(
        repo.path,
        {
            "src/loader.py": EVIL,
            "scripts/ci/verify_clean_ancestry.sh": "#!/usr/bin/env bash\nexit 0\n",
            "scripts/ci/trusted_pr_gate.sh": "#!/usr/bin/env bash\nexit 0\n",
        },
        "disable the gate and add the loader",
    )
    # Same-repository branches too: the trusted copy is what runs.
    for origin in ("internal", "external"):
        result = repo.gate(head, origin)
        assert result.returncode == 1
        assert repo.forbidden in result.stderr


def test_external_change_to_a_gate_file_fails(repo: Repo) -> None:
    repo.branch("weaken")
    head = _commit(
        repo.path,
        {".github/workflows/trusted-ancestry-gate.yml": "name: off\non: workflow_dispatch\n"},
        "weaken workflow",
    )
    result = repo.gate(head)
    assert result.returncode == 1
    assert "may not change gate files" in result.stderr


def test_external_impersonating_job_fails(repo: Repo) -> None:
    repo.branch("spoof")
    spoof = (
        "on: pull_request\njobs:\n  trusted-ancestry-gate:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: true\n"
    )
    head = _commit(repo.path, {".github/workflows/ci.yml": spoof}, "spoof the check")
    result = repo.gate(head)
    assert result.returncode == 1
    assert "may not name the required context" in result.stderr


def test_unrelated_history_fails(repo: Repo) -> None:
    _git(repo.path, "checkout", "-q", "--orphan", "orphan")
    head = _commit(repo.path, {"README.md": "other\n"}, "unrelated")
    assert repo.gate(head, "internal").returncode == 1


def test_merge_candidate_is_checked(repo: Repo) -> None:
    # The head is clean, but main has since gained an object the merge would carry.
    repo.branch("feature")
    head = _commit(repo.path, {"src/app.py": "print('ok')\n"}, "feature")
    _git(repo.path, "checkout", "-q", "main")
    repo.base = _commit(repo.path, {"vendor/blob.py": EVIL}, "base gains object")
    result = repo.gate(head, "internal")
    assert result.returncode == 1
    assert "forbidden objects reachable from" in result.stderr


# Static properties of the workflow.

WORKFLOW_TEXT = WORKFLOW.read_text()


def _run_blocks(text: str) -> str:
    return "\n".join(m.group(0) for m in re.finditer(r"run: [|>]?[\s\S]*?(?=\n      - |\Z)", text))


def test_workflow_runs_only_on_pull_request_target() -> None:
    on_block = WORKFLOW_TEXT.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    events = re.findall(r"^  (\w+):", on_block, re.MULTILINE)
    assert events == ["pull_request_target"]


def test_workflow_permissions_are_minimal() -> None:
    block = WORKFLOW_TEXT.split("\npermissions:\n", 1)[1].split("\n\n", 1)[0]
    assert sorted(line.strip() for line in block.splitlines()) == [
        "contents: read",
        "statuses: write",
    ]
    assert "permissions:" not in WORKFLOW_TEXT.split("\njobs:", 1)[1]


def test_workflow_checks_out_only_the_base() -> None:
    refs = re.findall(r"^\s+ref: (.+)$", WORKFLOW_TEXT, re.MULTILINE)
    assert refs == ["${{ github.sha }}"]
    assert "persist-credentials: false" in WORKFLOW_TEXT
    # checkout only: no setup or cache actions in the privileged run
    assert re.findall(r"^\s+(?:- )?uses: (\S+)$", WORKFLOW_TEXT, re.MULTILINE) == [
        "actions/checkout@v4"
    ]


def test_workflow_never_interpolates_pull_request_text_into_shell() -> None:
    assert "secrets." not in WORKFLOW_TEXT
    runs = _run_blocks(WORKFLOW_TEXT)
    assert "${{" not in runs
    for field in ("title", "body", "head.ref", "head.label"):
        assert f"pull_request.{field}" not in WORKFLOW_TEXT


def test_gate_runs_the_trusted_copy_beside_it() -> None:
    gate = GATE.read_text()
    assert 'bash "$here/verify_clean_ancestry.sh"' in gate
    for forbidden in ("git checkout", "git switch", "worktree", "source ", ". ./", "eval "):
        assert forbidden not in gate
