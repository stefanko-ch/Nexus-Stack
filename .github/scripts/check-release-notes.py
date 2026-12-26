#!/usr/bin/env python3
"""Fail when Release Please left a merged commit out of the release notes.

Release Please drops a commit that it cannot parse. It logs one line and its
workflow stays green, so a release can ship a feature that nobody announces.
It happened for v0.73.0 (#736), v0.75.0 (#769) and v0.77.0 (#797).

check-changelog-parse.mjs looks for one known cause before a merge. This
script runs after Release Please and compares the result, whatever the cause:
every commit since the last release has to appear in CHANGELOG.md on the
release branch and in the description of the release pull request. Both count,
because the first becomes the changelog and the second the GitHub release.

Usage: check-release-notes.py <sha> <file with `gh pr list --json number,body`>
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

RELEASE_BRANCH = "release-please--branches--main"
CONFIG = "release-please-config.json"

SUBJECT = re.compile(r"^(?P<type>[a-zA-Z]+)(\([^)]*\))?(?P<breaking>!)?: ")
BREAKING_FOOTER = re.compile(r"^BREAKING[ -]CHANGE: ", re.MULTILINE)
PR_NUMBER = re.compile(r"\(#(\d+)\)$")


class Commit(NamedTuple):
    sha: str
    subject: str
    body: str


def git(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        sys.exit(f"❌ git {' '.join(args)} failed: {result.stderr.strip() or '(no output)'}")
    return result.stdout


def hidden_types(config: str) -> set[str]:
    """Types that release-please-config.json keeps out of the notes on purpose."""
    return {s["type"] for s in json.loads(config)["changelog-sections"] if s.get("hidden")}


def expected_commits(commits: list[Commit], hidden: set[str]) -> list[Commit]:
    """Everything but the hidden types. A subject without a type counts too:
    Release Please leaves it out, and nobody would notice. So does a breaking
    change of a hidden type, which Release Please lists all the same."""
    found = []
    for commit in commits:
        match = SUBJECT.match(commit.subject)
        breaking = (match and match["breaking"]) or BREAKING_FOOTER.search(commit.body)
        if match and match["type"].lower() in hidden and not breaking:
            continue
        found.append(commit)
    return found


def newest_section(changelog: str) -> str:
    """The text below the first `## ` heading, up to the next one."""
    return "".join(re.split(r"^(?=## )", changelog, flags=re.MULTILINE)[1:2])


def mentions(notes: str, commit: Commit) -> bool:
    """By commit, or by pull request number for an entry added by hand."""
    if commit.sha in notes:
        return True
    number = PR_NUMBER.search(commit.subject)
    return bool(number and re.search(rf"#{number[1]}\b", notes))


def main(sha: str, pull_requests: Path) -> int:
    tag = git("describe", "--tags", "--abbrev=0", "--match", "v*", sha).strip()
    log = git("log", "-z", "--format=%H%n%s%n%b", f"{tag}..{sha}").split("\0")
    commits = [Commit(*entry.split("\n", 2)) for entry in log if entry]
    expected = expected_commits(commits, hidden_types(Path(CONFIG).read_text(encoding="utf-8")))
    if not expected:
        print(f"✅ Nothing since {tag} belongs in the release notes.")
        return 0

    open_prs = json.loads(pull_requests.read_text(encoding="utf-8"))
    if not open_prs:
        print(f"❌ {len(expected)} commit(s) since {tag}, but no open release pull request:")
        for commit in expected:
            print(f"   {commit.sha[:8]} {commit.subject.replace('::', ': :')}")
        return 1

    number = open_prs[0]["number"]
    changelog = newest_section(git("show", f"origin/{RELEASE_BRANCH}:CHANGELOG.md"))
    places = {
        f"CHANGELOG.md on {RELEASE_BRANCH}": changelog,
        f"the description of pull request #{number}": open_prs[0]["body"] or "",
    }
    missing = False
    for place, notes in places.items():
        for commit in expected:
            if not mentions(notes, commit):
                missing = True
                # A subject containing `::` must not become a workflow command.
                subject = commit.subject.replace("::", ": :")
                print(f"❌ Missing in {place}: {commit.sha[:8]} {subject}")
    if missing:
        print()
        print("   Release Please left these commits out. Its own job stays green.")
        print("   Search its log for `could not be parsed` to see whether that is why.")
        print("   Add each entry by hand in both places before merging the release pull")
        print("   request, then re-run this job alone. Another commit on main makes Release")
        print("   Please write both again, without the repair.")
        return 1
    print(f"✅ All {len(expected)} commit(s) since {tag} are in the release notes.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: check-release-notes.py <sha> <pull-requests.json>")
    sys.exit(main(sys.argv[1], Path(sys.argv[2])))
