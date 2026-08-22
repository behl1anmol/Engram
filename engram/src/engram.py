#!/usr/bin/env python3
"""Engram — cross-agent persistent memory CLI.

Store layout, formats, and protocols are normative in ARCHITECTURE.md;
section references below (§n) point there.
"""

import argparse
import sys

# Re-export entire public API from domain modules for backwards compatibility
from adapters import (
    BLOCK_BEGIN,
    BLOCK_END,
    EXPORT_README,
    adapter_block,
    adapter_target_path,
    upsert_block,
)
from commands import (
    SHIM_CMD,
    SHIM_SH,
    cmd_adapt,
    cmd_add,
    cmd_delete,
    cmd_doctor,
    cmd_edit,
    cmd_expire,
    cmd_init,
    cmd_journal,
    cmd_lesson,
    cmd_list,
    cmd_pin,
    cmd_protect,
    cmd_purge,
    cmd_recall,
    cmd_reindex,
    cmd_show,
    cmd_unprotect,
    write_shims,
)
from config import (
    CONFIG_SCHEMA_VERSION,
    DEFAULT_CONFIG,
    STORE_DIRS,
    SUPPORTED_SCHEMA_VERSIONS,
    config_path,
    load_config,
    require_store,
    save_config,
    store_root,
)
from doctor import doctor_checks, doctor_fix
from exceptions import ConflictError, EngramError, FrontmatterError
from frontmatter import (
    DATE_RE,
    FIELD_ORDER,
    INT_FIELDS,
    KEY_RE,
    LIST_FIELDS,
    MEMORY_TYPES,
    NAME_RE,
    REQUIRED_FIELDS,
    body_hash,
    parse_memory_text,
    serialize_memory,
    validate_meta,
)
from index import (
    BACKENDS,
    INDEX_SCHEMA_VERSION,
    TYPE_PRIORITY,
    JsonBackend,
    SqliteBackend,
    build_recall_packet,
    entry_from_file,
    expiring_soon,
    get_backend,
    index_delete,
    index_put,
    rank_entries,
    write_memory_md,
)
from store import (
    SECRET_PATTERNS,
    _write_lock,
    active_memory_files,
    archive_memory,
    cas_update,
    cas_update_retry,
    create_memory,
    default_expiry,
    find_memory,
    journal_month_dirs,
    read_memory,
    require_unprotected,
    scan_secrets,
    sweep_expired,
    type_dir,
)
from utils import (
    DURATION_DAYS,
    DURATION_RE,
    _terms,
    atomic_write_text,
    current_agent,
    estimate_tokens,
    is_protected,
    is_wsl,
    parse_duration_days,
    parse_iso_date,
    read_body_input,
    today,
    utc_stamp,
)

ENGRAM_VERSION = "0.1.0"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="engram",
                                description="Engram — persistent user-level memory for AI agents")
    p.add_argument("--version", action="version", version=f"engram {ENGRAM_VERSION}")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("init", help="create store skeleton and config (idempotent)")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("add", help="store a new memory")
    sp.add_argument("--type", required=True, choices=[t for t in MEMORY_TYPES if t != "journal"])
    sp.add_argument("--name", required=True, help="kebab-case slug, unique store-wide")
    sp.add_argument("--description", required=True, help="one line <= 120 chars; recall matches on this")
    sp.add_argument("--expires", help="ISO date or 'never' (default: type TTL from config)")
    sp.add_argument("--tags", help="comma-separated keywords")
    sp.add_argument("--links", help="comma-separated related memory names")
    sp.add_argument("--body-file", help="read body from file (default: stdin)")
    sp.set_defaults(func=cmd_add)

    sp = sub.add_parser("show", help="print one memory file in full")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("edit", help="replace a memory's body (CAS-protected)")
    sp.add_argument("name")
    sp.add_argument("--body-file", help="read new body from file (default: stdin)")
    sp.add_argument("--description", help="optionally update the description too")
    sp.set_defaults(func=cmd_edit)

    sp = sub.add_parser("delete", help="soft-delete a memory into archive/")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_delete)

    sp = sub.add_parser("pin", help="set expires: never")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_pin)

    sp = sub.add_parser("protect",
                        help="mark a memory readonly for agents; pins it unless --keep-expiry (§6.6)")
    sp.add_argument("name")
    sp.add_argument("--keep-expiry", action="store_true",
                    help="keep the current expiry (protected but time-bound, e.g. 'in college until 2030')")
    sp.set_defaults(func=cmd_protect)

    sp = sub.add_parser("unprotect", help="remove protection; lifecycle applies again")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_unprotect)

    sp = sub.add_parser("expire", help="set expiry a duration from now")
    sp.add_argument("name")
    sp.add_argument("--in", dest="in_", required=True, metavar="N[dwmy]",
                    help="e.g. 30d, 6w, 18m, 4y (m~30d, y~365d)")
    sp.set_defaults(func=cmd_expire)

    sp = sub.add_parser("purge", help="permanently delete old archived memories")
    sp.add_argument("--older-than", required=True, metavar="N[dwmy]")
    sp.add_argument("--yes", action="store_true", help="skip confirmation (agents)")
    sp.set_defaults(func=cmd_purge)

    sp = sub.add_parser("recall", help="emit the token-budgeted recall packet (§9)")
    sp.add_argument("--query", help="task context keywords to match against")
    sp.add_argument("--budget", type=int, help="token budget override")
    sp.add_argument("--json", action="store_true", help="machine-readable output")
    sp.set_defaults(func=cmd_recall)

    sp = sub.add_parser("list", help="list memories from the index")
    sp.add_argument("--type", choices=MEMORY_TYPES)
    sp.add_argument("--expiring", action="store_true", help="only memories expiring within 14 days")
    sp.add_argument("--archived", action="store_true", help="list archive/ instead")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("lesson", help="lesson operations (self-learning loop)")
    sp.add_argument("action", choices=["applied"],
                    help="applied: reinforce a lesson that changed behavior this session")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_lesson)

    sp = sub.add_parser("journal", help="add a session journal entry or monthly rollup")
    sp.add_argument("--slug", help="kebab-case topic slug; entry name becomes YYYY-MM-DD-<slug>")
    sp.add_argument("--description", help="one-line summary (required with --slug)")
    sp.add_argument("--tags", help="comma-separated keywords")
    sp.add_argument("--body-file", help="read body from file (default: stdin)")
    sp.add_argument("--rollup", metavar="YYYY-MM",
                    help="generate the monthly rollup skeleton instead")
    sp.set_defaults(func=cmd_journal)

    sp = sub.add_parser("reindex", help="rebuild index and MEMORY.md from markdown")
    sp.add_argument("--backend", choices=["json", "sqlite"],
                    help="also switch index backend (sqlite arrives in M6)")
    sp.set_defaults(func=cmd_reindex)

    sp = sub.add_parser("adapt", help="set up another agent on this store (§11.3)")
    sp.add_argument("--target", required=True,
                    help="codex | copilot | opencode (any name with --export)")
    sp.add_argument("--export", metavar="DIR",
                    help="write adapter files to DIR for manual install instead")
    sp.add_argument("--yes", action="store_true",
                    help="consent to writing the target agent's config file")
    sp.set_defaults(func=cmd_adapt)

    sp = sub.add_parser("doctor", help="store health checks")
    sp.add_argument("--json", action="store_true", help="machine-readable output")
    sp.add_argument("--fix", action="store_true", help="apply safe repairs")
    sp.set_defaults(func=cmd_doctor)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ConflictError as e:
        print(f"conflict: {e}", file=sys.stderr)
        return 3
    except EngramError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
