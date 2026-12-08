# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

"""WS3 — FastAPI application: routing, CORS, structured errors, request logging,
startup wiring (DI container, Qdrant collection, Neo4j schema, ingest worker).
Phase 4: Serves React SPA frontend + compliance APIs."""
import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse

from app.api import deps
from app.api.middleware import RateLimitMiddleware, ValidationMiddleware
from app.api.routes import (
    admin, auth, chat, compliance, docs, feedback, files, governance, graph, ingest, metrics, query, review_queue, sessions, status, taxonomy
)
from app.config import get_settings
from app.core.errors import AppError, app_error_handler, unhandled_exception_handler
from app.core.logging import RequestLoggingMiddleware, setup_logging

from app.graph.schema import apply_schema
from app.tasks.queue import ingest_queue
from app.tasks.scheduler import get_scheduler
from app.core.database import init_db
from app.api.routes import feedback_evaluation
from app.api.routes import audit


logger = logging.getLogger("app")



@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifecycle and background services.

    Args:
        app (FastAPI): FastAPI application instance.

    Returns:
        Yielded results or items.
    """
    settings = get_settings()
    # Legacy background graph/FAISS mutation is not receipt-bound.
    from app.api.pilot_perimeter31 import legacy_services_allowed
    allow_legacy = legacy_services_allowed()
    # W40: a malformed feature flag refuses startup instead of silently disabling a control.
    from app.retrieval.structured_path40 import validate_flags
    validate_flags()
    from amc_publication.embedder_identity40 import binding_enabled
    binding_enabled()                                   # raises on a malformed AMC_EMBEDDER_BINDING
    from app.core.provider_policy40 import assert_provider_policy
    assert_provider_policy(settings)                    # enforce + AMC_PROVIDER_POLICY=on: residency or refuse
    setup_logging(
        level=settings.log_level,
        log_format=settings.log_format,
        log_file=settings.log_file,
        enable_file_logging=settings.enable_file_logging,
        json_log_file=settings.json_log_file,
        enable_json_logging=settings.enable_json_logging,
        log_dir=settings.log_dir,
    )

    # Verified pilot never creates/auto-migrates production schema on startup.
    if allow_legacy:
        init_db()
    else:
        from app.core.database import engine
        from app.core.db_runtime31 import verify_migrated_postgresql
        verify_migrated_postgresql(engine)
        # W31_SIGNED_GENERATIONS: refuse to start rather than discover at the first query that no trusted
        # publisher key is configured. Public keys only: a serving host never holds a signing key.
        from amc_publication.signing31 import PUBLIC_KEYS_ENV, verifier_from_env
        try:
            if verifier_from_env() is None:
                raise RuntimeError(f"Verified AMC requires {PUBLIC_KEYS_ENV} (trusted public keys for signed generations)")
        except ValueError as exc:
            raise RuntimeError(f"Verified AMC cannot use {PUBLIC_KEYS_ENV}: {exc}") from exc

    container = deps.init_container()
    # Fast check if Neo4j is available before applying schema/rules
    neo4j_up = False
    try:
        driver = container.graph._get_driver()
        await asyncio.wait_for(driver.verify_connectivity(), timeout=5.0)
        neo4j_up = True
        logger.info("Connected to Neo4j successfully (bolt://localhost:7687)")
    except Exception as exc:
        logger.warning("Neo4j not reachable at startup (%s) - running in vector/FAISS fallback mode", exc)

    if neo4j_up and allow_legacy:
        try:
            await apply_schema(container.graph)
        except Exception as exc:
            logger.warning("Could not apply Neo4j schema at startup: %s", exc)

        # Deploy AMC Compliance Graph Schema
        try:
            from app.graph.compliance_schema import deploy_compliance_schema
            await deploy_compliance_schema(container.graph)
        except Exception as exc:
            logger.warning("Could not deploy compliance schema at startup: %s", exc)

        # Seed AMC Compliance Rules & Regulations
        try:
            from app.ingestion.compliance_rules_ingester import seed_compliance_data
            await seed_compliance_data(container.graph)
            await container.rules_engine.load_rules()
            logger.info("Compliance rules and fund schemes initialized successfully")
        except Exception as exc:
            logger.warning("Could not seed compliance rules at startup: %s", exc)

    # Eagerly load the FAISS index, the sentence-transformer embedder, and the
    # cross-encoder reranker — all lazy singletons only triggered inside
    # .retrieve(). Without this, the model-load cost lands silently on
    # whichever real request happens to be first after a deploy/restart, and
    # the /docs health check (which never touches the store) reports
    # "healthy" long before the app can actually serve a query at normal
    # speed. rerank=True here forces both models to load in one warmup call.
    if allow_legacy:
        try:
            store = query._store()
            store.retrieve("startup warmup", top_k_children=1, rerank=True)
            from app.feedback.dissatisfaction_detector import get_embedder as _warm_dissat_embedder
            _warm_dissat_embedder()
            logger.info("FAISS store + embedder + reranker + feedback embedder warmed up at startup")
        except Exception as exc:
            logger.warning("Could not warm up FAISS store at startup: %s", exc)

    # Pre-warm semantic cache and entity resolver models
    if allow_legacy:
        try:
            from app.engine import config as engine_config
            if engine_config.ENABLE_SEMANTIC_CACHE_WARMUP:
                from app.engine.semantic_cache import get_cache
                cache = get_cache()
                logger.info("Semantic cache initialized and warmed up at startup")
        except Exception as exc:
            logger.warning("Could not initialize semantic cache at startup: %s", exc)

    # Initialize feedback store schema
    try:
        logger.info("Feedback store now uses centralized data.db (single source of truth)")
    except Exception as exc:
        logger.warning("Could not initialize feedback store: %s", exc)

    # Start autonomous background scheduler
    scheduler = get_scheduler()
    if allow_legacy:
        try:
            scheduler.start()
            logger.info("Background TaskScheduler wired into FastAPI lifespan")
        except Exception as exc:
            logger.warning("Could not start background scheduler: %s", exc)

    # Initialize modular packages (amc-feedback-loop & amc-repair-engine)
    if allow_legacy:
        try:
            from app.core.adapters import get_feedback_loop, get_repair_engine
            app.state.feedback_loop = get_feedback_loop()
            app.state.repair_engine = get_repair_engine()
            logger.info("Modular packages (amc-feedback-loop, amc-repair-engine) wired into app.state")
        except Exception as exc:
            logger.warning("Could not initialize modular packages: %s", exc)

    # Start passive feedback background tasks
    if allow_legacy and getattr(settings, "passive_feedback_enabled", True):
        try:
            from app.feedback.session_manager import start_session_manager
            from app.feedback.timeout_processor import start_timeout_processor
            await start_session_manager()
            await start_timeout_processor()
            logger.info("Passive feedback background tasks started")
        except Exception as exc:
            logger.warning("Could not start passive feedback tasks: %s", exc)

    # Start Feedback Loop background services (Retry, Batch Evaluation, Governance Scheduler, Lifecycle Manager)
    feedback_tasks = []
    if allow_legacy:
        try:
            from app.services.feedback_retry import start_retry_service
            from app.evaluation.batch_consumer import start_batch_consumer
            from app.services.governance_scheduler import start_governance_scheduler
            from app.services.lifecycle_manager import start_lifecycle_manager

            feedback_tasks.append(asyncio.create_task(start_retry_service()))
            feedback_tasks.append(asyncio.create_task(start_batch_consumer()))
            feedback_tasks.append(asyncio.create_task(start_governance_scheduler()))
            feedback_tasks.append(asyncio.create_task(start_lifecycle_manager()))
            logger.info("Feedback loop background tasks (retry, batch, governance, lifecycle) started")
        except Exception as exc:
            logger.warning("Could not start feedback loop background tasks: %s", exc)

    if allow_legacy:
        ingest_queue.bind_pipeline(container.pipeline)
        ingest_queue.start()
    else:
        logger.info("Verified pilot: disabled legacy ingest queue, schedulers and background mutation")
    logger.info("%s started (env=%s)", settings.app_name, settings.environment)

    yield

    # Stop feedback loop background tasks
    if allow_legacy:
        try:
            from app.services.feedback_retry import stop_retry_service
            from app.evaluation.batch_consumer import stop_batch_consumer
            from app.services.governance_scheduler import stop_governance_scheduler
            from app.services.lifecycle_manager import stop_lifecycle_manager
            await stop_retry_service()
            await stop_batch_consumer()
            await stop_governance_scheduler()
            stop_lifecycle_manager()

            pending_feedback_tasks = [t for t in feedback_tasks if not t.done()]
            for t in pending_feedback_tasks:
                t.cancel()
            if pending_feedback_tasks:
                await asyncio.gather(*pending_feedback_tasks, return_exceptions=True)
            logger.info("Feedback loop background tasks stopped")
        except Exception as exc:
            logger.warning("Error stopping feedback loop background tasks: %s", exc)

    # Stop passive feedback background tasks & timers
    if allow_legacy:
        try:
            from app.feedback.timeout_processor import stop_timeout_processor
            from app.feedback.session_manager import stop_session_manager
            from app.feedback.feedback_timer import get_feedback_timer_manager
            await stop_timeout_processor()
            await stop_session_manager()
            await get_feedback_timer_manager().stop_all()
            logger.info("Passive feedback background tasks and timers stopped")
        except Exception as exc:
            logger.warning("Error stopping passive feedback tasks or timers: %s", exc)

    if allow_legacy:
        try:
            if hasattr(app.state, "feedback_loop") and app.state.feedback_loop:
                await app.state.feedback_loop.close()
            if hasattr(app.state, "repair_engine") and app.state.repair_engine:
                await app.state.repair_engine.close()
        except Exception as exc:
            logger.warning("Error closing modular package adapters: %s", exc)

    if allow_legacy:
        try:
            scheduler.stop()
        except Exception as exc:
            logger.warning("Error stopping scheduler: %s", exc)

    if allow_legacy:
        await ingest_queue.stop()
    await container.graph.close()


def create_app() -> FastAPI:
    """Create app.

    Returns:
        FastAPI: Resulting FastAPI instance.
    """
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description=(
            "Taxonomy-scoped hybrid retrieval backend for the AMC demo: "
            "graph traversal (Neo4j) + scoped vector search (FAISS) + Groq synthesis."
        ),
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in settings.cors_origins.split(",") if o.strip()],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(ValidationMiddleware)
    app.add_middleware(RequestLoggingMiddleware)
    # Fail-closed for all unreviewed HTTP routes in enforced pilot mode.
    from app.api.pilot_perimeter31 import VerifiedPilotPerimeter31
    app.add_middleware(VerifiedPilotPerimeter31)
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    for router in (auth.router, admin.router, query.router, chat.router, sessions.router, taxonomy.router, graph.router,
                   docs.router, ingest.router, status.router, compliance.router, feedback.router, review_queue.router, governance.router, files.router, metrics.router):
        app.include_router(router, prefix="/api")

    # Prometheus /metrics endpoint
    @app.get("/metrics", tags=["monitoring"], include_in_schema=False)
    @app.get("/api/metrics/prometheus", tags=["monitoring"], include_in_schema=False)
    async def prometheus_metrics():
        """Retrieve prometheus metrics.

        Returns:
            Result of the operation.
        """
        try:
            from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
            from starlette.responses import Response
            return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
        except Exception as exc:
            return JSONResponse(status_code=500, content={"error": str(exc)})


    # Direct response quality alias endpoint
    @app.get("/api/responses/{response_id}/quality-score", tags=["feedback"])
    async def get_response_quality_direct(response_id: str):
        """Retrieve get response quality direct.

        Args:
            response_id (str): Unique identifier of the response.

        Returns:
            The requested response quality direct.
        """
        from app.compliance.metrics_store import get_metrics_store
        return get_metrics_store().get_response_quality(response_id=response_id)

    @app.get("/health", tags=["status"])
    @app.get("/api/health", tags=["status"])
    async def root_health(container: deps.Container = Depends(deps.get_container)):
        """Retrieve root health.

        Args:
            container (deps.Container): Dependency injection container providing application services.

        Returns:
            Result of the operation.
        """
        from app.api.routes.status import health as status_health
        return await status_health(container=container)

    @app.get("/api/health/passive-feedback", tags=["status"])
    async def passive_feedback_health():
        """Health check and status inspection for the passive feedback system.

        Returns:
            Result of the operation.
        """
        from app.feedback.session_manager import get_session_manager
        sm = get_session_manager()
        return {
            "status": "healthy" if settings.passive_feedback_enabled else "disabled",
            "session_count": len(sm._sessions),
            "timeout_seconds": sm.timeout_seconds,
            "cleanup_interval": sm.cleanup_interval,
            "enabled": settings.passive_feedback_enabled,
        }

    @app.get("/metrics/dashboard", tags=["monitoring"], include_in_schema=False)
    async def root_metrics_dashboard():
        """Retrieve root metrics dashboard.

        Returns:
            Result of the operation.
        """
        from app.api.routes.metrics import get_dashboard
        return await get_dashboard()

    # Also register files router at /files for direct links
    app.include_router(files.router, prefix="")


    app.include_router(feedback_evaluation.router, prefix="/api")
    app.include_router(audit.router, prefix="/api")
    # W27_PUBLICATION_STATUS_ROUTER: path already includes /api/publication.
    # JWT/tenant checks are enforced by the Wave 2.6 status route itself.
    from amc_publication.status_route import router as publication_status_router
    app.include_router(publication_status_router)
    # W40: readiness (ADR40-04) and append-only pilot feedback (ADR40-03, flag-gated inside the route).
    from app.api.routes.pilot40 import router as pilot40_router
    app.include_router(pilot40_router)
    
    # Phase 4: Serve React frontend (check mf-context-engine/dist first, then frontend/dist)
    mf_engine_dir = Path(__file__).parent.parent.parent / "mf-context-engine" / "dist"
    legacy_frontend_dir = Path(__file__).parent.parent.parent / "frontend" / "dist"
    frontend_dir = mf_engine_dir if mf_engine_dir.exists() else legacy_frontend_dir
    
    if frontend_dir.exists():
        logger.info(f"React frontend found at {frontend_dir}, mounting static files")
        
        index_html = frontend_dir / "index.html"

        # Serve index.html with no-cache headers so browser always fetches the
        # latest HTML (which has up-to-date hashed JS/CSS filenames after each build).
        # This prevents the "blank white page" caused by stale cached index.html
        # referencing old asset hashes that no longer exist on disk.
        @app.get("/", include_in_schema=False)
        async def serve_index():
            """Retrieve serve index.

            Returns:
                Result of the operation.
            """
            return FileResponse(
                index_html,
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                },
            )

        # Also handle SPA client-side routes (e.g. /chat, /admin) — return index.html
        # so the React Router can take over. This avoids 404s on direct URL navigation.
        # NOTE: FastAPI matches more-specific routes (like /api/...) BEFORE this catch-all,
        # so API endpoints are not shadowed by this handler.
        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str):
            """Retrieve serve spa.

            Args:
                full_path (str): Filesystem path to the full.

            Returns:
                Result of the operation.
            """
            if full_path.startswith("api/") or full_path == "api" or full_path == "metrics" or full_path.startswith("metrics/"):
                return JSONResponse(status_code=404, content={"detail": f"Endpoint /{full_path} not found"})
            # Serve actual files from the frontend dist directory if they exist
            file_path = frontend_dir / full_path
            if file_path.exists() and file_path.is_file():
                return FileResponse(file_path)
            # Fall back to index.html for all SPA client-side routes
            # (API routes are matched before this catch-all since they're registered earlier)
            return FileResponse(
                index_html,
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                },
            )

        # Mount assets directory — these are served by both the serve_spa route above
        # (via file_path.exists() check) and this explicit mount for efficiency
        assets_dir = frontend_dir / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")
        
        # Mount remaining static files (favicon, icons, etc.)
        app.mount("/static-files", StaticFiles(directory=frontend_dir), name="static-files")
    else:
        logger.warning(f"React frontend not found at {frontend_dir}. To use React frontend:")
        logger.warning("  1. cd mf-context-engine && npm install && npm run build")
        logger.warning("  2. Restart backend server")
        logger.warning("For now, API-only mode enabled. Visit http://localhost:8000/docs for API docs.")

    return app
    
app = create_app()
