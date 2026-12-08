# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Compatibility Neo4j client accessor for validation and ground-truth modules."""

from app.graph.client import GraphClient, get_graph_client


def get_neo4j_client() -> GraphClient:
    """Return the shared Neo4j GraphClient singleton."""
    return get_graph_client()


__all__ = ["GraphClient", "get_neo4j_client"]
