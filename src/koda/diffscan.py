from __future__ import annotations

MAX_TOTAL_CHARS = 48_000


def _ends(text: str, room: int) -> str:
    """Both ends of a text that is too long, nothing when not even the note has room."""
    note = f"\n... (이 파일의 diff 가운데 {len(text) - room}자 생략)\n"
    room -= len(note)
    return f"{text[:room * 2 // 3]}{note}{text[len(text) - room // 3:]}" if room > 0 else ""


def fair_share(chunks: list[str], limit: int = 0) -> str:
    """One diff text from per-file diffs. Small ones stay whole, and the large ones share the room that is left."""
    room = limit or MAX_TOTAL_CHARS
    if sum(map(len, chunks)) <= room:
        return "".join(chunks)
    share = 0
    for i, size in enumerate(sorted(map(len, chunks))):
        share = room // (len(chunks) - i)
        if size > share:
            break
        room -= size
    return "".join(c if len(c) <= share else _ends(c, share) for c in chunks)
