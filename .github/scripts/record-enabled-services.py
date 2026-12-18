#!/usr/bin/env python3
"""Print the SQL that records a dispatched service list as D1's `enabled`.

A spin-up dispatched with `enabled_services` (Nexus-Conductor's "Default
services", or initial-setup) deploys exactly that list plus the core
services, and ignores what D1 says. Before this step existed, D1 was never
told: `sync-deployed-state.sh` then copied D1's own, older `enabled` into
`deployed`, and the Control Plane showed stacks that were running as off and
stacks that were not deployed as on.

The statement makes `enabled` say what this run deployed: 1 for a listed
name or a core service of this ref's services.yaml, 0 for every other row.
It runs before the `deployed = enabled` step, which carries the result into
`deployed`. The core set comes from services.yaml rather than D1's `core`
column, because the tfvars generator deploys from services.yaml: a stale D1
row still marked core for a service that left services.yaml was not
deployed and must not read as running.

Usage: ENABLED_SERVICES="kestra,metabase" record-enabled-services.py
Reads services.yaml from the current directory. Prints nothing when the
input is empty: that run read its list from D1, so there is nothing to
record. An input that is not empty but holds no names (" , ") is a list,
as the tfvars step treats it: that run deployed the core services only.
Exits 2 on a name that is not a service name.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

# The name check of generate-services-tfvars.py. A name that does not match
# cannot be a service, and holds no quote, so it is safe to put in SQL; the
# tfvars generator has already refused unknown names, so reaching this is a
# bug upstream, not a user error.
NAME = re.compile(r"^[a-z0-9_-]+$")


def parse(raw: str) -> list[str] | None:
    """The listed names, or None when there is no list at all."""
    if not raw.strip():
        return None
    names = sorted({part.strip() for part in raw.split(",") if part.strip()})
    bad = [n for n in names if not NAME.match(n)]
    if bad:
        raise ValueError(f"not a service name: {', '.join(bad)}")
    return names


def core_services(services_yaml: Path) -> list[str]:
    import yaml

    services = yaml.safe_load(services_yaml.read_text())["services"]
    return sorted(name for name, conf in services.items() if (conf or {}).get("core"))


def build_sql(names: list[str] | None, core: list[str]) -> str:
    if names is None:
        return ""
    wanted_names = sorted(set(names) | set(core))
    bad = [n for n in wanted_names if not NAME.match(n)]
    if bad:
        raise ValueError(f"not a service name: {', '.join(bad)}")
    if wanted_names:
        listed = ", ".join(f"'{n}'" for n in wanted_names)
        wanted = f"CASE WHEN name IN ({listed}) THEN 1 ELSE 0 END"
    else:
        wanted = "0"
    # Every name passed NAME above, so it holds no quote. wrangler's
    # --command takes SQL text with no parameter binding to use instead.
    return (
        f"UPDATE services SET enabled = {wanted}, updated_at = datetime('now') "  # noqa: S608
        f"WHERE enabled != {wanted};"
    )


def main() -> int:
    try:
        names = parse(os.environ.get("ENABLED_SERVICES", ""))
        if names is None:
            return 0
        sql = build_sql(names, core_services(Path("services.yaml")))
    except ValueError as e:
        print(f"record-enabled-services: {e}", file=sys.stderr)
        return 2
    print(sql)
    return 0


if __name__ == "__main__":
    sys.exit(main())
