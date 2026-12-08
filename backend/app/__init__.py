# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

# Python 3.12+ compatibility fix: multiprocess.resource_tracker bug where
# _lock._recursion_count() is called on _thread.RLock which has no such attribute in 3.12+.
"""Initialization module for app package."""

# Logs: one folder (backend/logs, or AMC_LOG_DIR). Set before amc_repair / feedback_loop are imported anywhere,
# because they create their log files on first use from REPAIR_LOG_DIR / FEEDBACK_LOG_DIR.
from app.core.log_paths import point_packages_at_log_dir as _point_packages_at_log_dir

_point_packages_at_log_dir()

try:
    import multiprocess.resource_tracker as _rt
    if hasattr(_rt, "ResourceTracker"):
        _orig_stop_locked = _rt.ResourceTracker._stop_locked

        def _safe_stop_locked(self, *args, **kwargs):
            """Safe stop locked.

            Returns:
                Result of the operation.
            """
            if getattr(self._lock, "_recursion_count", int)() > 1:
                return self._reentrant_call_error()
            if self._fd is None or self._pid is None:
                return
            return _orig_stop_locked(self, *args, **kwargs)

        _rt.ResourceTracker._stop_locked = _safe_stop_locked
except Exception:
    pass
