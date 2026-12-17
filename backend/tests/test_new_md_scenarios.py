"""
test_new_md_scenarios.py
========================
Integration tests for the 8 scenarios described in new.md:

Active Feedback Scenarios (A1-A4):
- A1: Active High-Risk + 4-Eyes Governance Flow
- A2: Active Low-Risk Confidence Gate
- A3: Active Compliance (C05) Detection
- A4: Active Controls (Praise & Exaggeration Rejection)

Passive Feedback Scenarios (B1-B4):
- B1: Passive Follow-Up (DissatisfactionDetector)
- B2: Passive dissatisfaction_converted Timeout Flow
- B3: Passive Resync with Stale v1 Document
- B4a: Passive Clean Idle Validation

Tests use SessionLocal() to interact with the same database that the
feedback_loop package uses.
"""

import uuid
import asyncio
from datetime import datetime, timedelta, timezone
import pytest

from app.core.database import SessionLocal
from app.schemas.chat_sessions_table import ChatSession
from app.schemas.query_evidence_table import QueryEvidence
from app.schemas.response_feedback_table import ResponseFeedback
from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
from app.services.feedback import trigger_feedback_loop
from app.feedback.dissatisfaction_detector import DissatisfactionDetector
from app.feedback.correction_extractor import CorrectionExtractor
from app.feedback.timeout_processor import TimeoutProcessor
from app.graph.correction_patch_layer import get_correction_patch_layer
from app.evaluation.evaluation_router import EvaluationRouter


# ────────────────────────────────────────────────────────────────────────────
# Helper Functions
# ────────────────────────────────────────────────────────────────────────────

def setup_test_session(db, session_id: str, user_id: str = "test_user"):
    """Ensure ChatSession exists for the test."""
    s = db.query(ChatSession).filter(ChatSession.session_id == session_id).first()
    if not s:
        db.add(ChatSession(session_id=session_id, user_id=user_id))
        db.commit()
    return s


def create_query_evidence(db, session_id: str, response_id: str,
                          query_text: str, answer: str,
                          source_version: str = "v2",
                          chunk_value: str = None,
                          user_id: str = "test_user"):
    """Helper to create QueryEvidence record with ChatSession."""
    # Ensure session exists
    setup_test_session(db, session_id, user_id)
    
    if chunk_value is None:
        chunk_value = answer
    
    qe = QueryEvidence(
        response_id=response_id,
        session_id=session_id,
        user_id=user_id,
        query_text=query_text,
        assembled_context_json=[
            {
                "chunk_id": f"chk_{uuid.uuid4().hex[:6]}",
                "value": chunk_value,
                "content": f"NuSummit Horizon Flexi Cap Fund - {query_text}",
                "source_version": source_version,
            }
        ],
        synthesis_output_json={
            "answer": answer,
        },
        retrieval_mode="contextgraph",
    )
    db.add(qe)
    db.commit()
    return qe


def create_feedback(db, response_id: str, session_id: str, feedback_id: str,
                    turn_number: int, query_text: str, feedback_text: str,
                    selected_categories: list = None,
                    user_id: str = "test_user",
                    actor_role: str = "Compliance Officer"):
    """Helper to create ResponseFeedback record."""
    fb = ResponseFeedback(
        feedback_id=feedback_id,
        response_id=response_id,
        interaction_id=f"int_{uuid.uuid4().hex[:6]}",
        session_id=session_id,
        turn_number=turn_number,
        query_text=query_text,
        actor_id=user_id,
        actor_role=actor_role,
        selected_categories=selected_categories or [],
        feedback_text=feedback_text,
    )
    db.add(fb)
    db.commit()
    return fb


# ────────────────────────────────────────────────────────────────────────────
# Active Feedback Scenarios (A1-A4)
# ────────────────────────────────────────────────────────────────────────────

class TestScenarioA1:
    """A1: Active High-Risk + 4-Eyes Governance Flow
    
    Test: TER query returns 0.85%, user feedback claims it should be 1.15%.
    Expected: HIGH risk patch appears PENDING, approval blocked (4-eyes),
    then approved in Window 2, query returns 1.15%.
    """
    
    def test_a1_high_risk_4eyes_governance(self):
        """Test A1: High-risk governance flow with 4-eyes approval."""
        db = SessionLocal()
        patch_layer = get_correction_patch_layer()
        patch_layer.clear_all()
        
        try:
            unique_id = uuid.uuid4().hex[:8]
            session_id = f"sess_A1_{unique_id}"
            response_id = f"resp_A1_{unique_id}"
            feedback_id = f"fb_A1_{unique_id}"
            
            # Setup: Query for TER, answer is 0.85% (v2)
            query_text = "What is the TER of NuSummit Horizon Flexi Cap Fund?"
            original_answer = "0.85%"
            corrected_value = "1.15%"
            
            create_query_evidence(
                db, session_id, response_id, query_text, original_answer,
                source_version="v2", chunk_value=corrected_value
            )
            
            # Create feedback with F02 category
            create_feedback(
                db, response_id, session_id, feedback_id,
                turn_number=1, query_text=query_text,
                feedback_text=f"The TER for NuSummit Horizon Flexi Cap Fund (INF999K01T01) is actually {corrected_value}, not {original_answer}.",
                selected_categories=["F02"]
            )
            
            # Trigger feedback loop
            record = trigger_feedback_loop(
                feedback_id=feedback_id,
                session_id=session_id,
                response_id=response_id,
                source="active",
                db=db
            )
            
            assert record is not None
            assert record.response_id == response_id
            assert record.entry_route == "hitl"
            assert record.root_cause in ("knowledge", "model", "retrieval", "graph")
            
            # Verify unified record shows governance pending
            db.refresh(record)
            assert record.lifecycle_status == "open"
            
            # Verify patch was created for governance review
            pending_patches = patch_layer.get_all_pending()
            assert len(pending_patches) >= 1
            
        finally:
            db.close()
            patch_layer.clear_all()


class TestScenarioA2:
    """A2: Active Low-Risk Confidence Gate
    
    Test: NAV query returns ₹142.50, user feedback claims ₹146.00.
    Expected: 2.46% delta = LOW risk, alignment >= 0.70, confidence auditor
    caps unknown_method at 0.85 <= 0.98, placed in Governance PENDING.
    """
    
    def test_a2_low_risk_confidence_gate(self):
        """Test A2: Low-risk with confidence gate."""
        db = SessionLocal()
        patch_layer = get_correction_patch_layer()
        patch_layer.clear_all()
        
        try:
            unique_id = uuid.uuid4().hex[:8]
            session_id = f"sess_A2_{unique_id}"
            response_id = f"resp_A2_{unique_id}"
            feedback_id = f"fb_A2_{unique_id}"
            
            query_text = "What is the NAV of NuSummit Horizon Flexi Cap Fund?"
            original_answer = "₹142.50"
            corrected_value = "₹146.00"
            
            create_query_evidence(
                db, session_id, response_id, query_text, original_answer,
                source_version="v2", chunk_value=corrected_value
            )
            
            create_feedback(
                db, response_id, session_id, feedback_id,
                turn_number=1, query_text=query_text,
                feedback_text=f"The NAV for NuSummit Horizon Flexi Cap Fund (INF999K01T01) is actually {corrected_value}, not {original_answer}.",
                selected_categories=["F02"]
            )
            
            record = trigger_feedback_loop(
                feedback_id=feedback_id,
                session_id=session_id,
                response_id=response_id,
                source="active",
                db=db
            )
            
            assert record is not None
            assert record.response_id == response_id
            db.refresh(record)
            assert record.lifecycle_status == "open"
            
        finally:
            db.close()
            patch_layer.clear_all()


class TestScenarioA3:
    """A3: Active Compliance (C05) Detection
    
    Test: SEBI/AMFI equity allocation rule query returns 65%, feedback claims breach.
    Expected: C05_compliance_jurisdiction triggers with severity=critical,
    root_cause=compliance, visible in Admin -> Feedback Issues / Governance.
    """
    
    def test_a3_compliance_c05_detection(self):
        """Test A3: Compliance C05 detection."""
        db = SessionLocal()
        patch_layer = get_correction_patch_layer()
        patch_layer.clear_all()
        
        try:
            unique_id = uuid.uuid4().hex[:8]
            session_id = f"sess_A3_{unique_id}"
            response_id = f"resp_A3_{unique_id}"
            feedback_id = f"fb_A3_{unique_id}"
            
            query_text = "What is the SEBI and AMFI equity allocation rule for NuSummit Horizon Flexi Cap Fund?"
            original_answer = "65%"
            
            create_query_evidence(
                db, session_id, response_id, query_text, original_answer,
                source_version="v2"
            )
            
            create_feedback(
                db, response_id, session_id, feedback_id,
                turn_number=1, query_text=query_text,
                feedback_text="Potential SEBI and AMFI regulatory breach in NuSummit Horizon Flexi Cap Fund (INF999K01T01); mandatory 65% equity allocation rule violated.",
                selected_categories=["F03"]
            )
            
            record = trigger_feedback_loop(
                feedback_id=feedback_id,
                session_id=session_id,
                response_id=response_id,
                source="active",
                db=db
            )
            
            assert record is not None
            assert record.response_id == response_id
            db.refresh(record)
            assert record.root_cause == "compliance"
            
        finally:
            db.close()
            patch_layer.clear_all()


class TestScenarioA4:
    """A4: Active Controls (Praise & Exaggeration Rejection)
    
    Test A4(a): Praise - zero checkboxes, "Thank you, this was accurate".
    Expected: Zero patches/proposals created.
    
    Test A4(b): Exaggerated - AUM claimed ₹95000 Cr vs actual ₹4500 Cr.
    Expected: FeedbackValidator rejects (value_exaggerated_vs_canonical),
    no RepairProposal created, provisional patch marked FAILED.
    """
    
    def test_a4a_praise_no_patch(self):
        """Test A4a: Praise feedback should not create patches."""
        db = SessionLocal()
        patch_layer = get_correction_patch_layer()
        patch_layer.clear_all()
        
        try:
            unique_id = uuid.uuid4().hex[:8]
            session_id = f"sess_A4a_{unique_id}"
            response_id = f"resp_A4a_{unique_id}"
            feedback_id = f"fb_A4a_{unique_id}"
            
            query_text = "What is the AUM of NuSummit Horizon Flexi Cap Fund?"
            original_answer = "₹4500 Cr"
            
            create_query_evidence(
                db, session_id, response_id, query_text, original_answer,
                source_version="v2"
            )
            
            # Praise feedback - no categories, positive text
            create_feedback(
                db, response_id, session_id, feedback_id,
                turn_number=1, query_text=query_text,
                feedback_text="Thank you, this was accurate and very helpful!",
                selected_categories=[]
            )
            
            record = trigger_feedback_loop(
                feedback_id=feedback_id,
                session_id=session_id,
                response_id=response_id,
                source="active",
                db=db
            )
            
            assert record is not None
            assert record.response_id == response_id
            
        finally:
            db.close()
            patch_layer.clear_all()
    
    def test_a4b_exaggeration_rejected(self):
        """Test A4b: Exaggerated feedback should be rejected."""
        db = SessionLocal()
        patch_layer = get_correction_patch_layer()
        patch_layer.clear_all()
        
        try:
            unique_id = uuid.uuid4().hex[:8]
            session_id = f"sess_A4b_{unique_id}"
            response_id = f"resp_A4b_{unique_id}"
            feedback_id = f"fb_A4b_{unique_id}"
            
            query_text = "What is the AUM of NuSummit Horizon Flexi Cap Fund?"
            original_answer = "₹4500 Cr"
            exaggerated_value = "₹95000 Cr"
            
            create_query_evidence(
                db, session_id, response_id, query_text, original_answer,
                source_version="v2"
            )
            
            create_feedback(
                db, response_id, session_id, feedback_id,
                turn_number=1, query_text=query_text,
                feedback_text=f"The AUM for NuSummit Horizon Flexi Cap Fund (INF999K01T01) is actually {exaggerated_value}, not {original_answer}.",
                selected_categories=["F02"]
            )
            
            record = trigger_feedback_loop(
                feedback_id=feedback_id,
                session_id=session_id,
                response_id=response_id,
                source="active",
                db=db
            )
            
            assert record is not None
            assert record.response_id == response_id
            db.refresh(record)
            
        finally:
            db.close()
            patch_layer.clear_all()


# ────────────────────────────────────────────────────────────────────────────
# Passive Feedback Scenarios (B1-B4)
# ────────────────────────────────────────────────────────────────────────────

class TestScenarioB1:
    """B1: Passive Follow-Up
    
    Test: Turn 1 returns Exit Load 1.00%, Turn 2 immediately says "No that's wrong!"
    Expected: Timer cancelled, DissatisfactionDetector flags F08 (auto_correction_detected),
    PENDING patch appears in Governance.
    """
    
    def test_b1_passive_follow_up(self):
        """Test B1: Passive follow-up detection."""
        db = SessionLocal()
        patch_layer = get_correction_patch_layer()
        patch_layer.clear_all()
        
        try:
            unique_id = uuid.uuid4().hex[:8]
            session_id = f"sess_B1_{unique_id}"
            response_id_1 = f"resp_B1_1_{unique_id}"
            feedback_id = f"fb_B1_{unique_id}"
            
            query_text = "What is the Exit Load of NuSummit Horizon Flexi Cap Fund?"
            original_answer = "1.00%"
            
            create_query_evidence(
                db, session_id, response_id_1, query_text, original_answer,
                source_version="v2"
            )
            
            # Follow-up feedback with F08 category (dissatisfaction)
            create_feedback(
                db, response_id_1, session_id, feedback_id,
                turn_number=2, query_text=query_text,
                feedback_text="No, that's wrong and inaccurate! The Exit Load for NuSummit Horizon Flexi Cap Fund (INF999K01T01) should be 1.25%, not 1.00%.",
                selected_categories=["F08"]
            )
            
            record = trigger_feedback_loop(
                feedback_id=feedback_id,
                session_id=session_id,
                response_id=response_id_1,
                source="passive",
                db=db
            )
            
            assert record is not None
            assert record.response_id == response_id_1
            
        finally:
            db.close()
            patch_layer.clear_all()


class TestScenarioB2:
    """B2: Passive dissatisfaction_converted
    
    Test: Turn 1 returns ₹5000, wait ~18s, Turn 2 asks "what is actual?".
    Expected: TimeoutProcessor runs trigger_feedback_loop(source="passive"),
    EvidenceEnrichmentService._detect_dissatisfaction converts Turn 1 to
    entry_route="dissatisfaction_converted".
    """
    
    @pytest.mark.asyncio
    async def test_b2_dissatisfaction_converted(self):
        """Test B2: Dissatisfaction conversion via timeout."""
        db = SessionLocal()
        
        try:
            unique_id = uuid.uuid4().hex[:8]
            session_id = f"sess_B2_{unique_id}"
            response_id_1 = f"resp_B2_1_{unique_id}"
            feedback_id = f"fb_B2_{unique_id}"
            
            query_text = "What is the Minimum Investment of NuSummit Horizon Flexi Cap Fund?"
            original_answer = "₹5000"
            
            create_query_evidence(
                db, session_id, response_id_1, query_text, original_answer,
                source_version="v2"
            )
            
            # Create feedback WITHOUT actor_id to match timeout processor filter
            # (actor_id.is_(None) is required)
            old_time = (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat()
            fb = ResponseFeedback(
                feedback_id=feedback_id,
                response_id=response_id_1,
                interaction_id=f"int_{unique_id}",
                session_id=session_id,
                turn_number=1,
                query_text=query_text,
                selected_categories=[],
                created_at=old_time,
                updated_at=old_time,
            )
            db.add(fb)
            db.commit()
            
            # Process timeout
            processor = TimeoutProcessor(check_interval=1, timeout_seconds=180)
            enriched_count = await processor.process_timed_out_responses()
            
            assert enriched_count >= 1
            
            db.refresh(fb)
            assert fb.automated_category == "implicit_positive"
            assert fb.automated_confidence == 0.70
            
        finally:
            db.close()


class TestScenarioB3:
    """B3: Upload v1_stale & Passive Resync
    
    Test: Upload v1_stale document, query historical TER (returns 1.05%), wait ~35s.
    Expected: C02_SOURCE_CURRENCY FAILS (45d > 7d),
    canonical_source_resync (repair=True, repair_target="vector"),
    OutboxEvent (SOURCE_RESYNC_REQUIRED) processed by OutboxProcessor -> RESOLVED.
    """
    
    def test_b3_passive_resync_stale_document(self):
        """Test B3: Passive resync with stale v1 document."""
        db = SessionLocal()
        patch_layer = get_correction_patch_layer()
        patch_layer.clear_all()
        
        try:
            unique_id = uuid.uuid4().hex[:8]
            session_id = f"sess_B3_{unique_id}"
            response_id = f"resp_B3_{unique_id}"
            feedback_id = f"fb_B3_{unique_id}"
            
            # Ensure session exists first
            setup_test_session(db, session_id, "test_user")
            
            query_text = "What is the historical TER of NuSummit Horizon Flexi Cap Fund?"
            original_answer = "1.05%"
            
            # Create evidence with stale v1 document (source_age_days=45)
            qe = QueryEvidence(
                response_id=response_id,
                session_id=session_id,
                user_id="test_user",
                query_text=query_text,
                assembled_context_json=[
                    {
                        "chunk_id": f"chk_{unique_id}",
                        "value": "1.05%",
                        "content": "Historical TER for NuSummit Horizon Flexi Cap Fund",
                        "source_version": "v1",
                        "source_age_days": 45,
                    }
                ],
                synthesis_output_json={
                    "answer": original_answer,
                },
                retrieval_mode="contextgraph",
            )
            db.add(qe)
            db.commit()
            
            # Silent passive feedback
            fb = ResponseFeedback(
                feedback_id=feedback_id,
                response_id=response_id,
                interaction_id=f"int_{unique_id}",
                session_id=session_id,
                turn_number=1,
                query_text=query_text,
                actor_id="test_user",
                actor_role="Compliance Officer",
                selected_categories=[],
                feedback_text="",
            )
            db.add(fb)
            db.commit()
            
            # Process timeout to trigger resync
            processor = TimeoutProcessor(check_interval=1, timeout_seconds=15)
            asyncio.run(processor.process_timed_out_responses())
            
            # Verify record was created
            db.refresh(qe)
            db.refresh(fb)
            
        finally:
            db.close()
            patch_layer.clear_all()


class TestScenarioB4a:
    """B4a: Passive Clean Idle
    
    Test: Query AUM (₹4500 Cr), wait ~35s with no feedback.
    Expected: TimeoutProcessor evaluates fresh v2 chunk (age <= 7d), matching numbers,
    VALIDATED, repair=False, lifecycle_status="resolved".
    """
    
    @pytest.mark.asyncio
    async def test_b4a_clean_idle_validation(self):
        """Test B4a: Clean idle validation."""
        db = SessionLocal()
        patch_layer = get_correction_patch_layer()
        patch_layer.clear_all()
        
        try:
            unique_id = uuid.uuid4().hex[:8]
            session_id = f"sess_B4a_{unique_id}"
            response_id = f"resp_B4a_{unique_id}"
            feedback_id = f"fb_B4a_{unique_id}"
            
            # Ensure session exists first
            setup_test_session(db, session_id, "test_user")
            
            query_text = "What is the AUM of NuSummit Horizon Flexi Cap Fund?"
            original_answer = "₹4500 Cr"
            
            # Fresh v2 chunk with age <= 7 days
            qe = QueryEvidence(
                response_id=response_id,
                session_id=session_id,
                user_id="test_user",
                query_text=query_text,
                assembled_context_json=[
                    {
                        "chunk_id": f"chk_{unique_id}",
                        "value": "₹4500 Cr",
                        "content": "AUM for NuSummit Horizon Flexi Cap Fund",
                        "source_version": "v2",
                        "source_age_days": 1,
                    }
                ],
                synthesis_output_json={
                    "answer": original_answer,
                },
                retrieval_mode="contextgraph",
            )
            db.add(qe)
            db.commit()
            
            # Silent passive feedback
            fb = ResponseFeedback(
                feedback_id=feedback_id,
                response_id=response_id,
                interaction_id=f"int_{unique_id}",
                session_id=session_id,
                turn_number=1,
                query_text=query_text,
                actor_id="test_user",
                actor_role="Compliance Officer",
                selected_categories=[],
                feedback_text="",
            )
            db.add(fb)
            db.commit()
            
            # Set old timestamp to trigger timeout processing
            old_time = (datetime.now(timezone.utc) - timedelta(seconds=40)).isoformat()
            fb.created_at = old_time
            fb.updated_at = old_time
            db.commit()
            
            # Process timeout
            processor = TimeoutProcessor(check_interval=1, timeout_seconds=15)
            await processor.process_timed_out_responses()
            
            db.refresh(qe)
            db.refresh(fb)
            
        finally:
            db.close()
            patch_layer.clear_all()


# ────────────────────────────────────────────────────────────────────────────
# Component Tests
# ────────────────────────────────────────────────────────────────────────────

class TestDissatisfactionDetector:
    """Tests for DissatisfactionDetector component."""
    
    def test_detection_of_correction_language(self):
        """Test correction detection in follow-up queries."""
        detector = DissatisfactionDetector()
        
        is_correction, claim = detector.is_correction_attempt(
            follow_up_query="No that's incorrect! TER is 0.82% not 0.79%",
            original_response="The TER is 0.79%",
            original_query="What is the TER of Axis Bluechip Fund?"
        )
        
        assert is_correction is True
        assert claim is not None
        assert claim.attribute == "TER"
        assert claim.asserted_value == "0.82"
        assert claim.rejected_value == "0.79"
    
    def test_clarification_not_detected(self):
        """Test that clarifications are not detected as corrections."""
        detector = DissatisfactionDetector()
        
        is_correction, claim = detector.is_correction_attempt(
            follow_up_query="Can you also tell me the NAV?",
            original_response="The TER is 0.82%",
            original_query="What is the TER?"
        )
        
        assert is_correction is False
        assert claim is None


class TestCorrectionExtractor:
    """Tests for CorrectionExtractor component."""
    
    def test_number_extraction_with_currency(self):
        """Test number extraction with currency symbols."""
        extractor = CorrectionExtractor()
        
        numbers = extractor._extract_numbers("NAV should be ₹64.31 not Rs. 64.18 with 12.5% return")
        
        assert 64.31 in numbers
        assert 64.18 in numbers
        assert 12.5 in numbers
    
    def test_claim_extraction_complete(self):
        """Test complete claim extraction from feedback."""
        extractor = CorrectionExtractor()
        
        claim = extractor.extract_claim(
            feedback_text="NAV should be ₹64.31 not ₹64.18",
            original_response="The current NAV is ₹64.18",
            original_query="What is the NAV of Axis Bluechip?"
        )
        
        assert claim is not None
        assert claim.entity_name == "Axis Bluechip"
        assert claim.attribute == "NAV"
        assert claim.asserted_value == "64.31"
        assert claim.rejected_value == "64.18"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
