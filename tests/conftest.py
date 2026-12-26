from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from src.mcp_analytics.config import Settings


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("AUTH_DISABLED", "true")
    monkeypatch.setenv("SYNC_ON_STARTUP", "false")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    base = Settings.from_env(env_file=tmp_path / "missing.env")
    return replace(
        base,
        auth_disabled=True,
        sync_on_startup=False,
        data_dir=tmp_path / "data",
        volcengine_access_key="",
        volcengine_secret_key="",
    )
