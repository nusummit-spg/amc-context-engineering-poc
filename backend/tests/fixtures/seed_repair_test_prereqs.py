# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Seeding helper for NuSummit Horizon Flexi Cap Fund (Neo4j Scheme + FundNameMatcher)."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

_FIXTURES_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _FIXTURES_DIR.parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

FUND_MASTER_FIXTURE_PATH = _FIXTURES_DIR / "fund_master_nusummit.json"
CYPHER_SEED_PATH = _FIXTURES_DIR / "seed_nusummit_scheme.cypher"


def load_nusummit_fund_master() -> List[Dict[str, Any]]:
    """Load synthetic NuSummit scheme entries from fund_master_nusummit.json."""
    return json.loads(FUND_MASTER_FIXTURE_PATH.read_text(encoding="utf-8"))


def register_nusummit_in_fund_matcher() -> int:
    """Register NuSummit Horizon Flexi Cap Fund on the process FundNameMatcher singleton."""
    from app.feedback.fund_name_matcher import get_fund_name_matcher

    matcher = get_fund_name_matcher()
    added = 0
    for entry in load_nusummit_fund_master():
        isin = entry["isin"]
        name = entry["fund_name"]
        if isin not in matcher.isin_to_fund:
            matcher.fund_master.append(entry)
            matcher.isin_to_fund[isin] = entry
            matcher.name_to_isin[name.lower()] = isin
            matcher.fund_names.append(name)
            added += 1
    return added


def seed_neo4j_scheme(
    uri: str | None = None,
    user: str | None = None,
    password: str | None = None,
    database: str | None = None,
) -> Dict[str, Any]:
    """Idempotently MERGE the canonical NuSummit Horizon Flexi Cap Fund Scheme node in Neo4j."""
    from neo4j import GraphDatabase

    from app.config import get_settings

    settings = get_settings()
    target_uri = uri or os.environ.get("NEO4J_URI") or settings.neo4j_uri
    target_user = user or os.environ.get("NEO4J_USER") or settings.neo4j_user
    target_pw = password or os.environ.get("NEO4J_PASSWORD") or settings.neo4j_password
    target_db = database or os.environ.get("NEO4J_DATABASE") or settings.neo4j_database

    cypher = CYPHER_SEED_PATH.read_text(encoding="utf-8")
    updated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    driver = GraphDatabase.driver(target_uri, auth=(target_user, target_pw))
    try:
        driver.verify_connectivity()
        with driver.session(database=target_db) as session:
            session.run(cypher, updated_at=updated_at).consume()
        return {"seeded": True, "uri": target_uri, "isin": "INF999K01T01", "updated_at": updated_at}
    finally:
        driver.close()


if __name__ == "__main__":
    added = register_nusummit_in_fund_matcher()
    print(f"FundNameMatcher registered entries added: {added}")
    try:
        res = seed_neo4j_scheme()
        print(f"Neo4j Scheme seeded: {res}")
    except Exception as exc:
        print(f"Neo4j seeding skipped/failed (is Neo4j running?): {exc}")
