from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from hearthstone import desktop, io, overlay_helper, settings


def _run_overlay_scenario(
    *,
    primary_display: str | None,
    start_maximized: bool,
    scenario_js: str,
) -> dict[str, object]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute overlay.js behavior tests")

    script = desktop.render_overlay_script(primary_display, start_maximized=start_maximized)
    harness = f"""
function makeSignal() {{
    const listeners = [];
    return {{
        connect(fn) {{ listeners.push(fn); }},
        emit(...args) {{ for (const fn of listeners.slice()) fn(...args); }},
    }};
}}

const KWin = {{ MaximizeArea: 2 }};
const outputs = {{
    "DP-2": {{ name: "DP-2", geometry: {{ x: 0, y: 0, width: 1271, height: 2259 }} }},
    "DP-1": {{ name: "DP-1", geometry: {{ x: 1271, y: 473, width: 2259, height: 1271 }} }},
    "DP-3": {{ name: "DP-3", geometry: {{ x: 3530, y: 36, width: 1271, height: 2259 }} }},
}};
const maximizeAreas = {{
    "DP-2": {{ x: 0, y: 0, width: 1271, height: 2215 }},
    "DP-1": {{ x: 1271, y: 473, width: 2259, height: 1227 }},
    "DP-3": {{ x: 3530, y: 36, width: 1271, height: 2215 }},
}};

function outputForRect(rect) {{
    const cx = rect.x + rect.width / 2;
    const cy = rect.y + rect.height / 2;
    for (const out of Object.values(outputs)) {{
        const g = out.geometry;
        if (cx >= g.x && cx < g.x + g.width && cy >= g.y && cy < g.y + g.height) return out;
    }}
    return null;
}}

const windows = [];
const workspace = {{
    screens: [outputs["DP-2"], outputs["DP-3"], outputs["DP-1"]],
    currentDesktop: {{ id: 1 }},
    activeWindow: null,
    stackingOrder: windows,
    windowList: () => windows.slice(),
    windowAdded: makeSignal(),
    windowRemoved: makeSignal(),
    windowActivated: makeSignal(),
    stackingOrderChanged: makeSignal(),
    currentDesktopChanged: makeSignal(),
    clientArea(option, target, desktop) {{
        if (option !== KWin.MaximizeArea || !target) return null;
        if (target.name && desktop !== undefined) {{
            return maximizeAreas[target.name] || target.geometry;
        }}
        const out = target.output;
        return out ? (maximizeAreas[out.name] || out.geometry) : null;
    }},
}};

function makeWindow({{ caption, resourceClass = "steam_app_default", output, frame, fullScreen = false }}) {{
    let _frame = {{ ...frame }};
    let _output = output;
    let _fullScreen = fullScreen;
    const win = {{
        managed: true,
        caption,
        resourceClass,
        minimized: false,
        onAllDesktops: true,
        desktops: [workspace.currentDesktop],
        noBorder: false,
        skipTaskbar: false,
        skipSwitcher: false,
        keepAbove: false,
        opacity: 1,
        captionChanged: makeSignal(),
        minimizedChanged: makeSignal(),
        frameGeometryChanged: makeSignal(),
        clientGeometryChanged: makeSignal(),
        outputChanged: makeSignal(),
        fullScreenChanged: makeSignal(),
        keepAboveChanged: makeSignal(),
        windowClassChanged: makeSignal(),
        transientChanged: makeSignal(),
        closed: makeSignal(),
        get output() {{ return _output; }},
        set output(val) {{
            if (_output === val) return;
            _output = val;
            win.outputChanged.emit();
        }},
        get fullScreen() {{ return _fullScreen; }},
        set fullScreen(val) {{
            if (_fullScreen === val) return;
            _fullScreen = val;
            win.fullScreenChanged.emit();
        }},
        get frameGeometry() {{ return {{ ..._frame }}; }},
        set frameGeometry(val) {{
            _frame = {{ x: val.x, y: val.y, width: val.width, height: val.height }};
            const nextOutput = outputForRect(_frame);
            const changedOutput = nextOutput && nextOutput !== _output;
            if (changedOutput) _output = nextOutput;
            win.frameGeometryChanged.emit();
            win.clientGeometryChanged.emit();
            if (changedOutput) win.outputChanged.emit();
        }},
        get clientGeometry() {{ return {{ ..._frame }}; }},
    }};
    return win;
}}

{script}

{scenario_js}
"""
    process = subprocess.run(
        [node, "-e", harness],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return json.loads(process.stdout)


def test_overlay_script_moves_and_maximizes_game_from_portrait_monitor_to_primary() -> None:
    outcome = _run_overlay_scenario(
        primary_display="DP-1",
        start_maximized=True,
        scenario_js="""
const game = makeWindow({
    caption: "Hearthstone",
    output: outputs["DP-2"],
    frame: { x: 0, y: 0, width: 1271, height: 1202 },
});
windows.push(game);
workspace.windowAdded.emit(game);
console.log(JSON.stringify({ output: game.output.name, frame: game.frameGeometry }));
""",
    )
    assert outcome == {
        "output": "DP-1",
        "frame": {"x": 1271, "y": 473, "width": 2259, "height": 1227},
    }


def test_overlay_script_preserves_window_size_when_moving_without_start_maximized() -> None:
    outcome = _run_overlay_scenario(
        primary_display="DP-1",
        start_maximized=False,
        scenario_js="""
const game = makeWindow({
    caption: "Hearthstone",
    output: outputs["DP-2"],
    frame: { x: 0, y: 0, width: 1271, height: 900 },
});
windows.push(game);
workspace.windowAdded.emit(game);
console.log(JSON.stringify({ output: game.output.name, frame: game.frameGeometry }));
""",
    )
    assert outcome == {
        "output": "DP-1",
        "frame": {"x": 1271, "y": 473, "width": 1271, "height": 900},
    }


def test_overlay_script_refits_on_screen_change_and_respects_user_fullscreen() -> None:
    outcome = _run_overlay_scenario(
        primary_display=None,
        start_maximized=True,
        scenario_js="""
const game = makeWindow({
    caption: "Hearthstone",
    output: outputs["DP-2"],
    frame: { x: 0, y: 0, width: 1271, height: 1202 },
});
windows.push(game);
workspace.windowAdded.emit(game);
const onPortrait = game.frameGeometry;

game.frameGeometry = { x: 1600, y: 500, width: 1271, height: 1202 };
const afterMove = game.frameGeometry;

game.fullScreen = true;
console.log(JSON.stringify({ onPortrait, afterMove, fullScreen: game.fullScreen }));
""",
    )
    assert outcome == {
        "onPortrait": {"x": 0, "y": 0, "width": 1271, "height": 2215},
        "afterMove": {"x": 1271, "y": 473, "width": 2259, "height": 1227},
        "fullScreen": True,
    }


def test_overlay_script_initializes_once_output_becomes_available() -> None:
    outcome = _run_overlay_scenario(
        primary_display=None,
        start_maximized=True,
        scenario_js="""
const game = makeWindow({
    caption: "Hearthstone",
    output: null,
    frame: { x: 0, y: 0, width: 1271, height: 1202 },
});
windows.push(game);
workspace.windowAdded.emit(game);

game.output = outputs["DP-1"];
console.log(JSON.stringify({ output: game.output.name, frame: game.frameGeometry }));
""",
    )
    assert outcome == {
        "output": "DP-1",
        "frame": {"x": 1271, "y": 473, "width": 2259, "height": 1227},
    }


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


def test_configure_desktop_escapes_exec_special_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(desktop, "cli_executable", lambda: "/home/test/.local/bin/hearthstone")
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)
    prefix = tmp_path / "Games 100% $HOME"
    config = settings.resolve_install_config(
        settings.RuntimeSettings(
            prefix=prefix, compatibility_tools=tmp_path / "compatibilitytools.d"
        ),
        config_path=tmp_path / "config/config.toml",
        yes=True,
    )

    desktop.configure_desktop(io.OperationContext(config))
    entry = (tmp_path / "data/applications/hearthstone.desktop").read_text(encoding="utf-8")
    exec_line = next(line for line in entry.splitlines() if line.startswith("Exec="))
    assert "Games 100%% \\\\$HOME" in exec_line
