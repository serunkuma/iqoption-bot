"""Session credentials for the IQ Option API.

The ``ssid`` is a live session token. It is read from the environment first, then
from a local ``ssid.env`` file, and it is never logged, never written into a
fixture, and never committed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from .errors import SessionError

ENV_VAR = "IQ_SSID"
DEFAULT_SSID_FILE = "ssid.env"
MASK_VISIBLE_PREFIX = 4
MASK_VISIBLE_SUFFIX = 2


def mask(secret: str) -> str:
    """Return a display-safe form of a secret."""

    if not secret:
        return "<empty>"
    if len(secret) <= MASK_VISIBLE_PREFIX + MASK_VISIBLE_SUFFIX:
        return "*" * len(secret)
    return (
        secret[:MASK_VISIBLE_PREFIX]
        + "*" * (len(secret) - MASK_VISIBLE_PREFIX - MASK_VISIBLE_SUFFIX)
        + secret[-MASK_VISIBLE_SUFFIX:]
    )


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse simple ``KEY=VALUE`` lines. Comments and blanks are ignored."""

    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key:
            values[key] = value
    return values


def load_ssid(
    *,
    repo_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    ssid_file: Optional[Path] = None,
) -> str:
    """Resolve the session token. Environment wins over the file."""

    environ = os.environ if env is None else env
    from_env = str(environ.get(ENV_VAR, "")).strip()
    if from_env:
        return from_env

    root = Path(repo_root) if repo_root is not None else Path.cwd()
    path = Path(ssid_file) if ssid_file is not None else root / DEFAULT_SSID_FILE
    if not path.is_file():
        raise SessionError(
            f"no {ENV_VAR} in the environment and no {path}; "
            f"create {DEFAULT_SSID_FILE} with a single line {ENV_VAR}=<token>"
        )

    values = parse_env_file(path)
    token = str(values.get(ENV_VAR, "")).strip()
    if not token:
        raise SessionError(f"{path} does not define a non-empty {ENV_VAR}")
    return token


@dataclass(frozen=True)
class Session:
    """An authenticated broker session."""

    ssid: str
    balance_id_demo: Optional[int] = None
    balance_id_real: Optional[int] = None

    def __repr__(self) -> str:  # pragma: no cover - defensive
        return f"Session(ssid={mask(self.ssid)!r})"

    def __str__(self) -> str:  # pragma: no cover - defensive
        return self.__repr__()
