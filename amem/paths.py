"""User-local runtime state shared by scheduled jobs and status reporting."""
import os
from pathlib import Path


def state_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "amem"
    return Path.home() / "Library" / "Application Support" / "amem"
