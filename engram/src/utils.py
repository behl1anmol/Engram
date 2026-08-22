"""Engram utility functions and shared helpers."""

import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from exceptions import EngramError
from frontmatter import DATE_RE

# Durations: days, weeks, months (~30d), years (~365d). Approximations are
# deliberate and documented — expiry is a review trigger, not a contract date.
DURATION_RE = re.compile(r"^(\d+)([dwmy])$")
DURATION_DAYS = {"d": 1, "w": 7, "m": 30, "y": 365}


def is_protected(meta: dict) -> bool:
    return str(meta.get("protected", "")).lower() == "true"


def is_wsl() -> bool:
    """Detect WSL via /proc/version (§3.1)."""
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8").lower()
    except OSError:
        return False


def today() -> str:
    return date.today().isoformat()


def parse_iso_date(val: str | None) -> date | None:
    """Parse a YYYY-MM-DD date safely, returning None for 'never', malformed, or invalid calendar dates."""
    if not val or val == "never" or not isinstance(val, str) or not DATE_RE.match(val):
        return None
    try:
        return date.fromisoformat(val)
    except (ValueError, TypeError):
        return None


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def current_agent() -> str:
    return os.environ.get("ENGRAM_AGENT", "user")


def parse_duration_days(s: str, flag: str) -> int:
    m = DURATION_RE.match(s)
    if not m:
        raise EngramError(f"{flag} wants a duration like 30d, 6w, 18m, 4y — got {s!r}")
    return int(m.group(1)) * DURATION_DAYS[m.group(2)]


def atomic_write_text(target: Path, content: str) -> None:
    """Same-directory temp + fsync + os.replace (§5.4). Atomic on POSIX and NTFS."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if os.environ.get("ENGRAM_TEST_CRASH_BEFORE_REPLACE"):
            os._exit(9)  # crash-safety test hook: die between temp write and replace
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def estimate_tokens(text: str) -> int:
    """chars/4 heuristic — stdlib has no tokenizer; the budget is a cap,
    not an exact count, and this errs conservative for English/markdown."""
    return (len(text) + 3) // 4


def _terms(text: str) -> set:
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) > 1}


def read_body_input(args) -> str:
    if getattr(args, "body_file", None):
        return Path(args.body_file).read_text(encoding="utf-8")
    if sys.stdin.isatty():
        raise EngramError("Provide the body via --body-file or stdin")
    return sys.stdin.read()