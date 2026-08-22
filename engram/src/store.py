"""Store layout, file operations, locking, CAS concurrency, and lifecycle (§3, §5, §6)."""

import os
import re
from datetime import date, timedelta
from pathlib import Path

from exceptions import ConflictError, EngramError, FrontmatterError
from frontmatter import DATE_RE, body_hash, parse_memory_text, serialize_memory, validate_meta
from utils import atomic_write_text, is_protected, parse_duration_days, today, utc_stamp

# §14 secret deny-patterns. Writers refuse content matching any of these.
SECRET_PATTERNS = (
    ("api key (sk-...)", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("credential in URL", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s@]+@")),
    ("password assignment", re.compile(r"(?i)\b(?:password|passwd|pwd)\s*[=:]\s*\S+")),
)


def type_dir(root: Path, mtype: str) -> Path:
    if mtype == "lesson":
        return root / "lessons"
    if mtype == "journal":
        return root / "journal"
    return root / "memories" / mtype


def active_memory_files(root: Path):
    """Yield every active (non-archived) memory file path."""
    for sub in ("memories/user", "memories/project", "memories/feedback",
                "memories/reference", "lessons"):
        d = root / sub
        if d.is_dir():
            yield from sorted(d.glob("*.md"))
    jd = root / "journal"
    if jd.is_dir():
        for p in sorted(jd.rglob("*.md")):
            yield p


def find_memory(root: Path, name: str) -> Path:
    for p in active_memory_files(root):
        if p.stem == name:
            return p
    raise EngramError(f"No active memory named '{name}'. See: engram list")


def read_memory(path: Path):
    text = path.read_text(encoding="utf-8")
    meta, body = parse_memory_text(text, origin=path.name)
    return text, meta, body


def scan_secrets(text: str, cfg: dict):
    """Return the label of the first matched deny-pattern, or None (§14)."""
    for label, rx in SECRET_PATTERNS:
        if rx.search(text):
            return label
    for extra in cfg.get("redaction_patterns_extra", []):
        try:
            if re.search(extra, text):
                return f"custom pattern {extra!r}"
        except re.error:
            continue  # invalid user pattern: doctor reports it, writes don't crash
    return None


def default_expiry(cfg: dict, mtype: str) -> str:
    ttl = cfg.get("ttl_defaults", {}).get(mtype, "never")
    if ttl == "never":
        return "never"
    days = parse_duration_days(ttl, f"config ttl_defaults.{mtype}")
    return (date.today() + timedelta(days=days)).isoformat()


def create_memory(root: Path, meta: dict, body: str) -> Path:
    """Create a new memory file. Exclusive-create makes simultaneous
    same-name creation an explicit error, not a silent overwrite (§5.3)."""
    meta["hash"] = body_hash(body)
    validate_meta(meta)
    path = type_dir(root, meta["type"]) / f"{meta['name']}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8") as f:
            f.close()
    except FileExistsError:
        raise EngramError(
            f"Memory '{meta['name']}' already exists at {path}. "
            f"Update it (engram edit) instead of duplicating (§6.5).")
    atomic_write_text(path, serialize_memory(meta, body))
    return path


class _write_lock:
    """Short-lived exclusive-create lock in locks/ guarding one memory's
    check+write section. Stale locks (crashed holder) are stolen after
    STALE_SECONDS, so nothing ever wedges the store."""

    STALE_SECONDS = 10.0
    WAIT_SECONDS = 3.0

    def __init__(self, root: Path, name: str):
        self.path = root / "locks" / f"{name}.lock"

    def __enter__(self):
        import random
        import time
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.WAIT_SECONDS
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except OSError:
                    continue  # holder just released; retry create
                if age > self.STALE_SECONDS:
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                if time.time() > deadline:
                    raise EngramError(
                        f"Store busy: could not lock '{self.path.stem}' within "
                        f"{self.WAIT_SECONDS}s — retry, or remove a stale "
                        f"{self.path} if no other agent is running")
                time.sleep(random.uniform(0.002, 0.015))

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except OSError:
            pass
        return False


def cas_update(root: Path, name: str, mutate, agent: str,
               preserve_conflict: bool = True) -> Path:
    """Optimistic compare-and-swap update (§5.3).

    `mutate(meta, body) -> (meta, body)` builds the intended new version.
    CAS token: the full raw text read at step 1 — strictly stronger than the
    stored body hash alone, since it also catches metadata-only races
    (e.g. concurrent pin vs expire) that share a body hash.
    On conflict the intended version goes to conflicts/, nothing is lost (§5.5).
    `preserve_conflict=False` skips that file — only for callers that retry
    with a freshly derived mutation (e.g. counter bumps), where the losing
    intermediate is not user judgment worth keeping.
    """
    path = find_memory(root, name)
    raw_read, meta, body = read_memory(path)
    new_meta, new_body = mutate(dict(meta), body)
    new_meta["updated"] = today()
    new_meta["hash"] = body_hash(new_body)
    new_meta["source_agent"] = agent
    validate_meta(new_meta)
    # Micro-lock around check+write: closes the §5.3 residual race between
    # engram processes (proven to lose counter increments under contention).
    # Not the locking AD-5 rejected: held for milliseconds, exclusive-create
    # (portable on POSIX/NTFS), and a crashed holder self-heals via the
    # stale-steal timeout — no stuck-lock failure mode (P6). Out-of-band
    # writers (hand edits) are still caught by the raw-text compare below.
    with _write_lock(root, name):
        raw_current = path.read_text(encoding="utf-8")
        if raw_current != raw_read:
            if not preserve_conflict:
                raise ConflictError(name, "(retryable — no conflict file written)")
            conflict_path = (root / "conflicts" /
                             f"{name}.{utc_stamp()}.{os.getpid()}.{agent}.md")
            atomic_write_text(conflict_path, serialize_memory(new_meta, new_body))
            raise ConflictError(name, conflict_path)
        atomic_write_text(path, serialize_memory(new_meta, new_body))
    return path


def cas_update_retry(root: Path, name: str, mutate, agent: str,
                     attempts: int = 8) -> Path:
    """CAS with retry for mutations derived freshly from current state each
    attempt (increments, renewals). Safe because losing an attempt loses
    nothing: the next attempt re-reads and re-derives (§7.4)."""
    import random
    import time
    last = None
    for _ in range(attempts):
        try:
            return cas_update(root, name, mutate, agent, preserve_conflict=False)
        except ConflictError as e:
            last = e
            time.sleep(random.uniform(0.005, 0.05))
    if last is not None:
        raise last
    raise ConflictError(name, f"(retry exhausted after {attempts} attempts)")


def archive_memory(root: Path, path: Path, meta: dict, body: str) -> Path:
    """Soft delete: stamp archived date, move under archive/ (§6.3)."""
    meta["archived"] = today()
    dest = root / "archive" / path.name
    if dest.exists():
        dest = root / "archive" / f"{path.stem}.{utc_stamp()}.md"
    atomic_write_text(dest, serialize_memory(meta, body))
    path.unlink()
    return dest


def sweep_expired(root: Path):
    """Move expired memories to archive/ (§6). Returns archived paths."""
    swept = []
    today_d = date.today()
    for path in list(active_memory_files(root)):
        try:
            _, meta, body = read_memory(path)
        except FrontmatterError:
            continue  # nonconforming files are doctor's business, not sweep's
        if is_protected(meta):
            continue  # protected: no automated lifecycle action, ever (§6.6)
        exp = meta.get("expires", "never")
        if exp != "never" and DATE_RE.match(exp) and date.fromisoformat(exp) < today_d:
            swept.append(archive_memory(root, path, meta, body))
    return swept


def journal_month_dirs(root: Path):
    """Yield (YYYY-MM, dir) for every month directory under journal/."""
    jd = root / "journal"
    if not jd.is_dir():
        return
    for ydir in sorted(d for d in jd.iterdir() if d.is_dir()):
        for mdir in sorted(d for d in ydir.iterdir() if d.is_dir()):
            yield mdir.name, mdir


def require_unprotected(meta: dict, name: str, action: str) -> None:
    """§6.6 protection gate: two-step friction, not a security boundary —
    the user can always `unprotect` first or hand-edit their own files."""
    if is_protected(meta):
        raise EngramError(
            f"'{name}' is protected — {action} refused. If the user explicitly "
            f"wants this, run: engram unprotect {name}  (then retry)")
