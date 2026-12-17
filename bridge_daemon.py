"""Run the per-account bridge daemon process.

Normally auto-started by the first runner or tool via
``engines.runtime.daemon_service.ensure_daemon`` and stopped explicitly with
``python -m tools bridge stop``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

from engines.runtime.daemon_service import (
    BridgeDaemonService,
    load_daemon_settings,
)
from settings import SettingsError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bridge_daemon.py")
    parser.add_argument("--settings", required=True)
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    return parser


async def _serve(args: argparse.Namespace) -> int:
    settings = load_daemon_settings(
        Path(args.settings),
        repo_root=Path(args.repo_root),
        account=args.account,
    )
    service = BridgeDaemonService(
        settings,
        host=args.host,
        port=args.port,
        account=args.account,
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError, ValueError):
            try:
                signal.signal(sig, lambda *_args: stop_event.set())
            except (ValueError, OSError):
                pass
    await service.run(stop_event=stop_event)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        return asyncio.run(_serve(args))
    except SettingsError as exc:
        print(f"bridge daemon settings error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
