"""Engram exceptions hierarchy."""


class EngramError(Exception):
    """User-facing error: printed to stderr, non-zero exit, no traceback."""


class FrontmatterError(EngramError):
    pass


class ConflictError(EngramError):
    def __init__(self, name, conflict_path):
        super().__init__(
            f"Write conflict on '{name}': another writer changed the file first. "
            f"Your version was preserved at {conflict_path} — reconcile and retry."
        )
        self.conflict_path = conflict_path
