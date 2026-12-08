"""The one place that decides where logs go: <backend>/logs (override with AMC_LOG_DIR).

Before this module, relative paths such as "logs/app.log" were resolved against the process's current directory, so
the same server wrote to ./logs, backend/logs or backend/backend/logs depending on where it was started, the engine
wrote to backend/app/engine/logs, and the repair-engine and feedback-loop packages created their own "logs" folders
wherever they were first imported. Everything now resolves to one absolute folder.

No third-party imports: app/__init__.py calls point_packages_at_log_dir() before any package is imported.
"""
from __future__ import annotations

import os
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]


def log_dir() -> Path:
    """Absolute log folder: AMC_LOG_DIR if set (relative values are anchored to the backend folder), else backend/logs."""
    configured = os.environ.get("AMC_LOG_DIR", "").strip()
    path = Path(configured) if configured else Path("logs")
    if not path.is_absolute():
        path = BACKEND_DIR / path
    return path


def resolve_log_path(value: str | os.PathLike | None, default_name: str = "") -> Path:
    """Turn a configured log path into an absolute path inside the log folder.

    Absolute paths are kept. Relative paths are anchored to the log folder, whether they are written as "app.log",
    "logs/app.log" or the CWD-dependent "backend/logs/app.log" used by older code.
    """
    if value is None or str(value).strip() == "":
        return log_dir() / default_name if default_name else log_dir()
    p = Path(value)
    if p.is_absolute():
        return p
    parts = list(p.parts)
    if parts[:2] == ["backend", "logs"]:
        parts = parts[2:]
    elif parts[:1] == ["logs"]:
        parts = parts[1:]
    return log_dir().joinpath(*parts) if parts else log_dir()


def point_packages_at_log_dir() -> None:
    """Make the repair-engine and feedback-loop packages write into the same folder (they read these at first use).

    setdefault: an operator's explicit REPAIR_LOG_DIR / FEEDBACK_LOG_DIR still wins.
    """
    target = str(log_dir())
    os.environ.setdefault("REPAIR_LOG_DIR", target)
    os.environ.setdefault("FEEDBACK_LOG_DIR", target)
