"""Store health checks and safe auto-repair (§13.2)."""

import json
import os
from datetime import date
from pathlib import Path

from config import STORE_DIRS, SUPPORTED_SCHEMA_VERSIONS, load_config
from exceptions import EngramError, FrontmatterError
from frontmatter import DATE_RE, body_hash, serialize_memory, validate_meta
from index import get_backend
from store import active_memory_files, journal_month_dirs, read_memory, sweep_expired
from utils import atomic_write_text, is_protected, is_wsl, today, utc_stamp


def doctor_checks(root: Path) -> list:
    """Minimal M0/M1 checks; extended through M7 (§13.2).

    Returns list of {check, status(ok|warn|error), detail}.
    """
    checks = []

    if not root.exists():
        checks.append({"check": "store-exists", "status": "error",
                       "detail": f"No store at {root}. Run: engram init"})
        return checks
    checks.append({"check": "store-exists", "status": "ok", "detail": str(root)})

    probe = root / ".engram-write-probe"
    try:
        probe.write_text("probe", encoding="utf-8")
        probe.unlink()
        checks.append({"check": "store-writable", "status": "ok", "detail": ""})
    except OSError as e:
        checks.append({"check": "store-writable", "status": "error", "detail": str(e)})

    try:
        cfg = load_config(root)
        sv = cfg.get("schema_version")
        if sv in SUPPORTED_SCHEMA_VERSIONS:
            checks.append({"check": "config", "status": "ok", "detail": f"schema_version={sv}"})
        else:
            checks.append({"check": "config", "status": "error",
                           "detail": f"Unsupported schema_version={sv}; supported: {sorted(SUPPORTED_SCHEMA_VERSIONS)}"})
    except FileNotFoundError:
        checks.append({"check": "config", "status": "error",
                       "detail": "config.json missing. Run: engram init"})
    except (json.JSONDecodeError, OSError) as e:
        checks.append({"check": "config", "status": "error", "detail": f"config.json unreadable: {e}"})

    missing = [rel for rel in STORE_DIRS if not (root / rel).is_dir()]
    if missing:
        checks.append({"check": "store-tree", "status": "warn",
                       "detail": f"Missing dirs (run engram init to repair): {', '.join(missing)}"})
    else:
        checks.append({"check": "store-tree", "status": "ok", "detail": ""})

    # M1: schema conformance + hash drift over active memories
    bad, drift, expired = [], [], []
    today_d = date.today()
    for p in active_memory_files(root):
        try:
            _, meta, body = read_memory(p)
            validate_meta(meta, origin=p.name)
        except FrontmatterError as e:
            bad.append(str(e))
            continue
        if meta["hash"] != body_hash(body):
            drift.append(p.name)
        exp = meta.get("expires", "never")
        if (exp != "never" and DATE_RE.match(exp)
                and date.fromisoformat(exp) < today_d and not is_protected(meta)):
            expired.append(p.name)  # protected past-due: review queue's job (§6.6)
    if bad:
        checks.append({"check": "memory-schema", "status": "warn",
                       "detail": f"{len(bad)} nonconforming file(s), skipped by index: " + "; ".join(bad[:5])})
    else:
        checks.append({"check": "memory-schema", "status": "ok", "detail": ""})
    if drift:
        checks.append({"check": "hash-drift", "status": "warn",
                       "detail": f"Hand-edited (hash mismatch), --fix re-stamps: {', '.join(drift[:10])}"})
    else:
        checks.append({"check": "hash-drift", "status": "ok", "detail": ""})
    if expired:
        checks.append({"check": "expired", "status": "warn",
                       "detail": f"{len(expired)} expired memory(ies), --fix archives: {', '.join(expired[:10])}"})
    else:
        checks.append({"check": "expired", "status": "ok", "detail": ""})

    # §13.2 index <-> files bijection: orphans on either side
    try:
        cfg_bij = load_config(root)
        idx_names = {e["name"] for e in get_backend(root, cfg_bij).query()}
        file_names = set()
        for p in active_memory_files(root):
            try:
                _, m, _ = read_memory(p)
                file_names.add(m["name"])
            except FrontmatterError:
                continue
        ghosts = sorted(idx_names - file_names)   # indexed, no file
        unlisted = sorted(file_names - idx_names)  # file, not indexed
        if ghosts or unlisted:
            detail = []
            if ghosts:
                detail.append(f"indexed but no file: {', '.join(ghosts[:5])}")
            if unlisted:
                detail.append(f"file but not indexed: {', '.join(unlisted[:5])}")
            checks.append({"check": "index-bijection", "status": "warn",
                           "detail": "; ".join(detail) + " — --fix rebuilds"})
        else:
            checks.append({"check": "index-bijection", "status": "ok", "detail": ""})
    except (EngramError, OSError, json.JSONDecodeError):
        pass  # config problems already reported above

    # §5.5 / §6.3 unresolved conflicts + archive size report
    n_conflicts = len(list((root / "conflicts").glob("*.md"))) if (root / "conflicts").is_dir() else 0
    n_archived = len(list((root / "archive").glob("*.md"))) if (root / "archive").is_dir() else 0
    if n_conflicts:
        checks.append({"check": "conflicts", "status": "warn",
                       "detail": (f"{n_conflicts} unresolved conflict file(s) in conflicts/ — "
                                  f"reconcile manually, they hold writes that lost a race")})
    else:
        checks.append({"check": "conflicts", "status": "ok", "detail": ""})
    checks.append({"check": "archive", "status": "ok",
                   "detail": f"{n_archived} archived (purge --older-than Nd to trim)"})

    # §14 cloud-synced-folder advisory
    lowered = str(root).lower()
    for marker in ("dropbox", "onedrive", "icloud", "google drive", "googledrive"):
        if marker in lowered:
            checks.append({
                "check": "cloud-sync", "status": "warn",
                "detail": (f"Store path looks cloud-synced ({marker}): make that a conscious "
                           f"choice — sync engines can break atomic-rename assumptions and "
                           f"your memories will live in that cloud account (§14)")})
            break

    # §10.4 scale detection: suggestion only, upgrade needs user consent
    try:
        import time as _time
        cfg_now = load_config(root)
        if cfg_now.get("backend", "json") == "json":
            t0 = _time.monotonic()
            n_active = len(get_backend(root, cfg_now).query())
            elapsed = _time.monotonic() - t0
            if n_active > 500 or elapsed > 0.2:
                checks.append({
                    "check": "index-scale", "status": "warn",
                    "detail": (f"{n_active} active memories, Tier-0 scan {elapsed*1000:.0f}ms — "
                               f"the JSON index is past its comfort zone. With your consent, "
                               f"upgrade: engram reindex --backend sqlite "
                               f"(markdown untouched, reversible)")})
            else:
                checks.append({"check": "index-scale", "status": "ok",
                               "detail": f"{n_active} active, {elapsed*1000:.0f}ms"})
    except (EngramError, OSError, json.JSONDecodeError):
        pass  # config problems already reported above

    # §8.3: completed months with entries but no rollup
    current_month = today()[:7]
    missing_rollups = []
    for month, mdir in journal_month_dirs(root):
        if month >= current_month:
            continue  # only completed months
        if any(mdir.glob("*.md")) and not (mdir.parent / f"{month}-rollup.md").exists():
            missing_rollups.append(month)
    if missing_rollups:
        checks.append({"check": "journal-rollups", "status": "warn",
                       "detail": ("Months lacking a rollup (engram journal --rollup <YYYY-MM>): "
                                  + ", ".join(missing_rollups))})
    else:
        checks.append({"check": "journal-rollups", "status": "ok", "detail": ""})

    # §3.1 WSL dual-store advisory: advisory only, never automatic.
    if is_wsl() and not os.environ.get("ENGRAM_HOME"):
        checks.append({
            "check": "wsl-dual-store", "status": "warn",
            "detail": ("Running under WSL: Windows agents use a separate home directory, "
                       "so this store is not shared with them. To share one store, set "
                       "ENGRAM_HOME=/mnt/c/Users/<user>/.agent-memory on the WSL side "
                       "(note: 9p-mount I/O is slower)."),
        })

    return checks


def doctor_fix(root: Path) -> list:
    """Apply safe repairs (§13.2): re-stamp drifted hashes, archive expired,
    quarantine unparseable files into conflicts/ (preserved for manual
    repair, never deleted), rebuild the index."""
    actions = []
    for p in list(active_memory_files(root)):
        try:
            _, meta, body = read_memory(p)
            validate_meta(meta, origin=p.name)
        except FrontmatterError as e:
            dest = root / "conflicts" / f"{p.stem}.unparseable.md"
            if dest.exists():
                dest = root / "conflicts" / f"{p.stem}.unparseable.{utc_stamp()}.md"
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(p, dest)
            actions.append(f"quarantined unparseable file to conflicts/: {p.name} ({e})")
            continue
        if meta["hash"] != body_hash(body):
            meta["hash"] = body_hash(body)
            meta["updated"] = today()
            atomic_write_text(p, serialize_memory(meta, body))
            actions.append(f"re-stamped hash: {p.name}")
    for dest in sweep_expired(root):
        actions.append(f"archived expired: {dest.name}")
    if actions:
        try:
            get_backend(root, load_config(root)).rebuild()
            actions.append("index rebuilt")
        except (EngramError, OSError, json.JSONDecodeError):
            pass  # index heals lazily on next use; fixes themselves stand
    return actions
