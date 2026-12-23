#!/usr/bin/env python3
"""Print the stacks the release gate deploys, comma-separated (#1049).

The core stacks and the proven ones, read from the services.yaml in the
current directory, so the gate tests the same set on every run instead of
whatever is selected in the Control Plane.
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

services = yaml.safe_load(Path("services.yaml").read_text())["services"]
if not any(conf.get("tier") == "proven" for conf in services.values()):
    sys.exit("services.yaml names no proven stack; the gate would check nothing")
wanted = [n for n, conf in services.items() if conf.get("core") or conf.get("tier") == "proven"]
print(",".join(sorted(wanted)))
