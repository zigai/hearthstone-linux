from __future__ import annotations

import os
import shutil
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TextIO

LEVEL_WIDTH = 5
FULL_TIME_LAYOUT = "%Y-%m-%d %H:%M:%S"
SHORT_TIME_LAYOUT = "%H:%M:%S"
RELATIVE_WIDTH = 10

_RESET = "\x1b[0m"
_TIMESTAMP_STYLE = "90"
_COMPONENT_STYLE = "1;2"
_LEVEL_STYLES = {
    "trace": "1;37",
    "debug": "1;34",
    "info": "1;32",
    "warn": "1;33",
    "error": "1;31",
    "fatal": "1;7;31",
}
_NAMED_ESCAPES = {
    "\a": "\\a",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\v": "\\v",
}


def color_enabled(out: TextIO) -> bool:
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False

    force = os.environ.get("CLICOLOR_FORCE", "")
    if force and force != "0":
        return True

    return out.isatty()


def output_width(out: TextIO) -> int:
    if not out.isatty():
        return 0

    return shutil.get_terminal_size(fallback=(0, 0)).columns


def safe_text(value: str) -> str:
    parts: list[str] = []
    for char in value:
        if char.isprintable():
            parts.append(char)
        elif char in _NAMED_ESCAPES:
            parts.append(_NAMED_ESCAPES[char])
        else:
            code = ord(char)
            if code < 0x100:
                parts.append(f"\\x{code:02x}")
            elif code < 0x10000:
                parts.append(f"\\u{code:04x}")
            else:
                parts.append(f"\\U{code:08x}")

    return "".join(parts)


def format_relative(moment: datetime, now: datetime) -> str:
    diff = max(now - moment, timedelta())
    if diff < timedelta(seconds=5):
        return "just now"

    if diff < timedelta(minutes=1):
        return f"{int(diff.total_seconds())}s ago"

    if diff < timedelta(hours=1):
        return f"{int(diff.total_seconds() // 60)}m ago"

    if diff < timedelta(days=1):
        return f"{int(diff.total_seconds() // 3600)}h ago"

    if diff < timedelta(days=30):
        return f"{diff.days}d ago"

    return moment.strftime("%Y-%m-%d")


@dataclass
class LogRenderer:
    color: bool = False
    width: int = 0
    relative: bool = False
    utc: bool = False
    short_time: bool = False

    def localize(self, moment: datetime) -> datetime:
        return moment.astimezone(UTC) if self.utc else moment.astimezone()

    def render(
        self,
        *,
        component: str,
        message: str,
        record_time: datetime | None,
        level: str | None,
    ) -> str:
        prefix = ""
        if record_time is not None:
            prefix += self._style(_TIMESTAMP_STYLE, self._format_time(record_time)) + " "

        if level is not None:
            prefix += self._style(_LEVEL_STYLES[level], level.upper().ljust(LEVEL_WIDTH)) + " "

        label = self._style(_COMPONENT_STYLE, f"{safe_text(component)}:")
        text = safe_text(message)
        content = f"{prefix}{label} {text}"
        indent = _visible_width(prefix)
        if self.width <= 0 or _visible_width(content) <= self.width:
            return content

        return self._wrap(prefix, indent, [label, *text.split()])

    def _format_time(self, moment: datetime) -> str:
        local = self.localize(moment)
        if self.relative:
            return format_relative(local, self.localize(datetime.now(UTC))).ljust(RELATIVE_WIDTH)

        layout = SHORT_TIME_LAYOUT if self.short_time else FULL_TIME_LAYOUT
        return local.strftime(layout)

    def _style(self, code: str, text: str) -> str:
        if not self.color or not text:
            return text

        return f"\x1b[{code}m{text}{_RESET}"

    def _wrap(self, prefix: str, indent: int, tokens: list[str]) -> str:
        available = self.width - indent
        if available < 1:
            return prefix + " ".join(tokens)

        continuation = "\n" + " " * indent
        lines: list[str] = []
        current = ""
        current_width = 0
        for token in tokens:
            token_width = _visible_width(token)
            if token_width > available:
                if current:
                    lines.append(current)
                    current, current_width = "", 0

                pieces = _hardwrap(token, available)
                lines.extend(pieces[:-1])
                current, current_width = pieces[-1], _visible_width(pieces[-1])
                continue

            if current and current_width + 1 + token_width > available:
                lines.append(current)
                current, current_width = "", 0

            if current:
                current += " "
                current_width += 1

            current += token
            current_width += token_width

        if current:
            lines.append(current)

        return prefix + continuation.join(lines)


def _visible_width(text: str) -> int:
    width = 0
    in_escape = False
    for char in text:
        if in_escape:
            if char == "m":
                in_escape = False

            continue

        if char == "\x1b":
            in_escape = True
        elif not unicodedata.combining(char):
            width += 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1

    return width


def _hardwrap(token: str, width: int) -> list[str]:
    pieces: list[str] = []
    current = ""
    current_width = 0
    active_style = ""
    index = 0
    length = len(token)
    while index < length:
        if token[index] == "\x1b":
            end = token.find("m", index + 1)
            if end != -1:
                escape = token[index : end + 1]
                active_style = "" if escape == _RESET else escape
                current += escape
                index = end + 1
                continue

        char = token[index]
        index += 1
        char_width = _visible_width(char)
        if current_width > 0 and current_width + char_width > width:
            if active_style:
                current += _RESET

            pieces.append(current)
            current = active_style
            current_width = 0

        current += char
        current_width += char_width

    if current:
        pieces.append(current)

    return pieces or [""]
