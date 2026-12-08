# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
ner_pipeline.py
===============
Extracts structured claims from free-text user feedback with entity extraction,
domain attribute detection, and number role assignment.
Integrates with FundNameMatcher to resolve extracted names to canonical ISINs.
"""

import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from app.feedback.fund_name_matcher import FundNameMatcher, get_fund_name_matcher

logger = logging.getLogger("app.feedback.ner_pipeline")

_nlp = None


def get_nlp(model_name: str = "en_core_web_sm"):
    """Retrieve nlp.

    Args:
        model_name (str): Name of the model.

    Returns:
        The requested nlp.
    """
    global _nlp
    if _nlp is None:
        try:
            import spacy
            _nlp = spacy.load(model_name)
        except Exception as exc:
            logger.debug("spaCy model notice in ner pipeline: %s", exc)
            _nlp = False
    return _nlp if _nlp is not False else None


@dataclass
class RawClaim:
    """
    Raw correction claim extracted from feedback before or during entity resolution.
    """
    entity_candidates: List[str]
    attribute: Optional[str]
    asserted_value: Optional[str]
    rejected_value: Optional[str]
    raw_text: str
    confidence: float
    resolved_entity_id: Optional[str] = None
    resolved_entity_name: Optional[str] = None


class FeedbackNERPipeline:
    """
    Pipeline for parsing user feedback text into structured correction claims.
    """

    ATTRIBUTE_KEYWORDS = {
        "TER": ["ter", "expense ratio", "total expense", "cost ratio", "expense"],
        "NAV": ["nav", "net asset value", "unit price"],
        "OPERATING_MARGIN": ["operating margin", "ebitda margin", "ebit margin", "operating profit margin"],
        "NET_PROFIT_MARGIN": ["net profit margin", "pat margin", "net margin"],
        "NET_PROFIT": ["net profit", "profit after tax", "net income", "pat"],
        "DIVIDEND_YIELD": ["dividend yield"],
        "SALES_GROWTH": ["sales growth", "revenue growth"],
        "REVENUE": ["revenue", "turnover", "top line", "sales"],
        "EPS": ["earnings per share", "eps"],
        "RETURN": ["return", "cagr", "performance", "growth", "returns", "1yr_return", "3yr_return", "5yr_return", "roe", "roce"],
        "AUM": ["aum", "assets under management", "corpus", "fund size"],
        "EXIT_LOAD": ["exit load", "redemption charge", "exit fee"],
        "MIN_INVESTMENT": ["minimum investment", "min investment", "minimum amount"],
        "SHARPE_RATIO": ["sharpe", "sharpe ratio"],
        "ALPHA": ["alpha"],
        "BETA": ["beta"],
        "RISK_GRADE": ["risk", "risk grade", "risk category"],
        "BENCHMARK": ["benchmark", "index"]
    }

    # Common AMC name anchors for heuristic pattern extraction
    AMC_KEYWORDS = [
        "axis", "hdfc", "icici", "sbi", "mirae", "kotak", "aditya birla",
        "absl", "dsp", "nippon", "uti", "tata", "parag parikh", "quant"
    ]

    def __init__(self, matcher: Optional[FundNameMatcher] = None):
        """Initialize a new instance of FeedbackNERPipeline.

        Args:
            matcher (Optional[FundNameMatcher]): The matcher.
        """
        self.matcher = matcher or get_fund_name_matcher()

    def extract_structured_claim(
        self,
        feedback_text: str,
        original_query: Optional[str] = None,
        original_response: Optional[str] = None,
        user_context: Optional[Dict[str, Any]] = None
    ) -> Optional[RawClaim]:
        """Extract structured claim.

        Args:
            feedback_text (str): The feedback text.
            original_query (Optional[str]): The original query.
            original_response (Optional[str]): The original response.
            user_context (Optional[Dict[str, Any]]): The user context.

        Returns:
            Optional[RawClaim]: Matching object or record if found, None otherwise.
        """
        if not feedback_text or not feedback_text.strip():
            return None

        # 1. Extract entities from feedback and also preserve aliases from original query
        fb_entities = self._extract_entities(feedback_text)
        query_entities = self._extract_entities(original_query) if original_query else []
        entities = sorted(fb_entities, key=len, reverse=True)
        for qe in sorted(query_entities, key=len, reverse=True):
            if qe.lower() not in {e.lower() for e in entities}:
                entities.append(qe)

        # 2. Detect attribute
        attribute = self._detect_attribute(feedback_text)
        if not attribute and original_query:
            attribute = self._detect_attribute(original_query)

        # 3. Extract numbers
        numbers = self._extract_numbers(feedback_text)
        response_numbers = self._extract_numbers(original_response or "")

        if not attribute and not numbers:
            return None

        # 4. Assign number roles
        asserted_val, rejected_val = self._assign_number_roles(feedback_text, numbers, response_numbers)

        # 5. Calculate base confidence
        confidence = 0.5
        if entities:
            confidence += 0.2
        if attribute:
            confidence += 0.2
        if asserted_val:
            confidence += 0.1
        confidence = min(confidence, 1.0)

        # 6. Entity resolution via FundNameMatcher
        resolved_id = None
        resolved_name = None
        for cand in entities:
            res = self.matcher.resolve(cand, user_context=user_context)
            if res and not res.get("ambiguous") and res.get("isin"):
                resolved_id = res["isin"]
                resolved_name = res["fund_name"]
                confidence = min(confidence, res.get("confidence", 0.9))
                break

        return RawClaim(
            entity_candidates=entities,
            attribute=attribute,
            asserted_value=asserted_val,
            rejected_value=rejected_val,
            raw_text=feedback_text,
            confidence=round(confidence, 2),
            resolved_entity_id=resolved_id,
            resolved_entity_name=resolved_name
        )

    def _extract_entities(self, text: str) -> List[str]:
        """Extract entities.

        Args:
            text (str): Input text content.

        Returns:
            List[str]: List of resulting items or records.
        """
        entities: List[str] = []
        if not text:
            return entities

        # Strategy 0: Explicit AMC + Scheme ending pattern (handles digits like "Top 100 Fund", "Nifty 50")
        for kw in self.AMC_KEYWORDS:
            pattern = re.compile(
                r"\b(" + re.escape(kw) + r"\b[\w\s\-&]+?\s+(?:fund|scheme|etf|plan))\b",
                re.I,
            )
            match = pattern.search(text.strip())
            if match:
                candidate = match.group(1).strip()
                if len(candidate) >= 4 and candidate.lower() not in self._NON_ENTITY_TERMS and candidate not in entities:
                    entities.append(candidate)

        # Strategy 1: spaCy NER (if available)
        nlp = get_nlp()
        if nlp:
            try:
                doc = nlp(text)
                for ent in doc.ents:
                    cand = ent.text.strip()
                    if (
                        ent.label_ in ("ORG", "PRODUCT")
                        and any(w in cand.lower() for w in ["fund", "growth", "bluechip", "asset", "equity"])
                        and cand.lower() not in self._NON_ENTITY_TERMS
                        and cand not in entities
                    ):
                        entities.append(cand)
            except Exception as exc:
                logger.debug("spaCy NER exception: %s", exc)

        # Strategy 2: Pattern matching on AMC keywords
        text_clean = text.strip()
        for kw in self.AMC_KEYWORDS:
            pattern = re.compile(
                r"\b(" + re.escape(kw) + r"\b[\w\s\-]+?(?:fund|growth|direct|regular|plan|equity|cap)?)",
                re.I
            )
            match = pattern.search(text_clean)
            if match:
                candidate = match.group(1).strip()
                if len(candidate) >= 4 and candidate.lower() not in self._NON_ENTITY_TERMS and candidate not in entities:
                    entities.append(candidate)

        # Strategy 3: Generic capitalized entity/scheme pattern (including uppercase acronyms & tickers)
        cap_pattern = re.compile(
            r"\b([A-Z][A-Za-z0-9&\-]*(?:\s+[A-Z0-9][A-Za-z0-9&\-]*){1,5})\b(?:\s*\(([A-Z0-9]{2,10})\))?"
        )
        for m in cap_pattern.finditer(text):
            cand = m.group(1).strip()
            ticker = (m.group(2) or "").strip()
            full_cand = f"{cand} ({ticker})" if ticker else cand
            for item in (full_cand, cand, ticker):
                if item and item.lower() not in self._NON_ENTITY_TERMS and item not in entities:
                    entities.append(item)

        # Deduplicate and trim leading question words / generic endings / attribute phrases
        _GENERIC_WORDS = frozenset({
            "the", "a", "an", "of", "and", "in", "on", "for", "to", "is", "are", "was", "were",
            "fund", "funds", "scheme", "schemes", "plan", "plans", "option", "options", "etf",
            "growth", "direct", "regular", "idcw", "dividend", "payout", "reinvestment",
            "mid", "cap", "large", "small", "flexi", "multi", "hybrid", "equity", "debt",
            "balanced", "advantage", "index", "liquid", "gilt", "mutual", "class", "series",
            "correction", "actual", "latest", "current", "nav", "aum", "ter",
            *[k.replace(" ", "") for k in self.AMC_KEYWORDS], *self.AMC_KEYWORDS,
        })
        cleaned: List[str] = []
        for e in entities:
            e_clean = re.sub(
                r"^(?:What|Which|Who|How|When|Where|Why|Tell|Show|List|Give|Find)\s+(?:were|are|was|is|did|does|do)?\s*",
                "",
                e,
                flags=re.I,
            ).strip()
            e_clean = re.sub(r"^(?:the|of|and)\s+", "", e_clean, flags=re.I).strip()
            e_clean = re.sub(r"\s+(?:FY\d{2,4}|is|has|was|should|wrong|ter|nav|revenue|pat|margin)$", "", e_clean, flags=re.I).strip()
            e_norm = re.sub(r"^the\s+", "", e_clean, flags=re.I).lower()
            words = [w for w in re.sub(r"[^\w\s]", " ", e_clean.lower()).split() if w]
            # Drop single stopwords/generic AMC names (allow ISINs or tickers) and pure category phrases
            is_isin_or_ticker = bool(re.match(r"^(?:INF[A-Z0-9]{9}|[A-Z]{2,8})$", e_clean)) and e_clean.lower() not in _GENERIC_WORDS
            has_distinct_scheme_identity = (
                is_isin_or_ticker
                or (len(words) >= 2 and any(w not in _GENERIC_WORDS for w in words))
                or (len(words) >= 2 and any(w in self.AMC_KEYWORDS for w in words) and len([w for w in words if w not in {"fund", "scheme", "plan", "mutual", "the", "of"}]) >= 2)
            )
            if (
                e_clean
                and e_norm not in self._NON_ENTITY_TERMS
                and has_distinct_scheme_identity
                and e_clean not in cleaned
            ):
                cleaned.append(e_clean)

        return cleaned

    def _detect_attribute(self, text: str) -> Optional[str]:
        """Detect attribute.

        Args:
            text (str): Input text content.

        Returns:
            Optional[str]: Matching object or record if found, None otherwise.
        """
        text_lower = (text or "").lower()
        for attr_key, keywords in self.ATTRIBUTE_KEYWORDS.items():
            for kw in keywords:
                if re.search(r"\b" + re.escape(kw) + r"\b", text_lower):
                    return attr_key
        return None

    _NON_VALUE_NUMBER_REGEX = re.compile(
        r"\b(?:Top|Nifty|Sensex|BSE|NSE|S&P|MSCI|FTSE|Russell|Tier|Series|Phase)\s+\d+\b"
        r"|\bF(?:0[1-9]|1[0-2])\b",
        re.IGNORECASE,
    )

    _NON_ENTITY_TERMS = {
        "ter", "expense ratio", "total expense ratio", "total expense", "cost ratio",
        "nav", "net asset value", "unit price",
        "aum", "assets under management", "average aum", "corpus", "fund size",
        "exit load", "redemption charge", "exit fee",
        "minimum investment", "min investment", "minimum amount",
        "sharpe ratio", "alpha", "beta", "risk grade", "risk category", "benchmark",
    }

    def _extract_numbers(self, text: str) -> List[float]:
        """Extract numbers after masking fund/index names and failure codes.

        Args:
            text (str): Input text content.

        Returns:
            List[float]: List of resulting items or records.
        """
        cleaned = self._NON_VALUE_NUMBER_REGEX.sub(
            lambda m: re.sub(r"\d+", " ", m.group(0)),
            text or "",
        )
        pattern = r"(?:₹|Rs\.?\s*)?(\d+(?:\.\d+)?)\s*%?"
        matches = re.findall(pattern, cleaned)
        return [float(m) for m in matches if m]

    def _assign_number_roles(
        self,
        text: str,
        numbers: List[float],
        response_numbers: Optional[List[float]] = None
    ) -> Tuple[Optional[str], Optional[str]]:
        """Assign number roles.

        Args:
            text (str): Input text content.
            numbers (List[float]): Collection or list of numbers.
            response_numbers (Optional[List[float]]): Collection or list of response numbers.

        Returns:
            Tuple[Optional[str], Optional[str]]: Matching object or record if found, None otherwise.
        """
        if not numbers:
            return None, None

        # Two numbers in feedback: e.g. "TER is 0.82% not 0.79%"
        if len(numbers) >= 2:
            cleaned = self._NON_VALUE_NUMBER_REGEX.sub(
                lambda m: re.sub(r"\d+", " ", m.group(0)),
                text or "",
            )
            asserted_m = re.search(
                r"(?:should\s+be|actually(?:\s+is)?|is\s+actually|corrected\s+to|is)\s+(?:₹|Rs\.?\s*)?(\d+(?:\.\d+)?)\s*%?",
                cleaned,
                re.IGNORECASE,
            )
            rejected_m = re.search(
                r"(?:not|instead\s+of|rather\s+than|was)\s+(?:₹|Rs\.?\s*)?(\d+(?:\.\d+)?)\s*%?",
                cleaned,
                re.IGNORECASE,
            )
            if asserted_m and rejected_m:
                return str(float(asserted_m.group(1))), str(float(rejected_m.group(1)))
            return str(numbers[0]), str(numbers[1])

        # One number in feedback: asserted value
        asserted = str(numbers[0])
        rejected = None
        if response_numbers:
            rejected = str(response_numbers[0])

        return asserted, rejected


_global_ner_pipeline = None


def get_ner_pipeline() -> FeedbackNERPipeline:
    """Retrieve ner pipeline.

    Returns:
        FeedbackNERPipeline: Resulting FeedbackNERPipeline instance.
    """
    global _global_ner_pipeline
    if _global_ner_pipeline is None:
        _global_ner_pipeline = FeedbackNERPipeline()
    return _global_ner_pipeline
