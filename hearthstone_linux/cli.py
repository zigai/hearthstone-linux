"""Command-line interface for hearthstone_linux."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Setup and launch Hearthstone and Hearthstone Deck Tracker on Linux with UMU/Proton")
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    parser.parse_args(argv)
    print("Hello from hearthstone-linux!")

    return 0


if __name__ == "__main__":
    sys.exit(main())
