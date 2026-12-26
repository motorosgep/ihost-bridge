"""Settings a provider keeps in the data directory (often with credentials, so readable by the owner only)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def read_settings(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_settings(path: Path, data: dict[str, Any]) -> None:
    """Replace the file in one step, so a crash midway cannot lose the credentials in it."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(data, indent=2))
    tmp.replace(path)
