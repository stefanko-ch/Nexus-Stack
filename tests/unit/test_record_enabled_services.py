"""A spin-up dispatched with a service list records that list in D1.

Nexus-Conductor dispatches `spin-up.yml` with `enabled_services`. The run
deploys exactly that list plus the core services, but D1 was never told:
`sync-deployed-state.sh` copied D1's own `enabled` into `deployed`, and the
Control Plane showed Kestra and Metabase as off on sixteen stacks where both
were running. `record-enabled-services.py` builds the statement that fixes
`enabled` first; the sync script runs it before `deployed = enabled`.
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / ".github" / "scripts" / "record-enabled-services.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("record_enabled_services", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


record = _load()


@contextmanager
def _d1(rows: list[tuple[str, int, int]]) -> Iterator[sqlite3.Connection]:
    """The columns the statement touches, with (name, core, enabled) rows."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE services (name TEXT PRIMARY KEY, core INTEGER, enabled INTEGER, "
            "deployed INTEGER DEFAULT 0, updated_at TEXT)"
        )
        db.executemany("INSERT INTO services (name, core, enabled) VALUES (?, ?, ?)", rows)
        yield db


def _enabled(db: sqlite3.Connection) -> dict[str, int]:
    return dict(db.execute("SELECT name, enabled FROM services ORDER BY name").fetchall())


def test_the_listed_and_the_core_services_end_up_enabled_and_nothing_else() -> None:
    rows = [
        ("forgejo", 1, 1),
        ("grafana", 1, 0),  # core, somehow off: on, as the run deployed it
        ("code-server", 0, 1),  # listed and already on
        ("kestra", 0, 0),  # listed, off in D1: the reported bug
        ("metabase", 0, 0),
        ("marimo", 0, 1),  # on in D1, not listed, so not deployed
    ]
    with _d1(rows) as db:
        db.execute(record.build_sql(record.parse("kestra, code-server,metabase")))
        result = _enabled(db)
    assert result == {
        "code-server": 1,
        "forgejo": 1,
        "grafana": 1,
        "kestra": 1,
        "marimo": 0,
        "metabase": 1,
    }


def test_only_rows_that_change_are_written() -> None:
    with _d1([("forgejo", 1, 1), ("kestra", 0, 1), ("marimo", 0, 0)]) as db:
        changed = db.execute(record.build_sql(record.parse("kestra"))).rowcount
    assert changed == 0


def test_an_empty_list_records_nothing() -> None:
    # The run read its list from D1, so D1 is already what it deployed.
    assert record.build_sql(record.parse("")) == ""
    assert record.build_sql(record.parse(" , ")) == ""


@pytest.mark.parametrize("name", ["kestra'; DROP TABLE services; --", "Kestra", "-x", "a b"])
def test_a_name_that_is_not_a_service_name_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="not a service name"):
        record.parse(f"kestra,{name}")


def test_the_script_refuses_a_bad_name_with_a_non_zero_exit() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        env={**os.environ, "ENABLED_SERVICES": "kestra,x'y"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert "not a service name" in result.stderr


# ---- the sync script runs the statement, and before `deployed = enabled` ----

FAKE_NPX = """#!/bin/sh
# Log every statement; answer the final check with every service name.
printf '%s\\n' "$*" >> "$NPX_LOG"
case "$*" in
  *"SELECT name FROM services"*) cat "$FAKE_VERIFY_ANSWER" ;;
esac
exit 0
"""

needs_gnu_userland = pytest.mark.skipif(
    sys.platform != "linux", reason="sync-deployed-state.sh needs GNU sed"
)


def _run_sync(tmp_path: Path, enabled_input: str | None) -> tuple[int, list[str], str]:
    import json

    import yaml

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npx = bin_dir / "npx"
    npx.write_text(FAKE_NPX)
    npx.chmod(0o755)
    work = tmp_path / "repo"
    (work / ".github" / "scripts").mkdir(parents=True)
    for name in (
        "sync-deployed-state.sh",
        "verify-d1-services.py",
        "record-enabled-services.py",
    ):
        (work / ".github" / "scripts" / name).write_text(
            (REPO_ROOT / ".github" / "scripts" / name).read_text()
        )
    services_yaml = (REPO_ROOT / "services.yaml").read_text()
    (work / "services.yaml").write_text(services_yaml)
    names = sorted(yaml.safe_load(services_yaml)["services"])
    answer = tmp_path / "answer.json"
    answer.write_text(
        json.dumps([{"results": [{"name": n} for n in names], "success": True, "meta": {}}])
    )
    log = tmp_path / "npx.log"
    env = {
        "PATH": f"{bin_dir}:{Path(sys.executable).parent}:/usr/bin:/bin",
        "CLOUDFLARE_API_TOKEN": "not-a-real-token",
        "CLOUDFLARE_ACCOUNT_ID": "0" * 32,
        "DOMAIN": "example.com",
        "FAKE_VERIFY_ANSWER": str(answer),
        "NPX_LOG": str(log),
    }
    if enabled_input is not None:
        env["ENABLED_SERVICES_INPUT"] = enabled_input
    result = subprocess.run(
        ["bash", ".github/scripts/sync-deployed-state.sh"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return result.returncode, calls, result.stdout + result.stderr


@needs_gnu_userland
def test_the_sync_records_the_list_before_it_copies_enabled_to_deployed(tmp_path: Path) -> None:
    status, calls, output = _run_sync(tmp_path, "kestra,metabase")
    assert status == 0, output[-800:]
    record_at = next(i for i, c in enumerate(calls) if "SET enabled = CASE" in c)
    deployed_at = next(i for i, c in enumerate(calls) if "SET deployed = enabled" in c)
    assert record_at < deployed_at
    assert "'kestra', 'metabase'" in calls[record_at]


@needs_gnu_userland
def test_the_sync_without_a_list_leaves_enabled_alone(tmp_path: Path) -> None:
    status, calls, output = _run_sync(tmp_path, None)
    assert status == 0, output[-800:]
    assert not any("SET enabled = CASE" in c for c in calls)
