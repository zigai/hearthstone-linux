from __future__ import annotations

from pathlib import Path

import pytest

from hearthstone import settings
from hearthstone.errors import HearthstoneError


def test_options_txt_import_drops_values_outside_config_limits() -> None:
    game = settings.GameSettings.from_options_txt(
        "targetframerate=500\ngraphicswidth=320\nvsync=2\ngraphicsquality=1\nwinposx=-40\n"
    )
    assert game.target_frame_rate is None
    assert game.graphics_width is None
    assert game.vsync is None
    assert game.graphics_quality == "medium"
    assert game.winposx == 0


def test_options_txt_maps_quality_and_vsync_between_strings_booleans_and_numbers() -> None:
    imported = settings.GameSettings.from_options_txt("graphicsquality=2\nvsync=1\n")
    assert imported.graphics_quality == "high"
    assert imported.vsync is True
    assert imported.to_options_map()["graphicsquality"] == "2"
    assert imported.to_options_map()["vsync"] == "1"


def test_config_rejects_numeric_graphics_quality_and_vsync(tmp_path: Path) -> None:
    quality_path = tmp_path / "quality.toml"
    quality_path.write_text("[game]\ngraphics_quality = 2\n", encoding="utf-8")
    with pytest.raises(HearthstoneError, match=r"game\.graphics_quality"):
        settings.load_config(quality_path)

    vsync_path = tmp_path / "vsync.toml"
    vsync_path.write_text("[game]\nvsync = 0\n", encoding="utf-8")
    with pytest.raises(HearthstoneError, match=r"game\.vsync"):
        settings.load_config(vsync_path)


def test_invalid_config_names_field_without_echoing_value(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[runtime]\nscale = "secret-token-value"\n', encoding="utf-8")

    with pytest.raises(HearthstoneError, match=r"runtime\.scale") as raised:
        settings.load_config(path)

    assert "secret-token-value" not in str(raised.value)


def test_runtime_overrides_are_validated() -> None:
    with pytest.raises(HearthstoneError, match="scale"):
        settings.merge_runtime_overrides(settings.RuntimeSettings(), {"scale": 9.0})

    merged = settings.merge_runtime_overrides(
        settings.RuntimeSettings(scale=1.5), {"scale": None, "proton_version": "GE-Proton9-1"}
    )
    assert merged.scale == 1.5
    assert merged.proton_version == "GE-Proton9-1"


def test_hdt_disabled_settings_roundtrip_via_toml_false(tmp_path: Path) -> None:
    config = settings.HearthstoneConfig(
        hdt=settings.HdtSettings(max_worker_threads=None, tracker_top_floor=None)
    )
    path = tmp_path / "config.toml"
    path.write_text(config.to_toml(), encoding="utf-8")

    reloaded = settings.load_config(path)
    assert reloaded.hdt.max_worker_threads is None
    assert reloaded.hdt.tracker_top_floor is None

    invalid = tmp_path / "invalid.toml"
    invalid.write_text("[hdt]\nmax_worker_threads = true\n", encoding="utf-8")
    with pytest.raises(HearthstoneError, match=r"hdt\.max_worker_threads"):
        settings.load_config(invalid)


def test_options_txt_handles_utf8_bom_and_duplicate_keys() -> None:
    imported = settings.GameSettings.from_options_txt("\ufeffgraphicsfullscreen=True\n")
    assert imported.graphics_fullscreen is True

    updated = settings.GameSettings(graphics_fullscreen=False).apply_to_options_txt(
        "\ufeffgraphicsfullscreen=True\nother=1\ngraphicsfullscreen=True\n"
    )
    assert updated.splitlines() == [
        "graphicsfullscreen=False",
        "other=1",
        "winposx=0",
        "winposy=0",
    ]
