"""Coordinate the last check and replacement of a path across koda processes."""
from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager, suppress
from pathlib import Path

from .config import KODA_HOME, store_of
from .files import fold, locked


@contextmanager
def writing(root: Path, file: Path):
    """file is the resolved path that will be replaced. A lock on that file would follow its old inode."""
    store = store_of(root)
    # Workspaces can overlap. Share locks in the user's own store, or use the workspace fallback.
    folder = (store if store.name == KODA_HOME else store.parent) / "edit-locks"
    path = folder / hashlib.sha256(os.fsencode(fold(str(file)))).hexdigest()
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = path.open("ab")
    except OSError:         # somebody else's, as after one sudo koda
        yield
        return
    with lock:
        if not locked(lock, 0):         # on a disk without locks it says yes
            raise BlockingIOError
        if not os.fstat(lock.fileno()).st_nlink:      # opened just before the previous owner unlinked it
            raise BlockingIOError
        try:
            yield
        finally:
            with suppress(OSError):
                path.unlink()
