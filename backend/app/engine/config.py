# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
config.py — single source of truth for all env vars, paths, and constants.
Reuses the same Vertex/Gemini credential pattern as faiss_store.py.
"""
from __future__ import annotations
import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

# ── PATHS ────────────────────────────────────────────────────────────────
PROJECT_ROOT   = Path(__file__).resolve().parent
DATA_DIR       = PROJECT_ROOT / "data" / "AMC"
AMFI_DIR       = PROJECT_ROOT / "data" / "AMFI"
SUBCLASS_DIR   = PROJECT_ROOT / "data" / "Sub Classification"
TAXONOMY_PATH  = PROJECT_ROOT / "taxonomy.json"
TAXONOMY_BACKUP_DIR = PROJECT_ROOT / "taxonomy_backups"

# Repo root (…/context-engineering) — PROJECT_ROOT above is backend/app/engine.
REPO_ROOT      = PROJECT_ROOT.parents[2]
CORPUS_DIR     = REPO_ROOT / "Docs" / "selected_source_documents"

# Folders build_taxonomy() scans for csv/xlsx scheme tables. data/AMFI and
# data/Sub Classification are the canonical AMFI exports; the ingest corpus is
# included so the gazetteer is still populated when those exports are absent.
TAXONOMY_SOURCE_DIRS = [AMFI_DIR, SUBCLASS_DIR, CORPUS_DIR]
FAISS_DIR      = PROJECT_ROOT / "faiss_indexes"
from app.core.log_paths import log_dir as _backend_log_dir
LOG_DIR        = _backend_log_dir()          # backend/logs (was app/engine/logs, a second log folder)
for d in (FAISS_DIR, LOG_DIR, TAXONOMY_BACKUP_DIR):
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

# S3 bucket new source documents are uploaded to (reindex_from_s3.py syncs
# this into DATA_DIR before running build_index). Empty = sync step skipped.
CORPUS_BUCKET = os.environ.get("CORPUS_BUCKET", "")

# ── GROQ ──────────────────────────────────────────────────────────────
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")

# On AWS the key isn't on disk — fetch it from Secrets Manager when a secret id
# is configured and GROQ_API_KEY is empty.
_SECRET_ID = os.environ.get("GROQ_SECRET_ID", "")
if not GROQ_API_KEY and _SECRET_ID:
    try:
        import json as _json
        import boto3
        _sm = boto3.client("secretsmanager", region_name=os.environ.get("AWS_REGION", "ap-south-1"))
        _secret = _sm.get_secret_value(SecretId=_SECRET_ID)["SecretString"]
        _field = os.environ.get("GROQ_SECRET_JSON_KEY", "GROQ_API_KEY")
        try:
            GROQ_API_KEY = _json.loads(_secret).get(_field, "")
        except (_json.JSONDecodeError, AttributeError):
            GROQ_API_KEY = _secret
    except Exception as _exc:  # noqa: BLE001
        print(f"  [config] Could not load key from Secrets Manager ({_SECRET_ID}): {_exc}", flush=True)

GROQ_MODEL_RELATIONS = os.environ.get("GROQ_MODEL_RELATIONS", "qwen/qwen3.8-27b")
GROQ_MODEL_LIGHT = os.environ.get("GROQ_MODEL_LIGHT", "qwen/qwen3.8-27b")

# Vision (image extraction during indexing) — throttle + model.
GROQ_VISION_MODEL = os.environ.get("GROQ_VISION_MODEL", "llama-3.2-11b-vision-preview")
GROQ_MAX_CONCURRENT_VISION = int(os.environ.get("GROQ_MAX_CONCURRENT_VISION", "4"))
GROQ_VISION_RPM = int(os.environ.get("GROQ_VISION_RPM", "50"))

# ── SMART EXTRACTION — the actual rate-limit fix ────────────────────────────
SMART_EXTRACTION = os.environ.get("SMART_EXTRACTION", "true").lower() == "true"
LOCAL_TEXT_SUFFICIENCY_THRESHOLD = int(os.environ.get("LOCAL_TEXT_SUFFICIENCY_THRESHOLD", "400"))
EXTRACTION_CACHE_DIR = LOG_DIR / "extraction_cache"
try:
    EXTRACTION_CACHE_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass

# ── VERTEX / GEMINI (same pattern as faiss_store._get_gemini_client) ─────
VERTEX_KEY_PATH  = PROJECT_ROOT / "vertex_key.json"
GOOGLE_CLOUD_PROJECT  = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
GOOGLE_CLOUD_REGION   = os.environ.get("GOOGLE_CLOUD_REGION", "us-central1")
VERTEX_MODEL_RELATIONS = os.environ.get("VERTEX_MODEL_RELATIONS", "gemini-2.5-pro")
VERTEX_MODEL_LIGHT     = os.environ.get("VERTEX_MODEL_LIGHT", "gemini-2.5-flash")
GEMINI_API_KEY          = os.environ.get("GEMINI_API_KEY", "")

# ── CHUNKING (reused verbatim from faiss_store.py so both indexes align) ─
PARENT_CHUNK_SIZE    = 1200
PARENT_CHUNK_OVERLAP = 150
CHILD_CHUNK_SIZE     = 250
CHILD_CHUNK_OVERLAP  = 50

# ── NER ────────────────────────────────────────────────────────────────
GLINER_MODEL_ID   = os.environ.get("GLINER_MODEL_ID", "urchade/gliner_medium-v2.1")
ENABLE_ONNX_GLINER = os.environ.get("ENABLE_ONNX_GLINER", "false").lower() in ("true", "1", "yes")
ONNX_GLINER_PATH  = PROJECT_ROOT / "models" / "gliner_quantized.onnx"
GLINER_LABELS     = [
    "mutual fund scheme name", "fund house", "benchmark index",
    "fund manager", "asset class", "sector",
]
GLINER_THRESHOLD  = 0.4

# ── ENTITY RESOLUTION (entity_resolver.py) ──────────────────────────────
# Cosine similarity floor for treating a graph node as a genuine match for a
# query entity mention (vs. naive substring containment).
SIMILARITY_MATCH_THRESHOLD = float(os.environ.get("SIMILARITY_MATCH_THRESHOLD", "0.65"))

# ── TEXT-TO-CYPHER (text_to_cypher.py) ──────────────────────────────────
# Row cap enforced on LLM-generated aggregation queries (added as a LIMIT
# clause if the model didn't include one).
# Increased from 25 to 100 to support comprehensive "top 10" and ranking
# queries without premature truncation. Configurable via environment variable.
CYPHER_MAX_ROWS = int(os.environ.get("CYPHER_MAX_ROWS", "100"))

# Query-type specific row limits for finer-grained control
# Allows different query types to have appropriate limits
CYPHER_QUERY_LIMITS = {
    "ranking": int(os.environ.get("CYPHER_LIMIT_RANKING", "100")),          # Top N queries
    "comparison": int(os.environ.get("CYPHER_LIMIT_COMPARISON", "50")),     # Multi-scheme comparison
    "entity_lookup": int(os.environ.get("CYPHER_LIMIT_ENTITY", "100")),     # Single fund lookup
    "aggregation": int(os.environ.get("CYPHER_LIMIT_AGGREGATION", "100")),  # Sum/Average queries
    "traversal": int(os.environ.get("CYPHER_LIMIT_TRAVERSAL", "200")),      # Path/relationship queries
}

# ── NEO4J ─────────────────────────────────────────────────────────────
NEO4J_URI      = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER     = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD", "contextgraph")
NEO4J_DATABASE = os.environ.get("NEO4J_DATABASE", "neo4j")

# ── PII / DPDP ─────────────────────────────────────────────────────────
PII_SCRUB_ENABLED = os.environ.get("PII_SCRUB_ENABLED", "true").lower() == "true"

# ── EFFICIENCY INITIATIVE FEATURE FLAGS ────────────────────────────────
ENABLE_HYDE_CACHE = os.environ.get("ENABLE_HYDE_CACHE", "true").lower() == "true"
ENABLE_HYDE_IN_ORCHESTRATOR = os.environ.get("ENABLE_HYDE_IN_ORCHESTRATOR", "true").lower() == "true"
ENABLE_GLINER_SKIP = os.environ.get("ENABLE_GLINER_SKIP", "true").lower() == "true"
ENABLE_CYPHER_AUTO_CORRECTION = os.environ.get("ENABLE_CYPHER_AUTO_CORRECTION", "true").lower() == "true"
ENABLE_SMART_VECTOR_PRUNING = os.environ.get("ENABLE_SMART_VECTOR_PRUNING", "true").lower() == "true"
ENABLE_SEMANTIC_CACHE_WARMUP = os.environ.get("ENABLE_SEMANTIC_CACHE_WARMUP", "true").lower() == "true"
ENABLE_PARALLELIZATION = os.environ.get("ENABLE_PARALLELIZATION", "true").lower() == "true"
ENABLE_QUERY_DECOMPOSITION = os.environ.get("ENABLE_QUERY_DECOMPOSITION", "true").lower() == "true"

# ── EVALUATION TIER FEATURE FLAGS ──────────────────────────────────────
ENABLE_TIER2_NLI_EVALUATION = os.environ.get("ENABLE_TIER2_NLI_EVALUATION", "true").lower() == "true"
ENABLE_TIER3_LLM_JUDGE = os.environ.get("ENABLE_TIER3_LLM_JUDGE", "true").lower() == "true"
TIER2_NLI_CONFIDENCE_THRESHOLD = float(os.environ.get("TIER2_NLI_CONFIDENCE_THRESHOLD", "0.85"))
TIER3_LLM_SEVERITY_THRESHOLD = os.environ.get("TIER3_LLM_SEVERITY_THRESHOLD", "HIGH")

# CSV ingestion page cap (25 rows/page). The default indexes 1,250 rows;
# raise it to cover large exports at the cost of a longer embedding pass.
CSV_MAX_PAGES = int(os.environ.get("CSV_MAX_PAGES", "50"))

# ── MISC ──────────────────────────────────────────────────────────────
SUPPORTED_EXTS = {".pdf", ".xlsx", ".xls", ".csv", ".docx", ".pptx", ".txt", ".md", ".json", ".eml", ".html", ".htm"}
VERBOSE = True


# ── ACQUISITION CHANNELS (Phase 0/1 config) ───────────────────────────────
# SEBI RSS feed for regulatory circulars
SEBI_RSS_URL = os.environ.get("SEBI_RSS_URL", "https://www.sebi.gov.in/rss/circulars_en.xml")

# AMFI NAV/SID/AUM endpoints
AMFI_NAV_URL = os.environ.get("AMFI_NAV_URL", "https://www.amfiindia.com/spages/NAVAll.txt")
AMFI_SID_SAI_URL = os.environ.get("AMFI_SID_SAI_URL", "https://www.amfiindia.com/spages/SID_SAI_Listing_url.txt")
AMFI_MONTHLY_AUM_URL = os.environ.get("AMFI_MONTHLY_AUM_URL", "https://www.amfiindia.com/spages/AUM_April_2023.txt")

# Member portal inbox directory (Channel C: folder watcher)
MEMBER_PORTAL_INBOX = Path(os.environ.get("MEMBER_PORTAL_INBOX", 
                                           str(PROJECT_ROOT / "data" / "member_inbox")))
try:
    MEMBER_PORTAL_INBOX.mkdir(parents=True, exist_ok=True)
except Exception:
    pass

# Taxonomy/retrieval configuration
RETRIEVAL_ACTIVE_ONLY = os.environ.get("RETRIEVAL_ACTIVE_ONLY", "true").lower() == "true"
CACHE_GRAPH_MODE = os.environ.get("CACHE_GRAPH_MODE", "memory").lower()  # memory|none

# RSS/SEBI polling rates (requests per minute)
SEBI_POLL_INTERVAL_MINUTES = int(os.environ.get("SEBI_POLL_INTERVAL_MINUTES", "5"))
SEBI_DOWNLOAD_RATE_LIMIT = int(os.environ.get("SEBI_DOWNLOAD_RATE_LIMIT", "3"))  # per minute
