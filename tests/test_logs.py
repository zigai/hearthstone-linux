from __future__ import annotations

import io
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from interfacy import UsageError

from hearthstone import cli, logs
from hearthstone.errors import HearthstoneError
from hearthstone.logview import LogRenderer, color_enabled, format_relative, safe_text

NOW = datetime(2026, 3, 15, 12, 0, 0, tzinfo=UTC)


class FakeTty(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def _clean_color_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NO_COLOR", "NOCOLOR", "CLICOLOR_FORCE", "TERM"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def prefix(tmp_path: Path) -> Path:
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    return tmp_path / "prefix"


def run_cli(prefix: Path, *args: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = 0
    try:
        cli.main(["--prefix", str(prefix), "--config", str(prefix.parent / "config.toml"), *args])
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1

    captured = capsys.readouterr()
    return code, captured.out, captured.err


def write_log(prefix: Path, name: str, text: str) -> Path:
    path = prefix / "logs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_view_reads_previous_log_before_active_log(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prev = write_log(prefix, "hdt.prev.log", "old one\nold two\n")
    active = write_log(prefix, "hdt.log", "new one\n")
    os.utime(prev, (1, 1))
    os.utime(active, (2, 2))

    code, out, _ = run_cli(prefix, "logs", "-c", "hdt", capsys=capsys)

    assert code == 0
    assert out.splitlines() == ["hdt: old one", "hdt: old two", "hdt: new one"]


def test_view_defaults_to_last_fifty_lines(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_log(prefix, "hdt.log", "".join(f"line {i}\n" for i in range(80)))

    _, out, _ = run_cli(prefix, "logs", capsys=capsys)

    lines = out.splitlines()
    assert len(lines) == 50
    assert lines[0] == "hdt: line 30"
    assert lines[-1] == "hdt: line 79"


def test_lines_zero_prints_nothing_and_all_prints_everything(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_log(prefix, "hdt.log", "".join(f"line {i}\n" for i in range(80)))

    _, empty, _ = run_cli(prefix, "logs", "-n", "0", capsys=capsys)
    _, everything, _ = run_cli(prefix, "logs", "--all", capsys=capsys)

    assert empty == ""
    assert len(everything.splitlines()) == 80


def test_component_filters_include_and_exclude(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_log(prefix, "hdt.log", "from hdt\n")
    write_log(prefix, "battlenet.log", "from battlenet\n")
    write_log(prefix, "hearthstone.log", "from hearthstone\n")

    _, only, _ = run_cli(prefix, "logs", "-c", "hdt,battlenet", capsys=capsys)
    _, spaced, _ = run_cli(prefix, "logs", "-c", "hdt", "hearthstone", capsys=capsys)
    _, excluded, _ = run_cli(prefix, "logs", "--exclude-components", "hdt", capsys=capsys)

    assert sorted(only.splitlines()) == ["battlenet: from battlenet", "hdt: from hdt"]
    assert sorted(spaced.splitlines()) == ["hdt: from hdt", "hearthstone: from hearthstone"]
    assert "hdt" not in excluded


def test_level_filter_uses_parsed_levels_and_warning_alias(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_log(
        prefix,
        "hdt.log",
        "[info] started\n[warn] careful\nERROR: broken\n0024:err:ole:failed\n0024:fixme:x:todo\n",
    )

    _, warn, _ = run_cli(prefix, "logs", "-l", "warn", capsys=capsys)
    _, alias, _ = run_cli(prefix, "logs", "-l", "warning", capsys=capsys)
    _, error, _ = run_cli(prefix, "logs", "-l", "error", capsys=capsys)

    assert warn == alias
    assert [line.split(": ", 1)[1] for line in warn.splitlines()] == [
        "careful",
        "broken",
        "0024:err:ole:failed",
    ]
    assert len(error.splitlines()) == 2


def test_grep_ignore_case_and_invert(prefix: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_log(prefix, "hdt.log", "Alpha\nbeta\nALPHA two\n")

    _, exact, _ = run_cli(prefix, "logs", "-g", "Alpha", capsys=capsys)
    _, folded, _ = run_cli(prefix, "logs", "-g", "alpha", "-i", capsys=capsys)
    _, inverted, _ = run_cli(prefix, "logs", "-g", "alpha", "-i", "--invert-match", capsys=capsys)

    assert exact.splitlines() == ["hdt: Alpha"]
    assert len(folded.splitlines()) == 2
    assert inverted.splitlines() == ["hdt: beta"]


def test_since_and_until_exclude_lines_without_timestamps(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_log(
        prefix,
        "hdt.log",
        "2020-01-01 10:00:00 first\nno timestamp\n2030-01-01 10:00:00 later\n",
    )

    _, since, _ = run_cli(prefix, "logs", "--since", "2025-01-01", capsys=capsys)
    _, until, _ = run_cli(prefix, "logs", "--until", "2025-01-01", capsys=capsys)
    _, window, _ = run_cli(
        prefix, "logs", "-s", "2019-01-01", "--until", "2025-01-01 00:00", capsys=capsys
    )

    assert since.splitlines() == ["2030-01-01 10:00:00 hdt: later"]
    assert until.splitlines() == ["2020-01-01 10:00:00 hdt: first"]
    assert window == until


def test_utc_changes_displayed_and_filtered_time(
    prefix: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        write_log(prefix, "hdt.log", "2020-01-01T00:30:00Z started\n")

        _, local, _ = run_cli(prefix, "logs", capsys=capsys)
        _, utc, _ = run_cli(prefix, "logs", "--utc", capsys=capsys)
        _, filtered, _ = run_cli(prefix, "logs", "--since", "2020-01-01 00:00", capsys=capsys)
        _, utc_filtered, _ = run_cli(
            prefix, "logs", "--utc", "--since", "2020-01-01 00:00", capsys=capsys
        )
    finally:
        monkeypatch.undo()
        time.tzset()

    assert local.startswith("2020-01-01 09:30:00 ")
    assert utc.startswith("2020-01-01 00:30:00 ")
    assert filtered.startswith("2020-01-01 09:30:00 ")
    assert utc_filtered.startswith("2020-01-01 00:30:00 ")


def test_same_day_records_show_clock_only(prefix: Path, capsys: pytest.CaptureFixture[str]) -> None:
    today = datetime.now(UTC).astimezone().replace(microsecond=0)
    stamp = today.strftime("%Y-%m-%d %H:%M:%S")
    write_log(prefix, "hdt.log", f"{stamp} INFO: now\n")
    write_log(prefix, "battlenet.log", "2020-01-01 00:00:00 INFO: long ago\n")

    _, mixed, _ = run_cli(prefix, "logs", capsys=capsys)
    _, today_only, _ = run_cli(prefix, "logs", "-c", "hdt", capsys=capsys)
    _, everything, _ = run_cli(prefix, "logs", "-c", "hdt", "--all", capsys=capsys)

    assert stamp in mixed
    assert today_only.startswith(today.strftime("%H:%M:%S") + " ")
    assert everything.startswith(stamp)


def test_json_output_is_ndjson_and_pretty_is_indented(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_log(prefix, "hdt.log", "2020-01-01T00:00:00Z ERROR: bad\nplain\n")

    _, compact, _ = run_cli(prefix, "logs", "--json", capsys=capsys)
    _, pretty, _ = run_cli(prefix, "logs", "--json", "--pretty", capsys=capsys)

    records = [json.loads(line) for line in compact.splitlines()]
    assert records[0] == {
        "component": "hdt",
        "line": "2020-01-01T00:00:00Z ERROR: bad",
        "time": "2020-01-01T00:00:00+00:00",
        "level": "error",
    }
    assert records[1] == {"component": "hdt", "line": "plain"}
    assert pretty.startswith('{\n  "component"')
    assert [
        json.loads(chunk) for chunk in pretty.replace("}\n{", "}\x00{").split("\x00")
    ] == records


def test_missing_log_directory_prints_nothing_and_creates_nothing(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run_cli(prefix, "logs", capsys=capsys)

    assert (code, out, err) == (0, "", "")
    assert not prefix.exists()


def test_path_lists_files_without_creating_them(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, text, _ = run_cli(prefix, "logs", "path", capsys=capsys)
    _, structured, _ = run_cli(prefix, "logs", "path", "--json", capsys=capsys)

    log_dir = prefix / "logs"
    assert text.splitlines() == [
        str(log_dir),
        *(str(log_dir / f"{name}.log") for name in ("battlenet", "hearthstone", "hdt", "all")),
    ]
    payload = json.loads(structured)
    assert payload["directory"] == str(log_dir)
    assert payload["files"]["hdt"] == str(log_dir / "hdt.log")
    assert not prefix.exists()


def test_clear_requires_yes_when_not_interactive(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    active = write_log(prefix, "hdt.log", "keep\n")

    code, out, err = run_cli(prefix, "logs", "clear", capsys=capsys)
    json_code, json_out, _ = run_cli(prefix, "logs", "clear", "--json", capsys=capsys)

    assert (code, out) == (2, "")
    assert "--yes" in err
    assert (json_code, json_out) == (2, "")
    assert active.read_text(encoding="utf-8") == "keep\n"


def test_clear_truncates_logs_and_removes_backups_for_selected_components(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hdt = write_log(prefix, "hdt.log", "a\n")
    hdt_prev = write_log(prefix, "hdt.prev.log", "b\n")
    other = write_log(prefix, "battlenet.log", "c\n")
    other_prev = write_log(prefix, "battlenet.prev.log", "d\n")

    code, out, _ = run_cli(prefix, "logs", "clear", "-y", "-c", "hdt", "--json", capsys=capsys)

    assert code == 0
    assert json.loads(out)["components"] == ["hdt"]
    assert hdt.read_text(encoding="utf-8") == ""
    assert not hdt_prev.exists()
    assert other.read_text(encoding="utf-8") == "c\n"
    assert other_prev.exists()

    run_cli(prefix, "logs", "clear", "--yes", capsys=capsys)
    assert other.read_text(encoding="utf-8") == ""
    assert not other_prev.exists()
    assert sorted(path.name for path in (prefix / "logs").iterdir()) == [
        "battlenet.log",
        "hdt.log",
    ]


def test_clear_does_not_create_missing_files(
    prefix: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = run_cli(prefix, "logs", "clear", "-y", capsys=capsys)

    assert code == 0
    assert not prefix.exists()


@pytest.mark.parametrize(
    ("answer", "confirmed"),
    [
        ("y\n", True),
        ("YES\n", True),
        ("n\n", False),
        ("\n", False),
        ("", False),
        ("maybe\n", False),
    ],
)
def test_confirm_clear_prompts_on_interactive_stdin(answer: str, confirmed: bool) -> None:
    stdin = FakeTty(answer)
    stderr = io.StringIO()

    result = logs.confirm_clear(
        logs.LOG_COMPONENTS, yes=False, json_output=False, stdin=stdin, stderr=stderr
    )

    assert result is confirmed
    assert "[y/N]" in stderr.getvalue()


@pytest.mark.parametrize(
    "args",
    [
        ["-a", "-n", "5"],
        ["-w", "--until", "1h"],
        ["-i"],
        ["--invert-match"],
        ["--relative", "--utc"],
        ["--pretty"],
        ["--json", "--relative"],
        ["--json", "--no-wrap"],
        ["-n", "-1"],
        ["-n", "100001"],
        ["--since", "1h", "--until", "2h"],
        ["-l", "loud"],
        ["--since", "yesterdayish"],
        ["--until", "-5m"],
        ["-g", "("],
        ["-c", ""],
        ["-c", "hdt,"],
        ["-c", "bogus"],
        ["--exclude-components", ""],
        ["--yes"],
        ["path", "-w"],
        ["path", "-c", "hdt"],
        ["path", "--pretty"],
        ["path", "--yes"],
        ["clear", "-n", "5"],
        ["clear", "--grep", "x"],
        ["clear", "--pretty", "-y"],
    ],
)
def test_invalid_flag_combinations_exit_2_without_touching_files(
    prefix: Path, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    active = write_log(prefix, "hdt.log", "keep\n")
    missing_config = prefix.parent / "config.toml"
    missing_config.unlink()

    code, out, err = run_cli(prefix, "logs", *args, capsys=capsys)

    assert (code, out) == (2, "")
    assert "error" in err
    assert active.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("15m", timedelta(minutes=15)),
        ("2h", timedelta(hours=2)),
        ("1d", timedelta(days=1)),
        ("1w", timedelta(weeks=1)),
        ("1w2d3h", timedelta(weeks=1, days=2, hours=3)),
        ("1.5d", timedelta(hours=36)),
        ("90s", timedelta(seconds=90)),
    ],
)
def test_parse_duration_accepts_compound_and_fractional_units(
    text: str, expected: timedelta
) -> None:
    assert logs.parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "5", "m", "1x", "1d x", "-1h", "1h-", "500ns"])
def test_parse_duration_rejects_malformed_values(text: str) -> None:
    assert logs.parse_duration(text) is None


@pytest.mark.parametrize("text", ["30000000000h", "1" + "0" * 400 + "s", "100001d"])
def test_parse_duration_rejects_oversized_values(text: str) -> None:
    assert logs.parse_duration(text) is None


def test_parse_time_filter_resolves_keywords_clocks_and_timestamps() -> None:
    now = datetime(2026, 3, 15, 12, 30, 45, tzinfo=UTC)

    assert logs.parse_time_filter("1h", now=now, utc=True) == now - timedelta(hours=1)
    assert logs.parse_time_filter("today", now=now, utc=True) == datetime(2026, 3, 15, tzinfo=UTC)
    assert logs.parse_time_filter("yesterday", now=now, utc=True) == datetime(
        2026, 3, 14, tzinfo=UTC
    )
    assert logs.parse_time_filter("08:15", now=now, utc=True) == datetime(
        2026, 3, 15, 8, 15, tzinfo=UTC
    )
    assert logs.parse_time_filter("08:15:20", now=now, utc=True) == datetime(
        2026, 3, 15, 8, 15, 20, tzinfo=UTC
    )
    assert logs.parse_time_filter("2026-01-02 03:04", now=now, utc=True) == datetime(
        2026, 1, 2, 3, 4, tzinfo=UTC
    )
    assert logs.parse_time_filter("2026-01-02T03:04:05+02:00", now=now, utc=True) == datetime(
        2026, 1, 2, 1, 4, 5, tzinfo=UTC
    )


@pytest.mark.parametrize(
    "text", ["sometime", "0000-00-00T00:00:00Z", "2026-13-01T00:00:00Z", "2026-01-01T25:00:00Z"]
)
def test_parse_time_filter_rejects_invalid_values(text: str) -> None:
    with pytest.raises(UsageError):
        logs.parse_time_filter(text, now=NOW, utc=True)


def test_prepare_launch_log_rotates_regular_log_and_rejects_symlink(prefix: Path) -> None:
    store = logs.LogStore(prefix / "logs")
    active = write_log(prefix, "hdt.log", "old\n")

    assert store.prepare_launch_log("hdt") == active

    assert not active.exists()
    assert store.previous_path("hdt").read_text(encoding="utf-8") == "old\n"

    target = write_log(prefix, "target.txt", "keep\n")
    active.symlink_to(target)

    with pytest.raises(HearthstoneError, match="not a regular file"):
        store.prepare_launch_log("hdt")

    assert active.is_symlink()
    assert store.previous_path("hdt").read_text(encoding="utf-8") == "old\n"


def test_poll_keeps_lines_written_just_before_rotation(
    prefix: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = write_log(prefix, "hdt.log", "history\n")
    tail = logs.TailedLog("hdt", active)
    tail.open_at_end()
    file_identity = logs._file_identity

    def rotate_after_first_read(path: Path) -> tuple[int, int] | None:
        with active.open("a", encoding="utf-8") as handle:
            handle.write("late\n")

        active.replace(active.with_suffix(".prev.log"))
        active.write_text("fresh\n", encoding="utf-8")
        return file_identity(path)

    monkeypatch.setattr(logs, "_file_identity", rotate_after_first_read)

    assert tail.poll() == ["late", "fresh"]
    tail.close()


def test_poll_flushes_unterminated_line_before_rotation(prefix: Path) -> None:
    store = logs.LogStore(prefix / "logs")
    active = write_log(prefix, "hdt.log", "first\n")
    tail = logs.TailedLog("hdt", active)
    assert tail.read_existing(keep_partial=True) == ["first"]

    with active.open("a", encoding="utf-8") as handle:
        handle.write("unterminated-final")

    store.prepare_launch_log("hdt")
    active.write_text("fresh\n", encoding="utf-8")

    assert tail.poll() == ["unterminated-final", "fresh"]
    tail.close()


def test_watch_prints_only_new_lines_across_append_truncate_and_rotation(
    prefix: Path,
) -> None:
    active = write_log(prefix, "hdt.log", "history\n")
    options = logs.parse_view_options(watch=True, lines=0, component="hdt")
    out = io.StringIO()
    steps = iter(
        [
            lambda: active.open("a", encoding="utf-8").write("appended\n"),
            lambda: active.write_text("truncated\n", encoding="utf-8"),
            lambda: (
                active.replace(active.with_suffix(".prev.log")),
                active.write_text("rotated\n", encoding="utf-8"),
            ),
        ]
    )

    def sleep(_: float) -> None:
        step = next(steps, None)
        if step is None:
            raise KeyboardInterrupt

        step()

    logs.LogStore(prefix / "logs").view(options, out, sleep=sleep)

    assert out.getvalue().splitlines() == [
        "hdt: appended",
        "hdt: truncated",
        "hdt: rotated",
    ]


def test_watch_with_history_prints_it_first_and_ctrl_c_returns_cleanly(prefix: Path) -> None:
    write_log(prefix, "hdt.log", "one\ntwo\n")
    options = logs.parse_view_options(watch=True, lines=1, component="hdt")
    out = io.StringIO()

    def sleep(_: float) -> None:
        raise KeyboardInterrupt

    logs.LogStore(prefix / "logs").view(options, out, sleep=sleep)

    assert out.getvalue() == "hdt: two\n"


def test_view_ignores_nul_hole_left_by_cleared_log(prefix: Path) -> None:
    write_log(prefix, "hdt.log", "\x00\x00\x00fresh\n")
    out = io.StringIO()

    logs.LogStore(prefix / "logs").view(logs.parse_view_options(component="hdt"), out)

    assert out.getvalue() == "hdt: fresh\n"


def test_renderer_uses_base_ansi_palette() -> None:
    renderer = LogRenderer(color=True)
    moment = datetime(2020, 1, 1, 10, 0, 0, tzinfo=UTC)

    line = LogRenderer(color=True, utc=True).render(
        component="hdt", message="msg", record_time=moment, level="warn"
    )

    assert line == (
        "\x1b[90m2020-01-01 10:00:00\x1b[0m \x1b[1;33mWARN \x1b[0m \x1b[1;2mhdt:\x1b[0m msg"
    )
    fatal = renderer.render(component="a", message="m", record_time=None, level="fatal")
    assert "\x1b[1;7;31mFATAL\x1b[0m" in fatal


def test_renderer_without_color_has_no_escapes() -> None:
    line = LogRenderer(utc=True).render(
        component="hdt",
        message="msg",
        record_time=datetime(2020, 1, 1, 10, 0, 0, tzinfo=UTC),
        level="info",
    )

    assert line == "2020-01-01 10:00:00 INFO  hdt: msg"


def test_renderer_wraps_with_hanging_indent_and_no_wrap_disables_it() -> None:
    moment = datetime(2020, 1, 1, 10, 0, 0, tzinfo=UTC)
    message = "alpha beta gamma delta epsilon zeta eta theta"
    wrapped = LogRenderer(width=40, utc=True).render(
        component="hdt", message=message, record_time=moment, level="info"
    )
    flat = LogRenderer(width=0, utc=True).render(
        component="hdt", message=message, record_time=moment, level="info"
    )

    lines = wrapped.splitlines()
    indent = len("2020-01-01 10:00:00 INFO  ")
    assert len(lines) > 1
    assert all(len(line) <= 40 for line in lines)
    assert all(line.startswith(" " * indent) for line in lines[1:])
    assert " ".join(part.strip() for part in lines).replace("hdt: ", "") != ""
    assert flat.count("\n") == 0
    assert flat.endswith(message)


def test_renderer_hardwraps_unbreakable_words() -> None:
    line = LogRenderer(width=20).render(
        component="c", message="x" * 50, record_time=None, level=None
    )

    assert all(len(part) <= 20 for part in line.splitlines())
    assert "".join(line.split()).replace("c:", "", 1) == "x" * 50


def test_renderer_hardwrap_preserves_ansi_sequences_on_narrow_width() -> None:
    rendered = LogRenderer(color=True, width=5).render(
        component="battlenet", message="", record_time=None, level=None
    )

    assert rendered == "\x1b[1;2mbattl\x1b[0m\n\x1b[1;2menet:\x1b[0m"


def test_control_characters_and_escapes_are_neutralised() -> None:
    hostile = "a\x1b[31mred\x07\x00\u202e\tb"

    assert safe_text(hostile) == "a\\x1b[31mred\\a\\x00\\u202e\\tb"
    rendered = LogRenderer().render(
        component="x\x1b", message=hostile, record_time=None, level=None
    )
    assert "\x1b" not in rendered


def test_relative_times_follow_the_wall_clock() -> None:
    moment = NOW - timedelta(minutes=2)

    assert format_relative(NOW, NOW) == "just now"
    assert format_relative(NOW - timedelta(seconds=30), NOW) == "30s ago"
    assert format_relative(moment, NOW) == "2m ago"
    assert format_relative(NOW - timedelta(hours=5), NOW) == "5h ago"
    assert format_relative(NOW - timedelta(days=3), NOW) == "3d ago"
    assert format_relative(NOW - timedelta(days=45), NOW) == "2026-01-29"
    recent = datetime.now(UTC) - timedelta(minutes=2)
    line = LogRenderer(relative=True).render(
        component="hdt", message="m", record_time=recent, level=None
    )
    assert line == "2m ago     hdt: m"


def test_color_enabled_honours_environment_and_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    assert color_enabled(FakeTty())
    assert not color_enabled(io.StringIO())

    monkeypatch.setenv("CLICOLOR_FORCE", "1")
    assert color_enabled(io.StringIO())

    monkeypatch.setenv("NO_COLOR", "1")
    assert not color_enabled(FakeTty())

    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert not color_enabled(FakeTty())
