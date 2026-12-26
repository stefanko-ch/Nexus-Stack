"""Tests for .github/scripts/check-release-notes.py (#736).

Each test builds a small repository with a tag, some commits and a release
branch, and runs the real script in it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github" / "scripts" / "check-release-notes.py"
WORKFLOW = ROOT / ".github" / "workflows" / "release-please.yml"

CONFIG = {
    "changelog-sections": [
        {"type": "feat", "section": "Features"},
        {"type": "chore", "section": "Maintenance", "hidden": False},
        {"type": "test", "section": "Tests", "hidden": True},
    ]
}


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.git("init", "-q", "-b", "main")
        (path / "release-please-config.json").write_text(json.dumps(CONFIG))
        self.git("add", ".")
        self.commit("chore(main): release 1.0.0")
        self.git("tag", "v1.0.0")

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        safe = ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
        return subprocess.run(
            ["git", *identity, *safe, *args],
            cwd=self.path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, subject: str) -> str:
        self.git("commit", "-q", "--allow-empty", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def check(self, changelog: str, body: str | None) -> tuple[int, str]:
        """Run the script with this changelog on the release branch and this
        release pull request. ``None`` means there is no pull request."""
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "--detach")
        (self.path / "CHANGELOG.md").write_text(changelog)
        self.git("add", "CHANGELOG.md")
        self.commit("chore(main): release 1.1.0")
        self.git("update-ref", "refs/remotes/origin/release-please--branches--main", "HEAD")
        self.git("checkout", "-q", "main")
        pull_requests = self.path / "pr.json"
        pull_requests.write_text(json.dumps([] if body is None else [{"number": 9, "body": body}]))
        result = subprocess.run(
            [sys.executable, str(SCRIPT), head, str(pull_requests)],
            cwd=self.path,
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode, result.stdout + result.stderr


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def notes(*shas: str) -> str:
    entries = "".join(f"* something ([abc](https://x/commit/{sha}))\n" for sha in shas)
    return f"## [1.1.0] (2026-01-02)\n\n### Features\n\n{entries}"


OLDER = "\n## [1.0.0] (2026-01-01)\n\n* older\n"


def test_complete_notes_pass(repo: Repo) -> None:
    text = notes(repo.commit("feat: One (#1)"), repo.commit("chore(deps)!: Two (#2)"))
    code, output = repo.check("# Changelog\n\n" + text + OLDER, text)
    assert code == 0, output
    assert "All 2 commit(s) since v1.0.0" in output


@pytest.mark.parametrize("dropped_from", ["changelog", "body"])
def test_a_dropped_commit_fails_and_is_named(repo: Repo, dropped_from: str) -> None:
    first, second = repo.commit("feat: One (#1)"), repo.commit("feat(x): Two (#2)")
    whole, partial = notes(first, second), notes(first)
    changelog, body = (partial, whole) if dropped_from == "changelog" else (whole, partial)
    code, output = repo.check(changelog, body)
    assert code == 1
    assert f"{second[:8]} feat(x): Two (#2)" in output
    assert first[:8] not in output
    place = "CHANGELOG.md on" if dropped_from == "changelog" else "description of pull request #9"
    assert place in output


def test_an_entry_below_an_older_release_does_not_count(repo: Repo) -> None:
    first, second = repo.commit("feat: One (#1)"), repo.commit("feat: Two (#2)")
    old = f"\n## [1.0.0]\n\n* old ([abc](https://x/commit/{second}))\n"
    code, output = repo.check(notes(first) + old, notes(first, second))
    assert code == 1
    assert second[:8] in output


def test_an_entry_added_by_hand_counts_by_its_number(repo: Repo) -> None:
    repo.commit("feat: One (#12)")
    by_hand = "## [1.1.0]\n\n* One ([#12](https://x/issues/12))\n"
    assert repo.check(by_hand, by_hand)[0] == 0
    longer = by_hand.replace("12", "123")
    assert repo.check(longer, longer)[0] == 1


def test_hidden_types_are_not_expected(repo: Repo) -> None:
    repo.commit("test: Nobody lists this (#1)")
    code, output = repo.check("", None)
    assert code == 0, output


@pytest.mark.parametrize(
    "message",
    ["test!: Drop it (#1)", "test: Drop it (#1)\n\nWhy.\n\nBREAKING CHANGE: it is gone"],
)
def test_a_breaking_change_of_a_hidden_type_is_expected(repo: Repo, message: str) -> None:
    sha = repo.commit(message)
    assert repo.check(notes(), notes())[0] == 1
    assert repo.check(notes(sha), notes(sha))[0] == 0


def test_a_subject_without_a_type_is_expected(repo: Repo) -> None:
    repo.commit("Update files (#1)")
    code, output = repo.check(notes(), notes())
    assert code == 1
    assert "Update files" in output


def test_a_missing_release_pull_request_fails(repo: Repo) -> None:
    repo.commit("feat: One (#1)")
    code, output = repo.check("", None)
    assert code == 1
    assert "no open release pull request" in output


def test_a_subject_cannot_forge_a_workflow_command(repo: Repo) -> None:
    repo.commit("::error::feat: One (#1)")
    for body in ("", None):
        _, output = repo.check(notes(), body)
        assert "One (#1)" in output
        assert "::" not in output


def test_a_failing_git_command_is_not_a_pass(repo: Repo) -> None:
    repo.commit("feat: One (#1)")
    repo.git("tag", "-d", "v1.0.0")
    code, output = repo.check("", "")
    assert code != 0
    assert "git describe" in output


def test_the_workflow_runs_the_check_with_what_it_needs() -> None:
    job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["check-release-notes"]
    assert job["needs"] == "release-please"
    checkout, compare = job["steps"]
    # A shallow checkout has neither the tags nor the release branch.
    assert checkout["with"]["fetch-depth"] == 0
    assert "check-release-notes.py" in compare["run"]
    assert "release-please--branches--main" in compare["run"]
