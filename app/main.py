"""Thin entry point for the MaintBot Telegram application."""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    _PROJECT_ROOT = Path(__file__).resolve().parent.parent
    if str(_PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(_PROJECT_ROOT))


def main() -> None:
    # Keep every process entry point on the same startup path.  Importing the
    # launcher lazily preserves this module's side-effect-free import contract
    # while ensuring storage recovery happens only after the instance lock.
    from app.launcher import main as launch

    launch()


if __name__ == "__main__":
    main()
