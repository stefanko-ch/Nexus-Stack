"""Credentials OpenTofu generates stay out of its output.

The workflow logs of a public repository are public. OpenTofu prints every
attribute that its provider does not mark as sensitive, and a resource's ID
on each create, refresh and destroy. For random_id, random_uuid and
random_string the ID is the generated value.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RESOURCE = re.compile(r'^resource "(random_\w+)" "(\w+)"', re.MULTILINE)
# random_password has the ID "none" and random_bytes has none at all.
SILENT = {"random_password", "random_bytes"}


def _generated() -> list[tuple[str, str]]:
    found = []
    for path in sorted((REPO_ROOT / "tofu").glob("*/*.tf")):
        found += RESOURCE.findall(path.read_text())
    return found


def test_generated_values_are_never_printed() -> None:
    generated = _generated()
    assert ("random_bytes", "tunnel_secret") in generated
    assert [f"{kind}.{name}" for kind, name in generated if kind not in SILENT] == []


def test_a_running_tunnel_is_not_replaced_for_a_new_secret() -> None:
    # SSH to the server goes through this tunnel, and the server holds its
    # token: replacing it during a spin-up would lock the spin-up out.
    source = (REPO_ROOT / "tofu/stack/main.tf").read_text()
    tunnel = source.split('resource "cloudflare_zero_trust_tunnel_cloudflared" "main" {', 1)[1]
    resource = tunnel.split("\n}\n", 1)[0]
    assert re.search(r"^\s*ignore_changes = \[secret\]$", resource, re.MULTILINE)
