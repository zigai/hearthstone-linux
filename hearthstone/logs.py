from __future__ import annotations

import errno
import json
import os
import re
import stat
import sys
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Literal, TextIO

from interfacy import UsageError

from hearthstone.errors import HearthstoneError
from hearthstone.logview import LogRenderer, color_enabled, output_width
from hearthstone.settings import LaunchApp

type LogLevel = Literal["trace", "debug", "info", "warn", "error", "fatal"]

LOG_COMPONENTS: tuple[LaunchApp, ...] = ("battlenet", "hearthstone", "hdt", "all")
FILTER_LEVELS: tuple[LogLevel, ...] = ("trace", "debug", "info", "warn", "error")
DEFAULT_LOG_LINES = 50
MAX_LOG_LINES = 100_000
WATCH_INTERVAL_S = 0.1

_LEVEL_RANK: dict[LogLevel, int] = {
    "trace": 0,
    "debug": 1,
    "info": 2,
    "warn": 3,
    "error": 4,
    "fatal": 5,
}
_LEVEL_ALIASES: dict[str, LogLevel] = {
    "trace": "trace",
    "debug": "debug",
    "info": "info",
    "warn": "warn",
    "warning": "warn",
    "err": "error",
    "error": "error",
    "fatal": "fatal",
    "panic": "fatal",
    "critical": "fatal",
}
_WINE_LEVELS: dict[str, LogLevel] = {
    "err": "error",
    "warn": "warn",
    "fixme": "debug",
    "trace": "trace",
}
_DURATION_MICROSECONDS: dict[str, float] = {
    "ns": 0.001,
    "us": 1,
    "µs": 1,
    "μs": 1,
    "ms": 1_000,
    "s": 1_000_000,
    "m": 60_000_000,
    "h": 3_600_000_000,
    "d": 86_400_000_000,
    "w": 604_800_000_000,
}
_MAX_DURATION = timedelta(days=100_000)
_DURATION_PART = re.compile(r"(\d+\.?\d*|\.\d+)(ns|us|µs|μs|ms|s|m|h|d|w)")
_RFC3339 = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")
_LOCAL_LAYOUTS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")
_CLOCK_LAYOUTS = ("%H:%M:%S", "%H:%M")
_RECORD_TIME = re.compile(
    r"\[?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\]?\s+"
)
_LEADING_LEVEL = re.compile(
    r"(?:\[(trace|debug|info|warn|warning|err|error|fatal|panic|critical)\]:?"
    r"|(trace|debug|info|warn|warning|err|error|fatal|panic|critical):)\s*",
    re.IGNORECASE,
)
_EMBEDDED_LEVEL = re.compile(r"\b(TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL|PANIC|CRITICAL):")
_WINE_LEVEL = re.compile(r"(?:[0-9a-f]{4}:){0,2}(err|warn|fixme|trace):")


@dataclass(frozen=True)
class LogRecord:
    component: LaunchApp
    line: str
    message: str
    time: datetime | None = None
    level: LogLevel | None = None

    def to_json(self) -> dict[str, str]:
        payload = {"component": self.component, "line": self.line}
        if self.time is not None:
            payload["time"] = self.time.isoformat()

        if self.level is not None:
            payload["level"] = self.level

        return payload


@dataclass(frozen=True)
class LogFilter:
    components: tuple[LaunchApp, ...] = LOG_COMPONENTS
    level: LogLevel | None = None
    since: datetime | None = None
    until: datetime | None = None
    grep: re.Pattern[str] | None = None
    invert_match: bool = False

    def matches(self, record: LogRecord) -> bool:
        if self.grep is not None and (self.grep.search(record.line) is None) != self.invert_match:
            return False

        if self.level is not None and _LEVEL_RANK[record.level or "info"] < _LEVEL_RANK[self.level]:
            return False

        if self.since is None and self.until is None:
            return True

        if record.time is None:
            return False

        if self.since is not None and record.time < self.since:
            return False

        return self.until is None or record.time <= self.until


@dataclass(frozen=True)
class LogViewOptions:
    selection: LogFilter = field(default_factory=LogFilter)
    lines: int = DEFAULT_LOG_LINES
    show_all: bool = False
    watch: bool = False
    json_output: bool = False
    pretty: bool = False
    relative: bool = False
    utc: bool = False
    no_wrap: bool = False

    @property
    def bounded(self) -> bool:
        return not self.watch and not self.show_all and self.lines > 0


def parse_view_options(
    *,
    watch: bool = False,
    lines: int | None = None,
    show_all: bool = False,
    level: str | None = None,
    component: str | None = None,
    exclude_component: str | None = None,
    since: str | None = None,
    until: str | None = None,
    grep: str | None = None,
    ignore_case: bool = False,
    invert_match: bool = False,
    relative: bool = False,
    utc: bool = False,
    no_wrap: bool = False,
    json_output: bool = False,
    pretty: bool = False,
    now: datetime | None = None,
) -> LogViewOptions:
    """Validate `logs` flags into view options, raising UsageError before any file is touched."""
    if show_all and lines is not None:
        raise UsageError("--all and --lines cannot be used together")

    if watch and until:
        raise UsageError("--watch and --until cannot be used together")

    if not grep and ignore_case:
        raise UsageError("--ignore-case requires --grep")

    if not grep and invert_match:
        raise UsageError("--invert-match requires --grep")

    if relative and utc:
        raise UsageError("--relative and --utc cannot be used together")

    validate_json_flags(json_output=json_output, pretty=pretty)
    if json_output and (relative or no_wrap):
        raise UsageError("--relative and --no-wrap cannot be used with --json")

    if lines is not None and not 0 <= lines <= MAX_LOG_LINES:
        raise UsageError(f"invalid line count: expected an integer from 0 to {MAX_LOG_LINES}")

    included = parse_components(component) or LOG_COMPONENTS
    excluded = parse_components(exclude_component) or ()
    current = now or datetime.now(UTC)
    since_time = parse_time_filter(since, now=current, utc=utc) if since else None
    until_time = parse_time_filter(until, now=current, utc=utc) if until else None
    if since_time is not None and until_time is not None and since_time > until_time:
        raise UsageError("invalid time filter: --since must not be after --until")

    selection = LogFilter(
        components=tuple(name for name in included if name not in excluded),
        level=parse_level(level) if level is not None else None,
        since=since_time,
        until=until_time,
        grep=compile_grep(grep, ignore_case=ignore_case) if grep else None,
        invert_match=invert_match,
    )
    return LogViewOptions(
        selection=selection,
        lines=lines if lines is not None else DEFAULT_LOG_LINES,
        show_all=show_all,
        watch=watch,
        json_output=json_output,
        pretty=pretty,
        relative=relative,
        utc=utc,
        no_wrap=no_wrap,
    )


def validate_json_flags(*, json_output: bool, pretty: bool) -> None:
    if pretty and not json_output:
        raise UsageError("--pretty requires --json")


def reject_flags(command: str, given: Mapping[str, bool]) -> None:
    for flag, present in given.items():
        if present:
            raise UsageError(f"{flag} cannot be used with '{command}'")


def parse_level(value: str) -> LogLevel:
    level = _LEVEL_ALIASES.get(value.strip().lower())
    if level is None or level not in FILTER_LEVELS:
        raise UsageError("invalid log level: expected trace, debug, info, warn, or error")

    return level


def parse_components(value: str | None) -> tuple[LaunchApp, ...] | None:
    if value is None:
        return None

    components: list[LaunchApp] = []
    for entry in value.split(","):
        name = entry.strip().lower()
        if not name:
            raise UsageError("invalid component filter: component name cannot be empty")

        match = next((component for component in LOG_COMPONENTS if component == name), None)
        if match is None:
            raise UsageError(
                f"invalid component filter: unknown component '{name}', expected "
                + ", ".join(LOG_COMPONENTS)
            )

        if match not in components:
            components.append(match)

    return tuple(components)


def compile_grep(pattern: str, *, ignore_case: bool) -> re.Pattern[str]:
    try:
        return re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as e:
        raise UsageError(f"invalid grep pattern: {e.msg}") from None


def parse_duration(value: str) -> timedelta | None:
    if not value or not re.fullmatch(f"(?:{_DURATION_PART.pattern})+", value):
        return None

    total = timedelta()
    for match in _DURATION_PART.finditer(value):
        amount = float(match.group(1))
        try:
            part = timedelta(microseconds=amount * _DURATION_MICROSECONDS[match.group(2)])
            total += part
        except OverflowError:
            return None

        if (amount > 0 and not part) or total > _MAX_DURATION:
            return None

    return total


def _parse_local_or_clock(text: str, *, day: date, utc: bool) -> datetime | None:
    for layout in _LOCAL_LAYOUTS:
        try:
            return _attach_zone(datetime.strptime(text, layout), utc=utc)  # noqa: DTZ007
        except ValueError:
            continue

    for layout in _CLOCK_LAYOUTS:
        try:
            clock = datetime.strptime(text, layout).time()  # noqa: DTZ007
        except ValueError:
            continue

        return _attach_zone(datetime.combine(day, clock), utc=utc)

    return None


def parse_time_filter(value: str, *, now: datetime, utc: bool) -> datetime:
    """Resolve a --since/--until value to an aware datetime in the display timezone."""
    text = value.strip()
    if not text or text[0] in "+-":
        raise _invalid_time_filter()

    display_now = now.astimezone(UTC) if utc else now.astimezone()
    if text.lower() == "today":
        return _start_of_day(display_now.date(), utc=utc)

    if text.lower() == "yesterday":
        return _start_of_day(display_now.date() - timedelta(days=1), utc=utc)

    duration = parse_duration(text)
    if duration is not None:
        return now - duration

    if _RFC3339.fullmatch(text):
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            raise _invalid_time_filter() from None

    parsed = _parse_local_or_clock(text, day=display_now.date(), utc=utc)
    if parsed is not None:
        return parsed

    raise _invalid_time_filter()


def parse_record(component: LaunchApp, line: str) -> LogRecord:
    message = line
    record_time: datetime | None = None
    match = _RECORD_TIME.match(message)
    if match is not None:
        record_time = _parse_record_time(match.group(1))
        if record_time is not None:
            message = message[match.end() :]

    level: LogLevel | None = None
    leading = _LEADING_LEVEL.match(message)
    if leading is not None:
        level = _LEVEL_ALIASES[(leading.group(1) or leading.group(2)).lower()]
        message = message[leading.end() :]
    elif wine := _WINE_LEVEL.match(message):
        level = _WINE_LEVELS[wine.group(1)]
    elif embedded := _EMBEDDED_LEVEL.search(message):
        level = _LEVEL_ALIASES[embedded.group(1).lower()]

    return LogRecord(component, line, message, record_time, level)


@dataclass(frozen=True)
class LogStore:
    """Per-component launch logs in one directory, each with a single rotated backup."""

    log_dir: Path

    def active_path(self, component: LaunchApp) -> Path:
        return self.log_dir / f"{component}.log"

    def clear(self, components: tuple[LaunchApp, ...]) -> None:
        """Truncate active launch logs and remove rotated backups without creating anything."""
        for component in components:
            _remove_regular_file(self.previous_path(component))
            _truncate_regular_file(self.active_path(component))

    def paths(self) -> dict[LaunchApp, Path]:
        return {component: self.active_path(component) for component in LOG_COMPONENTS}

    def prepare_launch_log(self, component: LaunchApp) -> Path:
        """Rotate a non-empty active log to its backup and return the active path."""
        self.log_dir.mkdir(parents=True, exist_ok=True)
        active = self.active_path(component)
        try:
            info = active.lstat()
        except FileNotFoundError:
            return active

        if not stat.S_ISREG(info.st_mode):
            raise HearthstoneError(f"log path is not a regular file: {active}")

        if info.st_size > 0:
            try:
                active.replace(self.previous_path(component))
            except OSError:
                pass

        return active

    def previous_path(self, component: LaunchApp) -> Path:
        return self.log_dir / f"{component}.prev.log"

    def view(
        self,
        options: LogViewOptions,
        out: TextIO,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Print retained launch logs oldest-first, then follow active logs when watching."""
        renderer = LogRenderer(
            color=color_enabled(out),
            width=0 if options.no_wrap else output_width(out),
            relative=options.relative,
            utc=options.utc,
        )
        tails = {
            component: TailedLog(component, self.active_path(component))
            for component in options.selection.components
        }
        try:
            history: Iterable[LogRecord] = []
            if options.show_all or options.lines > 0:
                history = (
                    record
                    for record in _read_history(self, tails.values(), follow=options.watch)
                    if options.selection.matches(record)
                )
                if not options.show_all:
                    history = deque(history, maxlen=options.lines)
                    renderer.short_time = (
                        options.bounded and not options.relative and _all_today(history, renderer)
                    )
            elif options.watch:
                for tail in tails.values():
                    tail.open_at_end()

            _write_records(out, history, renderer, options)
            if options.watch:
                out.flush()
                _follow(out, tails.values(), renderer, options, sleep)
        finally:
            for tail in tails.values():
                tail.close()


def print_log_paths(store: LogStore, out: TextIO, *, json_output: bool, pretty: bool) -> None:
    files = store.paths()
    if json_output:
        payload = {
            "directory": str(store.log_dir),
            "files": {component: str(path) for component, path in files.items()},
        }
        out.write(_dump_json(payload, pretty=pretty) + "\n")
        return

    out.write(f"{store.log_dir}\n")
    out.writelines(f"{path}\n" for path in files.values())


def confirm_clear(
    components: tuple[LaunchApp, ...],
    *,
    yes: bool,
    json_output: bool,
    stdin: TextIO,
    stderr: TextIO,
) -> bool:
    if yes:
        return True

    if json_output or not stdin.isatty():
        raise UsageError("clearing launch logs requires --yes in non-interactive mode")

    scope = "" if components == LOG_COMPONENTS else ", ".join(components) + " "
    stderr.write(f"Clear {scope}launch logs and rotated backups? [y/N] ")
    stderr.flush()
    answer = stdin.readline().strip().lower()
    if answer in {"y", "yes"}:
        return True

    stderr.write("Aborted.\n")
    return False


def report_cleared(
    store: LogStore,
    components: tuple[LaunchApp, ...],
    out: TextIO,
    *,
    json_output: bool,
    pretty: bool,
) -> None:
    if json_output:
        payload = {
            "cleared": True,
            "directory": str(store.log_dir),
            "components": list(components),
        }
        out.write(_dump_json(payload, pretty=pretty) + "\n")
    elif components == LOG_COMPONENTS:
        out.write("Cleared launch logs\n")
    else:
        out.write(f"Cleared {', '.join(components)} launch logs\n")


def discard_stdout() -> None:
    # The reader closed the pipe; later writes and the interpreter's final flush would fail again.
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, sys.stdout.fileno())
    os.close(devnull)


class TailedLog:
    """Reads one active launch log incrementally across truncation and rotate-by-rename."""

    def __init__(self, component: LaunchApp, path: Path) -> None:
        self.component = component
        self.path = path
        self._handle: BinaryIO | None = None
        self._identity: tuple[int, int] | None = None
        self._offset = 0
        self._partial = b""

    def open_at_end(self) -> None:
        if self._open():
            handle = self._require_handle()
            self._offset = handle.seek(0, os.SEEK_END)

    def read_existing(self, *, keep_partial: bool) -> list[str]:
        if not self._open():
            return []

        lines = self._read_complete()
        if not keep_partial and self._partial:
            lines.append(_decode(self._partial))
            self._partial = b""

        return lines

    def poll(self) -> list[str]:
        if self._handle is None:
            return self.read_existing(keep_partial=True)

        lines = self._read_complete()
        identity = _file_identity(self.path)
        if identity is not None and identity != self._identity:
            lines.extend(self._read_complete())
            if self._partial:
                lines.append(_decode(self._partial))
                self._partial = b""

            self.close()
            lines.extend(self.read_existing(keep_partial=True))

        return lines

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()

        self._handle = None
        self._identity = None
        self._offset = 0
        self._partial = b""

    def _open(self) -> bool:
        if self._handle is not None:
            self.close()

        handle = _open_regular(self.path)
        if handle is None:
            return False

        info = os.fstat(handle.fileno())
        self._handle = handle
        self._identity = (info.st_dev, info.st_ino)
        self._offset = 0
        self._partial = b""
        return True

    def _read_complete(self) -> list[str]:
        handle = self._require_handle()
        if os.fstat(handle.fileno()).st_size < self._offset:
            handle.seek(0)
            self._offset = 0
            self._partial = b""

        data = handle.read()
        self._offset += len(data)
        chunks = (self._partial + data).split(b"\n")
        self._partial = chunks.pop()
        return [_decode(chunk) for chunk in chunks]

    def _require_handle(self) -> BinaryIO:
        if self._handle is None:
            raise HearthstoneError(f"log file is not open: {self.path}")

        return self._handle


def _read_history(
    store: LogStore, tails: Iterable[TailedLog], *, follow: bool
) -> Iterator[LogRecord]:
    sources: list[tuple[int, int, LaunchApp, Path, TailedLog | None]] = []
    for tail in tails:
        for path, owner in ((store.previous_path(tail.component), None), (tail.path, tail)):
            try:
                modified = path.lstat().st_mtime_ns
            except FileNotFoundError:
                continue

            sources.append((modified, len(sources), tail.component, path, owner))

    for _, _, component, path, owner in sorted(sources, key=lambda source: source[:2]):
        if owner is not None:
            lines: Iterable[str] = owner.read_existing(keep_partial=follow)
        else:
            lines = _read_file_lines(path)

        for line in lines:
            record = _parse_raw_record(component, line)
            if record is not None:
                yield record


def _follow(
    out: TextIO,
    tails: Iterable[TailedLog],
    renderer: LogRenderer,
    options: LogViewOptions,
    sleep: Callable[[float], None],
) -> None:
    try:
        while True:
            for tail in tails:
                records = (_parse_raw_record(tail.component, line) for line in tail.poll())
                _write_records(
                    out,
                    (
                        record
                        for record in records
                        if record is not None and options.selection.matches(record)
                    ),
                    renderer,
                    options,
                )

            out.flush()
            sleep(WATCH_INTERVAL_S)
    except KeyboardInterrupt:
        return


def _write_records(
    out: TextIO,
    records: Iterable[LogRecord],
    renderer: LogRenderer,
    options: LogViewOptions,
) -> None:
    for record in records:
        if options.json_output:
            out.write(_dump_json(record.to_json(), pretty=options.pretty) + "\n")
        else:
            out.write(
                renderer.render(
                    component=record.component,
                    message=record.message,
                    record_time=record.time,
                    level=record.level,
                )
                + "\n"
            )


def _all_today(records: Iterable[LogRecord], renderer: LogRenderer) -> bool:
    today = renderer.localize(datetime.now(UTC)).date()
    dates = [renderer.localize(record.time).date() for record in records if record.time]
    return bool(dates) and all(day == today for day in dates)


def _parse_raw_record(component: LaunchApp, raw: str) -> LogRecord | None:
    # A writer that keeps its offset after `logs clear` leaves a NUL-filled hole before new text.
    line = raw.rstrip("\r").lstrip("\x00")
    if not line.strip():
        return None

    return parse_record(component, line)


def _read_file_lines(path: Path) -> Iterator[str]:
    handle = _open_regular(path)
    if handle is None:
        return

    with handle:
        for chunk in handle:
            yield _decode(chunk.rstrip(b"\n"))


def _open_regular(path: Path) -> BinaryIO | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise HearthstoneError(f"log path is not a regular file: {path}") from None

        raise

    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise HearthstoneError(f"log path is not a regular file: {path}")

    return os.fdopen(fd, "rb")


def _truncate_regular_file(path: Path) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise HearthstoneError(f"log path is not a regular file: {path}") from None

        raise

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HearthstoneError(f"log path is not a regular file: {path}")

        os.ftruncate(fd, 0)
    finally:
        os.close(fd)


def _remove_regular_file(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return

    if not stat.S_ISREG(mode):
        raise HearthstoneError(f"log path is not a regular file: {path}")

    path.unlink(missing_ok=True)


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None

    return (info.st_dev, info.st_ino)


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _dump_json(payload: object, *, pretty: bool) -> str:
    if pretty:
        return json.dumps(payload, ensure_ascii=False, indent=2)

    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _parse_record_time(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace(",", "."))
    except ValueError:
        return None

    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def _start_of_day(day: date, *, utc: bool) -> datetime:
    return _attach_zone(datetime(day.year, day.month, day.day), utc=utc)  # noqa: DTZ001


def _attach_zone(naive: datetime, *, utc: bool) -> datetime:
    return naive.replace(tzinfo=UTC) if utc else naive.astimezone()


def _invalid_time_filter() -> UsageError:
    return UsageError(
        "invalid time filter: expected duration (e.g. 15m, 2h, 1d, 1w), "
        "'today', 'yesterday', or date/time"
    )
