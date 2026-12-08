"""Every log lands in one folder (backend/logs, or AMC_LOG_DIR), whatever directory the server is started from."""
import logging
import os
from pathlib import Path

import pytest

from app.core import log_paths
from app.core.log_paths import BACKEND_DIR, log_dir, point_packages_at_log_dir, resolve_log_path


@pytest.fixture(autouse=True)
def _no_override(monkeypatch):
    monkeypatch.delenv("AMC_LOG_DIR", raising=False)


def test_default_folder_is_backend_logs():
    assert log_dir() == BACKEND_DIR / "logs"
    assert (BACKEND_DIR / "app" / "core" / "log_paths.py").exists()


@pytest.mark.parametrize("configured, expected", [
    ("logs/app.log", "app.log"),
    ("logs", ""),
    ("app.jsonl", "app.jsonl"),
    ("backend/logs/audit_trail.jsonl", "audit_trail.jsonl"),   # the old CWD-dependent spelling
    ("logs/metrics/x.json", "metrics/x.json"),
])
def test_relative_paths_are_anchored_to_the_log_folder(configured, expected):
    assert resolve_log_path(configured) == (log_dir() / expected if expected else log_dir())


def test_absolute_paths_and_override(tmp_path, monkeypatch):
    absolute = tmp_path / "elsewhere" / "x.log"
    assert resolve_log_path(str(absolute)) == absolute
    monkeypatch.setenv("AMC_LOG_DIR", str(tmp_path / "ops-logs"))
    assert log_dir() == tmp_path / "ops-logs"
    assert resolve_log_path("logs/app.log") == tmp_path / "ops-logs" / "app.log"
    monkeypatch.setenv("AMC_LOG_DIR", "custom")                 # relative override: anchored to backend, not CWD
    assert log_dir() == BACKEND_DIR / "custom"


def test_packages_are_pointed_at_the_same_folder_but_operators_win(monkeypatch, tmp_path):
    monkeypatch.delenv("REPAIR_LOG_DIR", raising=False)
    monkeypatch.delenv("FEEDBACK_LOG_DIR", raising=False)
    point_packages_at_log_dir()
    assert os.environ["REPAIR_LOG_DIR"] == str(log_dir())
    assert os.environ["FEEDBACK_LOG_DIR"] == str(log_dir())
    monkeypatch.setenv("REPAIR_LOG_DIR", str(tmp_path))
    point_packages_at_log_dir()
    assert os.environ["REPAIR_LOG_DIR"] == str(tmp_path)


def test_importing_app_sets_the_package_log_dirs():
    import app  # noqa: F401
    assert os.environ.get("REPAIR_LOG_DIR")
    assert os.environ.get("FEEDBACK_LOG_DIR")


def test_setup_logging_writes_to_the_log_folder_even_from_another_cwd(tmp_path, monkeypatch):
    from app.core.logging import setup_logging
    monkeypatch.setenv("AMC_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.chdir(tmp_path / "..")                           # started from somewhere else entirely
    root = logging.getLogger()
    saved = list(root.handlers)
    try:
        setup_logging(level="INFO", log_file="logs/app.log", json_log_file="logs/app.jsonl", log_dir="logs")
        logging.getLogger("app.test_log_paths").info("STEP marker for the log folder test")
        for h in root.handlers:
            h.flush()
        text = (tmp_path / "logs" / "app.log").read_text(encoding="utf-8")
        assert "STEP marker for the log folder test" in text
        assert (tmp_path / "logs" / "app.jsonl").exists()
        assert not (Path.cwd() / "logs" / "app.log").exists() or Path.cwd() / "logs" == tmp_path / "logs"
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            if h not in saved:
                h.close()
        for h in saved:
            root.addHandler(h)


def test_query_audit_goes_to_the_log_folder(tmp_path, monkeypatch):
    from app.core.logging import log_v2_query_audit
    monkeypatch.setenv("AMC_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    log_v2_query_audit({"query": "q", "query_type": "general"})
    assert list((tmp_path / "logs").glob("query_execution_audit_*.jsonl"))


def test_engine_and_compliance_logs_use_the_same_folder():
    from app.engine import config as engine_config
    assert engine_config.LOG_DIR == log_dir()
    assert engine_config.EXTRACTION_CACHE_DIR == log_dir() / "extraction_cache"
    from app.compliance.metrics_store import MetricsStore
    store = MetricsStore()
    assert store._audit_log_file == log_dir() / "audit_trail.jsonl"
    assert log_paths.BACKEND_DIR.name == "backend"
