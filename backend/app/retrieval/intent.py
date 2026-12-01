# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""Retrieval step 1 — Intent classification (LLM -> QueryIntent)."""
import logging

from app.core.llm import LLMClient
from app.prompts import get_prompt
from app.models.query import QueryIntent, QueryType
from app.models.taxonomy import TaxonomyTree

logger = logging.getLogger("retrieval")

_INTENT_SCHEMA = {
    "type": "object",
    "properties": {
        "query_type": {
            "type": "string",
            "enum": [
                "exposure_aggregation", "compliance_check",
                "house_view_synthesis", "entity_lookup", "aggregate_ranking", "general",
            ],
        },
        "entities_mentioned": {"type": "array", "items": {"type": "string"}},
        "taxonomy_paths": {"type": "array", "items": {"type": "string"}},
        "requires_graph": {"type": "boolean"},
        "requires_vector": {"type": "boolean"},
        "reasoning": {"type": "string"},
    },
    "required": [
        "query_type", "entities_mentioned", "taxonomy_paths",
        "requires_graph", "requires_vector",
    ],
    "additionalProperties": False,
}


class IntentClassifier:
    def __init__(self, llm: LLMClient, taxonomy: TaxonomyTree):
        """Initialize a new instance of IntentClassifier.

        Args:
            llm (LLMClient): The llm.
            taxonomy (TaxonomyTree): The taxonomy.
        """
        self._llm = llm
        self._taxonomy = taxonomy
        self._valid_paths = sorted(n.path for n in taxonomy.flatten())

    async def classify(self, query: str) -> QueryIntent:
        """Classify user query intent and category.

        Args:
            query (str): Search query or input text.

        Returns:
            QueryIntent: Resulting QueryIntent instance.
        """
        prompt = get_prompt("query_intent")
        rendered = prompt.render(
            taxonomy_paths="\n".join(self._valid_paths),
            query=query,
        )
        try:
            result = await self._llm.complete_structured(
                rendered, _INTENT_SCHEMA, system=prompt.system, max_tokens=2500, fast=False,
            )
        except Exception as exc:
            logger.warning("Intent classification failed, falling back to general: %s", exc)
            fb_is_agg, fb_agg_type = self._detect_aggregation(query)
            return QueryIntent(
                query_type=QueryType.GENERAL,
                requires_graph=fb_is_agg, requires_vector=True,
                requires_cypher=fb_is_agg, aggregation_type=fb_agg_type,
            )

        # Keep only taxonomy paths that exist (LLM may hallucinate a variant);
        # also accept prefixes of valid paths (branch-level activation).
        paths = []
        for p in result.get("taxonomy_paths", []):
            if p in self._valid_paths or any(v.startswith(p) for v in self._valid_paths):
                paths.append(p)

        is_agg, agg_type = self._detect_aggregation(query)
        raw_type = result.get("query_type", "general")
        if is_agg or raw_type == "aggregate_ranking":
            q_type = QueryType.AGGREGATE_RANKING
        else:
            try:
                q_type = QueryType(raw_type)
            except ValueError:
                q_type = QueryType.GENERAL
        requires_cypher = is_agg or (q_type == QueryType.EXPOSURE_AGGREGATION)

        ents = result.get("entities_mentioned", [])
        return QueryIntent(
            query_type=q_type,
            entities_mentioned=ents,
            taxonomy_paths=paths,
            requires_graph=bool(result.get("requires_graph")) or requires_cypher or (q_type != QueryType.GENERAL) or bool(ents),
            requires_vector=False if q_type == QueryType.AGGREGATE_RANKING else result.get("requires_vector", True),
            requires_cypher=requires_cypher,
            aggregation_type=agg_type,
            reasoning=result.get("reasoning"),
        )

    @staticmethod
    def _detect_aggregation(query: str) -> tuple[bool, str]:
        """Detect if query needs Cypher aggregation.

        Args:
            query (str): Search query or input text.

        Returns:
            tuple[bool, str]: Resulting tuple[bool, str] instance.
        """
        query_lower = query.lower()
        import re as _re
        agg_patterns = {
            "sum": ["total aum", "total assets", "combined aum", "sum of", "total amount"],
            "count": ["total number", "how many", "number of", "count of", "all the schemes", "all schemes"],
            "avg": ["average", "mean", "typical"],
            "ranking": ["top 5", "top 10", "best performing", "worst performing", "highest aum", "highest nav", "lowest nav", "ranked"],
        }
        for agg_type, patterns in agg_patterns.items():
            if any(p in query_lower for p in patterns):
                return True, agg_type
        if _re.search(r"\btop\s+\d{1,2}\s+(?:funds?|schemes?|amcs?|mutual\s+funds?|etfs?|performers?|holdings?)\b", query_lower):
            return True, "ranking"
        return False, ""
