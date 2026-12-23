"""Workspace text files, read and written so that an edit changes only what it says it changes: encoding, BOM, line endings and file mode stay as they were."""
from __future__ import annotations

import codecs
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

# latin-1 maps every byte, so a file in an unknown encoding still survives the round trip.
_ENCODINGS = ("utf-8", "cp949", "latin-1")


class NotTextError(ValueError):
    pass


@dataclass(frozen=True)
class TextFormat:
    encoding: str = "utf-8"
    bom: bool = False
    crlf: bool = False


def _round_trips(text: str, encoding: str, raw: bytes) -> bool:
    try:
        return text.encode(encoding) == raw
    except UnicodeEncodeError:
        return False


def decode(data: bytes) -> tuple[str, TextFormat]:
    """The text with LF line endings, and the format needed to write it back byte for byte. Mixed line endings are left alone."""
    if b"\x00" in data[:8192]:
        raise NotTextError("바이너리/비텍스트 파일로 보인다")
    bom = data.startswith(codecs.BOM_UTF8)
    raw = data[len(codecs.BOM_UTF8):] if bom else data
    text, encoding = "", "utf-8"
    for encoding in _ENCODINGS:
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if encoding == "utf-8" or _round_trips(text, encoding, raw):
            break
    crlf = "\r\n" in text and text.count("\n") == text.count("\r\n")
    return (text.replace("\r\n", "\n") if crlf else text), TextFormat(encoding, bom, crlf)


def encode(text: str, fmt: TextFormat) -> bytes:
    if fmt.crlf:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    data = text.encode(fmt.encoding)
    return codecs.BOM_UTF8 + data if fmt.bom else data


def write_atomic(target: Path, data: bytes) -> None:
    """Replace target in one step. A new file gets the mode the umask gives any new file, an existing one keeps its mode."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".koda-tmp-{uuid4().hex[:8]}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if target.exists():
            shutil.copymode(target, tmp)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
