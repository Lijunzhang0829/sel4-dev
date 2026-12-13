"""Immutability guard for already-accepted declarations."""
from typing import Any


def assert_green_nodes_unchanged(
    old_graph: dict[str, Any], new_graph: dict[str, Any], green_ids: set[str],
) -> None:
    old = {node["id"]: node for node in old_graph["nodes"]}
    new = {node["id"]: node for node in new_graph["nodes"]}
    immutable_fields = ("id", "name", "role", "statement", "context", "dependencies")
    for node_id in green_ids:
        if node_id not in new or any(
            old[node_id].get(field) != new[node_id].get(field)
            for field in immutable_fields
        ):
            raise ValueError(f"graph revision changed green node: {node_id}")
