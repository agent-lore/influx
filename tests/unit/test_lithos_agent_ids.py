"""Every agent id Influx writes under is one Lithos accepts and registers.

Lithos refuses a write by an unregistered id (``agent_not_registered``) and a
new id that is not kebab-case (``invalid_agent_id``); ``lithos_edge_upsert``
checks ``provenance_actor`` as the agent.  So every id is registered on each
connection, and each must pass the Lithos rule.
"""

from __future__ import annotations

from influx.config import is_lithos_agent_id
from influx.lithos_client import (
    BUILTIN_AGENTS,
    LCMA_RETRIEVE_AGENT,
    PIPELINE_AGENT,
    TIER3_BUILDS_ON_AGENT,
)


def test_builtin_ids_pass_the_lithos_rule() -> None:
    assert all(is_lithos_agent_id(a.id) for a in BUILTIN_AGENTS)


def test_builtin_ids_are_unique_and_named() -> None:
    ids = [a.id for a in BUILTIN_AGENTS]
    assert len(ids) == len(set(ids))
    assert all(a.name and a.type for a in BUILTIN_AGENTS)


def test_builtin_set_covers_the_pipeline_and_both_edge_actors() -> None:
    assert {PIPELINE_AGENT, LCMA_RETRIEVE_AGENT, TIER3_BUILDS_ON_AGENT} == set(
        BUILTIN_AGENTS
    )
