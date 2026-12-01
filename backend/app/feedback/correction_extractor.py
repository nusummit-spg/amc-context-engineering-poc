# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
correction_extractor.py
=======================
Extracts structured claims (entity, attribute, asserted value, rejected value)
from user correction feedback using domain vocabulary, regex heuristics, and spaCy NER.
"""

from dataclasses import dataclass
import logging
import re
from typing import List, Optional, Tuple

logger = logging.getLogger("app.feedback.correction_extractor")

# spaCy lazy loading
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
            logger.info("Loaded spaCy model: %s", model_name)
        except Exception as exc:
            logger.warning("spaCy model '%s' unavailable: %s", model_name, exc)
            _nlp = False
    return _nlp if _nlp is not False else None


@dataclass
class StructuredClaim:
    """
    Structured correction claim extracted from feedback text.
    """
    entity_id: Optional[str]
    entity_name: Optional[str]
    attribute: Optional[str]
    asserted_value: Optional[str]
    rejected_value: Optional[str]
    raw_text: str
    confidence: float


class CorrectionExtractor:
    """
    Extracts structured claims from correction feedback text.
    """

    ATTRIBUTE_KEYWORDS = {
        "TER": ["ter", "expense ratio", "total expense", "cost ratio", "expense"],
        "NAV": ["nav", "net asset value", "unit price"],
        "RETURN": ["return", "cagr", "performance", "growth", "returns", "1yr_return", "3yr_return", "5yr_return"],
        "AUM": ["aum", "assets under management", "corpus", "fund size"],
        "EXIT_LOAD": ["exit load", "redemption charge", "exit fee"],
        "MINIMUM_INVESTMENT": ["minimum investment", "min investment", "minimum amount"],
        "SHARPE_RATIO": ["sharpe", "sharpe ratio"],
        "ALPHA": ["alpha"],
        "BETA": ["beta"],
        "RISK_GRADE": ["risk", "risk grade", "risk category"],
        "BENCHMARK": ["benchmark", "index"],
        "CATEGORY": ["category", "fund category", "cap category", "cap type", "market cap", "fund type"]
    }

    _NON_ENTITY_TERMS = {
        "ter", "expense ratio", "total expense ratio", "total expense", "cost ratio",
        "nav", "net asset value", "unit price",
        "aum", "assets under management", "average aum", "corpus", "fund size",
        "exit load", "redemption charge", "exit fee",
        "minimum investment", "min investment", "minimum amount",
        "sharpe ratio", "alpha", "beta", "risk grade", "risk category", "benchmark",
        "sebi", "amfi", "rbi",
    }

    _FUND_NAME_REGEX = re.compile(
        r"\b((?:HDFC|Axis|SBI|ICICI(?:\s+Prudential)?|Mirae(?:\s+Asset)?|Kotak(?:\s+Mahindra)?|"
        r"Nippon(?:\s+India)?|Aditya\s+Birla(?:\s+Sun\s+Life)?|ABSL|UTI|Tata|Parag\s+Parikh|"
        r"PPFAS|Quant|DSP|Franklin(?:\s+Templeton)?|Canara(?:\s+Robeco)?|Sundaram|Invesco|"
        r"Motilal\s+Oswal|Bandhan|HSBC|Edelweiss|PGIM|Union|Baroda|JM|LIC|NuSummit)"
        r"(?:\s+[A-Za-z0-9&\-]+){1,7}?\s+(?:Fund|Scheme|ETF|Plan))\b",
        re.IGNORECASE,
    )

    _NON_VALUE_NUMBER_REGEX = re.compile(
        r"\b(?:Top|Nifty|Sensex|BSE|NSE|S&P|MSCI|FTSE|Russell|Tier|Series|Phase)\s+\d+\b"
        r"|\bF(?:0[1-9]|1[0-2])\b",
        re.IGNORECASE,
    )

    def __init__(self, spacy_model: str = "en_core_web_sm"):
        """Initialize a new instance of CorrectionExtractor.

        Args:
            spacy_model (str): The spacy model.
        """
        self.spacy_model = spacy_model

    def _mask_non_value_numbers(self, text: str) -> str:
        """Mask numbers embedded inside fund/index names or failure codes."""
        if not text:
            return ""
        return self._NON_VALUE_NUMBER_REGEX.sub(
            lambda m: re.sub(r"\d+", " ", m.group(0)),
            text,
        )

    def _extract_numbers(self, text: str) -> List[float]:
        """Extract numeric values from text (handles currency ₹, Rs, decimals, %).

        Args:
            text (str): Input text content.

        Returns:
            List[float]: List of resulting items or records.
        """
        cleaned = self._mask_non_value_numbers(text or "")
        pattern = r"(?:₹|Rs\.?\s*)?(\d+(?:\.\d+)?)\s*%?"
        matches = re.findall(pattern, cleaned)
        return [float(m) for m in matches if m]

    def _detect_attribute(self, text: str) -> Optional[str]:
        """Detect mutual fund attribute from vocabulary keywords.

        Args:
            text (str): Input text content.

        Returns:
            Optional[str]: Matching object or record if found, None otherwise.
        """
        text_lower = (text or "").lower()
        for attr_name, keywords in self.ATTRIBUTE_KEYWORDS.items():
            for kw in keywords:
                if re.search(r"\b" + re.escape(kw) + r"\b", text_lower):
                    return attr_name
        return None

    def _is_non_entity_phrase(self, candidate: str) -> bool:
        c = re.sub(r"^the\s+", "", (candidate or "").strip(), flags=re.IGNORECASE).lower()
        return not c or c in self._NON_ENTITY_TERMS

    def _extract_entity(self, text: str) -> Optional[str]:
        """Extract fund or organization entity using fund patterns and spaCy NER.

        Args:
            text (str): Input text content.

        Returns:
            Optional[str]: Matching object or record if found, None otherwise.
        """
        if not text:
            return None

        # 1. Explicit AMC / Mutual Fund scheme pattern first (prevents attribute phrases winning)
        fund_match = self._FUND_NAME_REGEX.search(text)
        if fund_match:
            cand = fund_match.group(1).strip()
            if not self._is_non_entity_phrase(cand):
                return cand

        # 2. spaCy NER filtering out attribute phrases
        nlp = get_nlp(self.spacy_model)
        if nlp:
            try:
                doc = nlp(text)
                for ent in doc.ents:
                    cand = ent.text.strip()
                    if ent.label_ in ("ORG", "PRODUCT") and any(w in cand.lower() for w in ("fund", "scheme", "etf")) and not self._is_non_entity_phrase(cand):
                        return cand
                for ent in doc.ents:
                    cand = ent.text.strip()
                    if ent.label_ == "ORG" and not self._is_non_entity_phrase(cand):
                        return cand
            except Exception as exc:
                logger.debug("spaCy extraction error: %s", exc)

        # 3. Fallback regex pattern for capitalized Fund / Asset names
        pattern = r'\b([A-Z][A-Za-z0-9]+(?:\s+[A-Z0-9][A-Za-z0-9]+){1,5}\s+(?:Fund|Scheme|ETF))\b'
        match = re.search(pattern, text)
        if match and not self._is_non_entity_phrase(match.group(1)):
            return match.group(1).strip()
        return None

    def extract_claim(
        self,
        feedback_text: str,
        original_response: str = "",
        original_query: str = ""
    ) -> Optional[StructuredClaim]:
        """Extract structured claim from feedback text and interaction context.

        Args:
            feedback_text (str): The feedback text.
            original_response (str): The original response.
            original_query (str): The original query.

        Returns:
            Optional[StructuredClaim]: Matching object or record if found, None otherwise.
        """
        feedback_numbers = self._extract_numbers(feedback_text)
        response_numbers = self._extract_numbers(original_response)

        attribute = self._detect_attribute(feedback_text) or self._detect_attribute(original_query)
        if not attribute and not feedback_numbers:
            return None

        # Determine asserted and rejected values
        # Heuristic 1: "should be X not Y" or "X not Y"
        asserted_value = None
        rejected_value = None

        if len(feedback_numbers) >= 2:
            masked_fb = self._mask_non_value_numbers(feedback_text or "")
            asserted_m = re.search(
                r"(?:should\s+be|actually(?:\s+is)?|is\s+actually|corrected\s+to|is)\s+(?:₹|Rs\.?\s*)?(\d+(?:\.\d+)?)\s*%?",
                masked_fb,
                re.IGNORECASE,
            )
            rejected_m = re.search(
                r"(?:not|instead\s+of|rather\s+than|was)\s+(?:₹|Rs\.?\s*)?(\d+(?:\.\d+)?)\s*%?",
                masked_fb,
                re.IGNORECASE,
            )
            if asserted_m and rejected_m:
                asserted_value = str(float(asserted_m.group(1)))
                rejected_value = str(float(rejected_m.group(1)))
            else:
                asserted_value = str(feedback_numbers[0])
                rejected_value = str(feedback_numbers[1])
        elif len(feedback_numbers) == 1:
            asserted_value = str(feedback_numbers[0])
            if response_numbers:
                rejected_value = str(response_numbers[0])
        elif response_numbers:
            # If user said "TER is wrong" without asserting a number
            rejected_value = str(response_numbers[0])
        else:
            # Heuristic 2: Categorical / textual correction extraction ("actually X, not Y" or "should be X, not Y")
            text_match = re.search(
                r"(?:actually|is\s+actually|should\s+be|is)\s+([A-Za-z0-9\s]+?)(?:,\s*not|\s+not|\s+instead\s+of)\s+([A-Za-z0-9\s]+?)(?:\.|$)",
                feedback_text,
                re.IGNORECASE
            )
            if text_match:
                asserted_value = text_match.group(1).strip()
                rejected_value = text_match.group(2).strip()
            else:
                text_match_b = re.search(
                    r"\b([A-Za-z0-9\s]+?)\s+instead\s+of\s+([A-Za-z0-9\s]+?)(?:\.|$)",
                    feedback_text,
                    re.IGNORECASE
                )
                if text_match_b:
                    asserted_value = text_match_b.group(1).strip()
                    rejected_value = text_match_b.group(2).strip()

        # Entity extraction from original query or feedback
        entity_name = self._extract_entity(original_query) or self._extract_entity(feedback_text)

        # Confidence calculation
        confidence = 0.5
        if attribute:
            confidence += 0.2
        if asserted_value is not None:
            confidence += 0.15
        if rejected_value is not None:
            confidence += 0.1
        if entity_name:
            confidence += 0.05

        return StructuredClaim(
            entity_id=None,
            entity_name=entity_name,
            attribute=attribute,
            asserted_value=asserted_value,
            rejected_value=rejected_value,
            raw_text=feedback_text,
            confidence=min(round(confidence, 2), 1.0)
        )
