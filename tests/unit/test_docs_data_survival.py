"""A stack guide must not promise that data survives a teardown when it does not.

Several guides said the data sits on a "Hetzner persistent volume" and survives.
That volume is gone since RFC 0001: a teardown destroys the server's disk, and
only what ``s3_restore.standard_targets()`` lists comes back. Someone who
believes such a guide loses the data.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from nexus_deploy.s3_restore import standard_targets

ROOT = Path(__file__).resolve().parents[2]
GUIDES = sorted((ROOT / "docs" / "stacks").glob("*.md"))

#: Guides whose file name is not the directory name under ``stacks/``.
STACK_OF_GUIDE = {"woodpecker-ci": "woodpecker"}

#: The volume that no longer exists. Metabase and Meilisearch mention it to say
#: that it is gone, so a sentence with "not" in it is fine.
OLD_VOLUME = re.compile(
    r"persistent\s+hetzner\s+(cloud\s+)?volume|hetzner\s+persistent\s+volume", re.I
)
#: The promises this test exists for, as the guides worded them.
PROMISE = re.compile(
    r"(survives?|persists?)\s+(across\s+|through\s+)?(a\s+)?teardown|included in the (s3|r2)\b",
    re.I,
)
#: Makes a sentence say the opposite when it stands before the promise.
NEGATION = re.compile(r"\b(no|not|none|nothing|never|neither|nor)\b|n't\b", re.I)


def _sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+|\n\s*\n|\n(?=[|#\-*\d])", text)


def _is_backed_up(stack: str) -> bool:
    """True when at least one backup target belongs to this stack."""
    compose = ROOT / "stacks" / stack / "docker-compose.yml"
    if not compose.exists():
        return False
    services = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]
    names = {service.get("container_name", key) for key, service in services.items()}
    mounts = [
        (volume if isinstance(volume, str) else str(volume.get("source", ""))).split(":")[0]
        for service in services.values()
        for volume in service.get("volumes") or []
    ]
    dumps, copies = standard_targets()
    return any(dump.container in names for dump in dumps) or any(
        mount == copy.local_path
        or mount.startswith(f"{copy.local_path}/")
        or copy.local_path.startswith(f"{mount}/")
        for copy in copies
        for mount in mounts
        if mount.startswith("/mnt/nexus-data/")
    )


def _promises(sentence: str) -> bool:
    match = PROMISE.search(sentence)
    return match is not None and not NEGATION.search(sentence[: match.start()])


def _wrong_promises(text: str, *, backed_up: bool) -> list[str]:
    found = []
    for sentence in _sentences(text):
        if (OLD_VOLUME.search(sentence) and not re.search(r"\bnot\b", sentence, re.I)) or (
            not backed_up and _promises(sentence)
        ):
            found.append(sentence.strip())
    return found


@pytest.mark.parametrize(
    "sentence",
    [
        "The volumes are mounted to the Hetzner persistent volume, ensuring data survives.",
        "All data is stored on the persistent Hetzner Cloud Volume at `/mnt/nexus-data/x/`:",
        "Data persists across teardown/spin-up cycles.",
        "5. Data persists in PostgreSQL.\n6. It survives teardown and spin-up.",
        "Included in the S3-persistence snapshot loop (`NEXUS_S3_PERSISTENCE=true`).",
    ],
)
def test_the_old_wordings_are_recognised(sentence: str) -> None:
    assert _wrong_promises(sentence, backed_up=False)


@pytest.mark.parametrize(
    "sentence",
    [
        "**It does not survive a teardown.** See [What survives a teardown](#x).",
        "It is NOT a persistent Hetzner Volume anymore.",
        "This stack is not included in the R2 backup list.",
        "The data isn't included in the R2 backup.",
        "No data survives a teardown.",
    ],
)
def test_honest_wordings_pass(sentence: str) -> None:
    # A link to the section of that name is the one phrase that reads like a promise.
    assert not _wrong_promises(sentence.replace("What survives a teardown", ""), backed_up=False)


def test_the_backup_lookup_tells_stacks_apart() -> None:
    assert _is_backed_up("kestra")  # a database dump
    assert _is_backed_up("marimo")  # a copied directory
    assert not _is_backed_up("wikijs")
    assert not _is_backed_up("woodpecker")


#: Sentences that are true although the stack itself is not backed up.
TRUE_ANYWAY = {
    # The bucket is outside the server.
    "pg-ducklake": "persists through teardown",
    # What a later change would have to do.
    "meilisearch": "To make indexes survive teardown",
    "langfuse": "Only the objects under `langfuse/` in R2 survive a teardown",
}


@pytest.mark.parametrize("guide", GUIDES, ids=lambda path: path.stem)
def test_guide_promises_no_survival_it_cannot_keep(guide: Path) -> None:
    stack = STACK_OF_GUIDE.get(guide.stem, guide.stem)
    if not (ROOT / "stacks" / stack).is_dir():
        pytest.skip("not the guide of one stack")
    text = guide.read_text(encoding="utf-8").replace("What survives a teardown", "")
    wrong = [
        sentence
        for sentence in _wrong_promises(text, backed_up=_is_backed_up(stack))
        if TRUE_ANYWAY.get(guide.stem, "\0") not in sentence
    ]
    assert not wrong, (
        f"{guide.name} promises that data survives a teardown, but {stack} is not in "
        f"s3_restore.standard_targets(): {wrong}"
    )


@pytest.mark.parametrize(
    "compose", sorted((ROOT / "stacks").glob("*/docker-compose.yml")), ids=lambda p: p.parent.name
)
def test_compose_comments_promise_no_survival_either(compose: Path) -> None:
    stack = compose.parent.name
    comments = "\n".join(
        line.strip().lstrip("#").strip()
        for line in compose.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("#")
    )
    wrong = [
        sentence
        for sentence in _wrong_promises(comments, backed_up=_is_backed_up(stack))
        if TRUE_ANYWAY.get(stack, "\0") not in " ".join(sentence.split())
    ]
    assert not wrong, f"stacks/{stack}/docker-compose.yml: {wrong}"
