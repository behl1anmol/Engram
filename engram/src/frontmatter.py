"""Frontmatter parsing, serialization, hashing, and validation (§4.2, §4.3)."""

import hashlib
import re

from exceptions import FrontmatterError

MEMORY_TYPES = ("user", "feedback", "project", "reference", "lesson", "journal")

# §4.2 frontmatter schema. Serialization keeps this order for diff-friendly files.
FIELD_ORDER = (
    "name", "description", "type", "created", "updated", "expires", "protected",
    "hash", "source_agent", "tags", "links", "times_applied", "last_applied",
    "archived",
)
REQUIRED_FIELDS = ("name", "description", "type", "created", "updated",
                   "expires", "hash", "source_agent")
LIST_FIELDS = {"tags", "links"}
INT_FIELDS = {"times_applied"}

NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
KEY_RE = re.compile(r"^[a-z_]+$")
DATE_RE = re.compile(
    r"^(?!0000)(?:"
    r"\d{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12]\d|3[01])|(?:0[469]|11)-(?:0[1-9]|[12]\d|30))"
    r"|"
    r"\d{4}-02-(?:0[1-9]|1\d|2[0-8])"
    r"|"
    r"(?:[0-9]{2}(?:0[48]|[2468][048]|[13579][26])|(?:[02468][048]|[13579][26])00)-02-29"
    r")$"
)

def parse_memory_text(text: str, origin: str = "<memory>"):
    """Parse a memory file into (meta: dict, body: str).

    Accepts only the constrained subset: `key: value` scalars and inline
    lists `key: [a, b]`. Anything else (nesting, multi-line values, block
    lists) is rejected — never guessed at (§4.3).
    """
    if not text.startswith("---\n"):
        raise FrontmatterError(f"{origin}: missing opening '---' frontmatter fence")
    end = text.find("\n---\n", 3)
    if end == -1:
        raise FrontmatterError(f"{origin}: missing closing '---' frontmatter fence")
    header = text[4:end + 1]
    body = text[end + 5:]
    if body.startswith("\n"):
        body = body[1:]

    meta = {}
    for lineno, line in enumerate(header.splitlines(), start=2):
        if not line.strip():
            continue
        if line[0] in " \t":
            raise FrontmatterError(
                f"{origin}:{lineno}: indented line — nesting is outside the "
                f"supported frontmatter subset")
        if ":" not in line:
            raise FrontmatterError(f"{origin}:{lineno}: expected 'key: value'")
        key, _, raw = line.partition(":")
        key = key.strip()
        raw = raw.strip()
        if not KEY_RE.match(key):
            raise FrontmatterError(f"{origin}:{lineno}: bad key {key!r}")
        if key in meta:
            raise FrontmatterError(f"{origin}:{lineno}: duplicate key {key!r}")
        if key in LIST_FIELDS:
            if raw.startswith("[") and raw.endswith("]"):
                items = [i.strip().strip("'\"") for i in raw[1:-1].split(",")]
                meta[key] = [i for i in items if i]
            else:
                raise FrontmatterError(
                    f"{origin}:{lineno}: list must be inline '[a, b]'")
        elif raw == "":
            raise FrontmatterError(
                f"{origin}:{lineno}: empty value for {key!r} — nested or "
                f"multi-line values are outside the supported frontmatter subset")
        else:
            if (raw[0] == raw[-1]) and raw[0] in "'\"" and len(raw) >= 2:
                raw = raw[1:-1]
            meta[key] = raw
    for key in INT_FIELDS & meta.keys():
        try:
            meta[key] = int(meta[key])
        except ValueError:
            raise FrontmatterError(f"{origin}: field {key!r} must be an integer")
    return meta, body


def serialize_memory(meta: dict, body: str) -> str:
    lines = ["---"]
    for key in FIELD_ORDER:
        if key not in meta:
            continue
        val = meta[key]
        if key in LIST_FIELDS:
            if not val:
                continue
            lines.append(f"{key}: [{', '.join(val)}]")
        else:
            lines.append(f"{key}: {val}")
    unknown = [k for k in meta if k not in FIELD_ORDER]
    for key in sorted(unknown):  # preserve forward-compatible unknown fields
        lines.append(f"{key}: {meta[key]}")
    lines.append("---")
    lines.append("")
    return "\n".join(lines) + "\n" + body.rstrip("\n") + "\n"


def body_hash(body: str) -> str:
    """SHA-256 of the normalized body, first 16 hex chars (§4.2).

    Normalization: CRLF/CR -> LF, per-line trailing whitespace stripped,
    trailing blank lines stripped — so the same content hashes identically
    on Windows and Linux checkouts.
    """
    norm = body.replace("\r\n", "\n").replace("\r", "\n")
    norm = "\n".join(line.rstrip() for line in norm.split("\n")).rstrip("\n")
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def validate_meta(meta: dict, origin: str = "<memory>") -> None:
    for f in REQUIRED_FIELDS:
        if f not in meta:
            raise FrontmatterError(f"{origin}: missing required field {f!r}")
    name = meta["name"]
    if not NAME_RE.match(name) or len(name) > 64:
        raise FrontmatterError(
            f"{origin}: name {name!r} must be lowercase kebab-case ASCII, <= 64 chars")
    if meta["type"] not in MEMORY_TYPES:
        raise FrontmatterError(
            f"{origin}: type {meta['type']!r} not one of {MEMORY_TYPES}")
    for f in ("created", "updated"):
        if not DATE_RE.match(meta[f]):
            raise FrontmatterError(f"{origin}: {f} must be ISO date YYYY-MM-DD")
    exp = meta["expires"]
    if exp != "never" and not DATE_RE.match(exp):
        raise FrontmatterError(f"{origin}: expires must be ISO date or 'never'")
    if len(meta["description"]) > 120:
        raise FrontmatterError(f"{origin}: description over 120 chars (§9.5)")
    prot = meta.get("protected")
    if prot is not None and str(prot).lower() not in ("true", "false"):
        raise FrontmatterError(f"{origin}: protected must be true or false")
