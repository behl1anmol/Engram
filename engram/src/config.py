"""Engram configuration, schema versions, and store paths."""

import json
import os
from pathlib import Path

from exceptions import EngramError
from utils import atomic_write_text

CONFIG_SCHEMA_VERSION = 1
SUPPORTED_SCHEMA_VERSIONS = {1}

# §3.2 canonical tree, relative to store root
STORE_DIRS = (
    "memories/user",
    "memories/project",
    "memories/feedback",
    "memories/reference",
    "lessons",
    "journal",
    "index",
    "archive",
    "conflicts",
)

DEFAULT_CONFIG = {
    "schema_version": CONFIG_SCHEMA_VERSION,
    "backend": "json",
    "recall_token_budget": 1500,
    "first_run_done": False,
    "created": None,  # stamped at init
    "ttl_defaults": {
        "user": "never",
        "feedback": "365d",
        "project": "180d",
        "reference": "180d",
        "lesson": "365d",
        "journal": "90d",
    },
    "redaction_patterns_extra": [],
}


def store_root() -> Path:
    """Resolve store root: ENGRAM_HOME override, else ~/.agent-memory (§3.1)."""
    override = os.environ.get("ENGRAM_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".agent-memory"


def config_path(root: Path) -> Path:
    return root / "config.json"


def load_config(root: Path) -> dict:
    with open(config_path(root), encoding="utf-8") as f:
        return json.load(f)


def save_config(root: Path, cfg: dict) -> None:
    atomic_write_text(config_path(root), json.dumps(cfg, indent=2) + "\n")


def require_store(root: Path) -> dict:
    if not config_path(root).exists():
        raise EngramError(f"No store at {root}. Run: engram init")
    return load_config(root)
