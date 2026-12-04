from __future__ import annotations

import shlex
from collections.abc import Sequence

import interfacy


class HearthstoneError(interfacy.CommandError):
    """User-actionable failure; the CLI prints its message without a traceback and exits 1."""


class ExternalCommandError(HearthstoneError):
    """External command that could not start or exited with a nonzero status."""

    def __init__(self, command: Sequence[str], returncode: int | None) -> None:
        self.command = list(command)
        self.returncode = returncode
        printable = shlex.join(self.command)
        if returncode is None:
            super().__init__(f"command not found: {printable}")
        else:
            super().__init__(f"command exited with status {returncode}: {printable}")
