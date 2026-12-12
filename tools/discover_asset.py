"""Compatibility entry point for ``runner.py asset-discover``."""

from __future__ import annotations

import sys

from runner import main


if __name__ == "__main__":
    raise SystemExit(main(["asset-discover", *sys.argv[1:]]))
