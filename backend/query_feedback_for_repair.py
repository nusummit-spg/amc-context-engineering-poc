#!/usr/bin/env python3
"""Query feedback with auto-approval potential excluding CSV queries."""

from sqlalchemy import create_engine, text
from app.core.database import DATABASE_URL

engine = create_engine(DATABASE_URL)

# Query to get feedback with queries that can be auto-approved
# Excluding CSV-related queries
# NOTE: query_text is already in response_feedback table
query = text("""
SELECT 
    rf.feedback_id,
    rf.response_id,
    rf.feedback_text,
    rf.answer_relevance_score,
    rf.source_quality_score,
    rf.completeness_score,
    rf.selected_categories,
    rf.created_at,
    rf.query_text,
    rf.actor_id,
    rf.session_id,
    rf.root_cause,
    rf.automated_category,
    rf.automated_confidence
FROM response_feedback rf
WHERE rf.feedback_text IS NOT NULL 
    AND rf.feedback_text != ''
    AND LOWER(COALESCE(rf.query_text, '')) NOT LIKE '%csv%'
    AND LOWER(COALESCE(rf.query_text, '')) NOT LIKE '%spreadsheet%'
    AND LOWER(COALESCE(rf.query_text, '')) NOT LIKE '%excel%'
    AND rf.unified_record_ref IS NOT NULL
ORDER BY rf.created_at DESC
LIMIT 50;
""")

with engine.connect() as conn:
    result = conn.execute(query)
    rows = result.fetchall()
    
    print('\n')
    print('=' * 100)
    print('FEEDBACK ENTRIES ELIGIBLE FOR AUTO-APPROVAL (EXCLUDING CSV QUERIES)')
    print('=' * 100)
    print(f'Total records found: {len(rows)}\n')
    
    for idx, row in enumerate(rows, 1):
        print(f'\n[{idx}] Feedback ID: {row[0]}')
        print(f'    Response ID: {row[1]}')
        print(f'    Session ID: {row[10]}')
        print(f'    Actor: {row[9]}')
        print(f'    Created: {row[7]}')
        print(f'    ')
        print(f'    Query Text: {row[8][:200] if row[8] else "None"}...')
        print(f'    ')
        print(f'    Feedback Text: {row[2][:300] if row[2] else "None"}...')
        print(f'    ')
        print(f'    Scores - Relevance: {row[3]}, Source Quality: {row[4]}, Completeness: {row[5]}')
        print(f'    Categories: {row[6]}')
        print(f'    Root Cause: {row[11]}')
        print(f'    Auto Category: {row[12]}, Auto Confidence: {row[13]}')
        print('-' * 100)
    
    print(f'\n{len(rows)} feedback entries ready for auto-approval review')
    print('=' * 100)
