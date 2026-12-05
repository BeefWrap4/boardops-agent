"""Global pytest isolation fixtures preventing local .local_data / singleton leakage across tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardops.api import main as api_main
from boardops.config import get_settings


def _reset_api_singletons() -> None:
    """Cleanly shut down and clear all module-level singletons in boardops.api.main."""
    api_main._shutdown_singletons()
    api_main._DEMO_IP_BUCKETS.clear()
    api_main._LOCAL_API_IP_BUCKETS.clear()
    api_main._LOCAL_TENANT_RPM_BUCKETS.clear()
    api_main._LOGIN_FAIL_BUCKETS.clear()
    api_main._LOGIN_ATTEMPT_BUCKETS.clear()


@pytest.fixture(autouse=True)
def _isolate_boardops_test_env(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Isolate filesystem DB/workspace/uploads and API singletons for every unit test."""
    monkeypatch.setenv("TRACE_DB_PATH", str(tmp_path / "boardops_test.db"))
    monkeypatch.setenv("WORKSPACE_SANDBOX_DIR", str(tmp_path / "workspaces"))
    monkeypatch.setenv("UPLOAD_STAGING_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("METRICS_PORT", "0")
    if "pg_rls" not in request.node.name:
        monkeypatch.setenv("PG_DSN", "")
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("MCP_TOOLS_URL", "")
    _reset_api_singletons()
    get_settings.cache_clear()
    yield
    _reset_api_singletons()
    get_settings.cache_clear()
