from __future__ import annotations

from pathlib import Path

import pytest

from hearthstone import desktop, io, overlay_helper, settings


def test_configure_kde_uses_xdg_dirs_and_writes_rules(
    tmp_path: Path, install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)
    rules = tmp_path / "cfg/kwinrulesrc"
    rules.parent.mkdir(parents=True)
    rules.write_text(
        "[General]\nOrder=other-rule,hearthstone-tracker\n\n"
        "[hearthstone-tracker]\nDescription=Custom tracker\n"
        "position=3600,150\nscreen=1\n"
    )

    desktop.configure_kde(
        io.OperationContext(install_config),
        settings.HearthstoneConfig(desktop=settings.DesktopSettings(primary_display="DP-1")),
        reload_desktop=False,
    )

    text = rules.read_text()
    assert (
        "Order=other-rule,hearthstone-tracker,hearthstone-launcher-console-hidden,"
        "hearthstone-battlenet,hearthstone-game"
    ) in text
    assert (tmp_path / "data/kwin/scripts/hearthstone-hdt-overlay/contents/code/main.js").is_file()
    dbus_service = tmp_path / f"data/dbus-1/services/{overlay_helper.OVERLAY_DBUS_SERVICE}.service"
    assert dbus_service.is_file()
    dbus_text = dbus_service.read_text(encoding="utf-8")
    assert f"Name={overlay_helper.OVERLAY_DBUS_SERVICE}" in dbus_text
    assert "overlay-helper" in dbus_text


def test_configure_desktop_uses_xdg_data_dir(
    tmp_path: Path, install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(desktop, "cli_executable", lambda: "/home/test/.local/bin/hearthstone")
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)

    desktop.configure_desktop(io.OperationContext(install_config))
    entry = (tmp_path / "data/applications/hearthstone.desktop").read_text()
    assert 'Exec="/home/test/.local/bin/hearthstone" launch --app hearthstone' in entry
