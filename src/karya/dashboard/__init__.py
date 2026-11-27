"""Owner web dashboard for karya (server-rendered, FastAPI + Jinja2 + HTMX).

Install with ``pip install "karya[dashboard]"``. ``karya run`` mounts it at
``/dashboard`` automatically when Jinja2 is available; sign in with
``KARYA_ADMIN_TOKEN``. See ``docs/dashboard.md``.
"""

from __future__ import annotations

from karya.dashboard.routes import DASHBOARD_PREFIX, mount_dashboard

__all__ = ["DASHBOARD_PREFIX", "mount_dashboard"]
