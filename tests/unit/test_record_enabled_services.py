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


CORE = ["forgejo", "grafana"]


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
        db.execute(record.build_sql(record.parse("kestra, code-server,metabase"), CORE))
        result = _enabled(db)
    assert result == {
        "code-server": 1,
        "forgejo": 1,
        "grafana": 1,
        "kestra": 1,
        "marimo": 0,
        "metabase": 1,
    }


def test_a_stale_core_row_that_services_yaml_no_longer_has_is_not_enabled() -> None:
    # D1 never deletes rows, so a core service removed from services.yaml
    # keeps `core = 1`. The run did not deploy it, so it must not read as on.
    with _d1([("forgejo", 1, 1), ("retired-core", 1, 1), ("kestra", 0, 0)]) as db:
        db.execute(record.build_sql(record.parse("kestra"), CORE))
        result = _enabled(db)
    assert result == {"forgejo": 1, "kestra": 1, "retired-core": 0}


def test_only_rows_that_change_are_written() -> None:
    with _d1([("forgejo", 1, 1), ("kestra", 0, 1), ("marimo", 0, 0)]) as db:
        changed = db.execute(record.build_sql(record.parse("kestra"), CORE)).rowcount
    assert changed == 0


def test_an_empty_input_records_nothing() -> None:
    # The run read its list from D1, so D1 is already what it deployed.
    assert record.parse("") is None
    assert record.build_sql(record.parse(""), CORE) == ""


def test_a_blank_input_is_a_list_of_no_names() -> None:
    # The tfvars step tests the input with `[ -n ]`, so "   " is a list
    # there and the run deployed the core services only.
    assert record.parse("   ") == []
    with _d1([("forgejo", 1, 1), ("kestra", 0, 1)]) as db:
        db.execute(record.build_sql(record.parse("   "), CORE))
        result = _enabled(db)
    assert result == {"forgejo": 1, "kestra": 0}


def test_an_input_without_names_is_a_core_only_list() -> None:
    # The tfvars step uses any non-empty input as the list, so " , " deploys
    # the core services only, and D1 has to say so.
    assert record.parse(" , ") == []
    with _d1([("forgejo", 1, 1), ("kestra", 0, 1)]) as db:
        db.execute(record.build_sql(record.parse(" , "), CORE))
        result = _enabled(db)
    assert result == {"forgejo": 1, "kestra": 0}


def test_without_any_name_every_row_is_disabled() -> None:
    with _d1([("kestra", 0, 1)]) as db:
        db.execute(record.build_sql([], []))
        result = _enabled(db)
    assert result == {"kestra": 0}


def test_names_with_underscores_and_dashes_are_service_names() -> None:
    # The tfvars generator accepts ^[a-z0-9_-]+$; this check must not be stricter.
    assert record.parse("my_service,-x,a-b") == ["-x", "a-b", "my_service"]


@pytest.mark.parametrize("name", ["kestra'; DROP TABLE services; --", "Kestra", "a b", 'x"y'])
def test_a_name_that_is_not_a_service_name_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="not a service name"):
        record.parse(f"kestra,{name}")


def test_the_core_invariant_turns_on_only_current_core_services() -> None:
    # A retired service keeps `core = 1` in D1, because Step 1 only updates
    # rows services.yaml still has. It must stay off, or the next spin-up
    # reading D1 fails on a name the tfvars generator does not know.
    with _d1([("forgejo", 1, 0), ("retired-core", 1, 0), ("kestra", 0, 0)]) as db:
        db.execute(record.core_invariant_sql(CORE))
        result = _enabled(db)
    assert result == {"forgejo": 1, "kestra": 0, "retired-core": 0}


def test_the_core_invariant_with_no_core_services_is_no_statement() -> None:
    assert record.core_invariant_sql([]) == ""


def test_the_core_set_comes_from_services_yaml(tmp_path: Path) -> None:
    services = tmp_path / "services.yaml"
    services.write_text(
        "services:\n  forgejo:\n    core: true\n  kestra: {}\n  grafana:\n    core: false\n"
    )
    assert record.core_services(services) == ["forgejo"]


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


def _run_sync(
    tmp_path: Path, enabled_input: str | None, keep: str | None = None
) -> tuple[int, list[str], str]:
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
    if keep is not None:
        env["KEEP_SERVICE_SELECTION"] = keep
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
def test_a_release_gate_run_leaves_the_selection_alone(tmp_path: Path) -> None:
    status, calls, output = _run_sync(tmp_path, "kestra", keep="true")
    assert status == 0, output[-800:]
    assert not [c for c in calls if "SET enabled = CASE" in c]
    assert not [c for c in calls if "UPDATE services SET deployed = enabled" in c]
    assert not [c for c in calls if "UPDATE services" in c and "enabled = 1" in c], (
        "a core service that is off in D1 stays off"
    )
    assert [c for c in calls if "UPDATE firewall_rules SET deployed" in c], "the rest still runs"


@needs_gnu_userland
@pytest.mark.parametrize("keep", ["", "false"])
def test_every_other_run_records_its_list(tmp_path: Path, keep: str) -> None:
    status, calls, output = _run_sync(tmp_path, "kestra", keep=keep)
    assert status == 0, output[-800:]
    assert [c for c in calls if "SET enabled = CASE" in c]
    assert [c for c in calls if "UPDATE services SET deployed = enabled" in c]


@needs_gnu_userland
def test_the_sync_records_the_list_before_it_copies_enabled_to_deployed(tmp_path: Path) -> None:
    status, calls, output = _run_sync(tmp_path, "kestra,metabase")
    assert status == 0, output[-800:]
    record_at = next(i for i, c in enumerate(calls) if "SET enabled = CASE" in c)
    deployed_at = next(i for i, c in enumerate(calls) if "SET deployed = enabled" in c)
    assert record_at < deployed_at
    assert "'kestra'" in calls[record_at]
    assert "'metabase'" in calls[record_at]


@needs_gnu_userland
def test_the_sync_without_a_list_leaves_enabled_alone(tmp_path: Path) -> None:
    status, calls, output = _run_sync(tmp_path, None)
    assert status == 0, output[-800:]
    # The one write to `enabled` a run without a list may make is Step 4.5,
    # which only turns core rows on. Anything else touching the column is
    # this PR's step leaking into the no-list path.
    core_invariant = (
        "SET enabled = 1, updated_at = datetime('now') WHERE core = 1 AND enabled = 0 AND name IN ("
    )
    stray = [c for c in calls if "SET enabled" in c and core_invariant not in c]
    assert stray == []


def _statements(calls: list[str]) -> list[str]:
    """The SQL of each logged `--command`, in the order the sync ran it."""
    return [c.split("--command ", 1)[1] for c in calls if "--command " in c]


@needs_gnu_userland
def test_a_retired_core_row_stays_off_through_the_whole_sync(tmp_path: Path) -> None:
    # Replays every statement the sync sent against a D1 holding a row that
    # left services.yaml while still marked core. Step 2.5 turns it off;
    # Step 4.5 must not turn it back on.
    status, calls, output = _run_sync(tmp_path, "kestra")
    assert status == 0, output[-800:]
    writes = [sql for sql in _statements(calls) if sql.startswith("UPDATE services SET enabled")]
    assert len(writes) == 2  # Step 2.5, then Step 4.5
    with _d1([("forgejo", 1, 0), ("retired-core", 1, 1), ("kestra", 0, 0)]) as db:
        for sql in _statements(calls):
            if sql.startswith("UPDATE services SET"):
                db.execute(sql)
        result = _enabled(db)
    assert result == {"forgejo": 1, "kestra": 1, "retired-core": 0}
