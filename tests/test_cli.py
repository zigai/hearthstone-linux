from __future__ import annotations

from pathlib import Path

import pytest

from hearthstone import cli, service, settings


def test_cli_merges_toml_config_with_flag_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"""
[runtime]
prefix = "{tmp_path / "from-toml"}"
compatibility_tools = "{tmp_path / "compat"}"
scale = 1.5
windows_user = "custom"
""".lstrip(),
        encoding="utf-8",
    )
    override_prefix = tmp_path / "from-flag"
    captured: list[tuple[settings.InstallConfig, str]] = []
    monkeypatch.setattr(
        service.HearthstoneService,
        "launch",
        lambda self, app: captured.append((self.config, app)),
    )

    cli.build_cli(sys_exit_enabled=False).run(
        cli.HearthstoneCli,
        args=[
            "launch",
            "--app",
            "hdt",
            "--config",
            str(config_path),
            "--prefix",
            str(override_prefix),
        ],
    )
    assert len(captured) == 1
    restored, app = captured[0]
    assert app == "hdt"
    assert restored.prefix == override_prefix
    assert restored.scale == 1.5
    assert restored.windows_user == "custom"
    assert restored.compatibility_tools == tmp_path / "compat"


def test_cli_reports_invalid_override_as_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main(["--config", str(tmp_path / "missing.toml"), "--scale", "9", "verify"])

    assert e.value.code == 1
    assert "invalid runtime option: scale" in capsys.readouterr().err
