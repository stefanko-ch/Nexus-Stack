#!/usr/bin/env python3
"""Print the SQL that records a dispatched service list as D1's `enabled`.

A spin-up dispatched with `enabled_services` (Nexus-Conductor's "Default
services", or initial-setup) deploys exactly that list plus the core
services, and ignores what D1 says. Before this step existed, D1 was never
told: `sync-deployed-state.sh` then copied D1's own, older `enabled` into
`deployed`, and the Control Plane showed stacks that were running as off and
stacks that were not deployed as on.

The statement makes `enabled` say what this run deployed: 1 for a core row
or a listed name, 0 for every other row. It runs before the
`deployed = enabled` step, which carries the result into `deployed`.

Usage: ENABLED_SERVICES="kestra,metabase" record-enabled-services.py
Prints nothing when the list is empty: that run read its list from D1, so
there is nothing to record. Exits 2 on a name that is not a service name.
"""

from __future__ import annotations

import os
import re
import sys

# The shape of every key in services.yaml. A name that does not match
# cannot be quoted into SQL safely and cannot be a service either; the
# tfvars generator has already refused unknown names, so reaching this is a
# bug upstream, not a user error.
NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def parse(raw: str) -> list[str]:
    names = sorted({part.strip() for part in raw.split(",") if part.strip()})
    bad = [n for n in names if not NAME.match(n)]
    if bad:
        raise ValueError(f"not a service name: {', '.join(bad)}")
    return names


def build_sql(names: list[str]) -> str:
    if not names:
        return ""
    listed = ", ".join(f"'{n}'" for n in names)
    wanted = f"CASE WHEN core = 1 OR name IN ({listed}) THEN 1 ELSE 0 END"
    # Every name passed NAME above, so it holds no quote. wrangler's
    # --command takes SQL text with no parameter binding to use instead.
    return (
        f"UPDATE services SET enabled = {wanted}, updated_at = datetime('now') "  # noqa: S608
        f"WHERE enabled != {wanted};"
    )


def main() -> int:
    try:
        names = parse(os.environ.get("ENABLED_SERVICES", ""))
    except ValueError as e:
        print(f"record-enabled-services: {e}", file=sys.stderr)
        return 2
    sql = build_sql(names)
    if sql:
        print(sql)
    return 0


if __name__ == "__main__":
    sys.exit(main())
