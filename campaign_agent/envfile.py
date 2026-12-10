"""Load LRM settings from a local, git-ignored .env file.

Entry points (web UI, CLI, LRM check) call load_env_file() first, so the
credentials live in one file instead of being re-typed in every terminal:

    copy .env.example .env      # Windows        (cp on macOS / Linux)
    # then fill in LRM_EMPLOYEE_ID and LRM_API_KEY

Values already set in the environment win over the file. No dependency:
KEY=VALUE lines, optional quotes, '#' comments.
"""

from __future__ import annotations

import os
from pathlib import Path


def _read(p: Path) -> str:
    """UTF-8 (with or without BOM), or UTF-16 as Windows PowerShell 5 writes with `>` / Out-File."""
    data = p.read_bytes()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig", errors="replace")


def env_file_status(path: str | Path = ".env") -> str:
    """Where the .env file is looked for and what was found - for the LRM check's report."""
    p = Path(path).resolve()
    if p.is_file():
        keys = [line.split("=", 1)[0].strip().removeprefix("export ").strip()
                for line in _read(p).splitlines() if "=" in line and not line.strip().startswith("#")]
        filled = [k for k in ("LRM_EMPLOYEE_ID", "LRM_API_KEY") if os.getenv(k)]
        return f"{p} (found; variables in it: {', '.join(keys) or 'none'}; LRM credentials set: " \
               f"{', '.join(filled) or 'none - fill in LRM_EMPLOYEE_ID and LRM_API_KEY'})"
    for twin in (p.with_name(".env.txt"), p.with_name("env"), p.with_name("env.txt")):
        if twin.is_file():
            return f"{p} (NOT found, but {twin.name} exists: rename it to .env)"
    return f"{p} (NOT found: copy .env.example to .env in this folder, or run from the project folder)"


def load_env_file(path: str | Path = ".env") -> list[str]:
    """Set variables from `path` that are not already set. Returns the names it set."""
    p = Path(path)
    if not p.is_file():
        return []
    loaded = []
    for raw in _read(p).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif value.startswith("#"):
            value = ""  # "KEY=   # comment" leaves KEY empty
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key and value and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def default_lrm_mode() -> str:
    """Entry points run live unless LRM_MODE (environment or .env) says otherwise."""
    return os.getenv("LRM_MODE", "live")
