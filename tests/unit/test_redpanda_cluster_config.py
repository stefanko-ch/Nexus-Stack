"""Redpanda takes cluster properties from ``.bootstrap.yaml`` only.

They used to sit under a ``cluster:`` key in ``redpanda.yaml``, which Redpanda
ignores without a warning. ``auto_create_topics_enabled`` therefore stayed at
its default ``false``, and redpanda-datagen could not write to its topic.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

CONFIG_DIR = Path(__file__).resolve().parents[2] / "stacks" / "redpanda" / "config"

# The sections Redpanda and rpk read from redpanda.yaml, plus the
# sasl_mechanisms key the files have always carried.
NODE_SECTIONS = {"redpanda", "rpk", "pandaproxy", "schema_registry", "sasl_mechanisms"}


def test_bootstrap_file_switches_on_topic_creation() -> None:
    bootstrap = yaml.safe_load((CONFIG_DIR / ".bootstrap.yaml").read_text())
    assert bootstrap["auto_create_topics_enabled"] is True


@pytest.mark.parametrize("name", ["redpanda.yaml", "redpanda-firewall.yaml.template"])
def test_node_config_holds_no_cluster_properties(name: str) -> None:
    config = yaml.safe_load((CONFIG_DIR / name).read_text())
    assert set(config) <= NODE_SECTIONS
    assert "auto_create_topics_enabled" not in config["redpanda"]
