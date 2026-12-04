from __future__ import annotations

from pathlib import Path

import pytest

from hearthstone import settings


@pytest.fixture
def install_config(tmp_path: Path) -> settings.InstallConfig:
    return settings.resolve_install_config(
        settings.RuntimeSettings(
            prefix=tmp_path / "prefix",
            compatibility_tools=tmp_path / "compatibilitytools.d",
        ),
        config_path=tmp_path / "config/config.toml",
        yes=True,
    )
