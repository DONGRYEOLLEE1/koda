"""Workspace text files, read and written so that an edit changes only what it says it changes: encoding, BOM, line endings and file mode stay as they were."""
from __future__ import annotations

import codecs
import os
import re
import shutil
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

# latin-1 maps every byte, so a file in an unknown encoding still survives the round trip.
_ENCODINGS = ("utf-8", "cp949", "latin-1")
_BOMS = ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"))
_STRAY = re.compile("[\ud800-\udfff]")      # a byte that is no UTF-8, as Python's surrogateescape keeps it, or half of a pair out of some JSON
STRAY_MARK = "\ufffd"                       # and how it is shown


class NotTextError(ValueError):
    pass


@dataclass(frozen=True)
class TextFormat:
    encoding: str = "utf-8"
    bom: bytes = b""
    crlf: bool = False
    stray: bool = False         # UTF-8 with a few bytes that are not. They come back as they were

    def __str__(self) -> str:
        """What sets it apart from the usual UTF-8 with LF, "" when nothing does."""
        encoding = {"utf-8": "UTF-8(BOM)" if self.bom else "", "latin-1": "알 수 없는 인코딩"}.get(self.encoding, self.encoding.upper())
        return "·".join(filter(None, [encoding, "CRLF" if self.crlf else ""]))


def _round_trips(text: str, encoding: str, raw: bytes) -> bool:
    try:
        return text.encode(encoding) == raw
    except UnicodeEncodeError:
        return False


def _mostly_utf8(raw: bytes) -> str | None:
    """One stray byte must not turn a whole UTF-8 file into another encoding, where every Korean word is mojibake."""
    text = raw.decode("utf-8", "surrogateescape")
    stray = len(_STRAY.findall(text))
    return text if sum(ord(ch) > 127 for ch in text) - stray > stray else None


def printable(text: str) -> str:
    """Stray bytes and halves of a character shown as the replacement character. As they are they cannot be sent anywhere."""
    return _STRAY.sub(STRAY_MARK, text)


def visible(text: str) -> str:
    """Every character that is not simply seen as its code. A carriage return or an escape sequence could paint another command over the one a person is asked about."""
    return "".join(ch if ch in "\n\t" or ch.isprintable() else repr(ch)[1:-1] for ch in text)


_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def tame(text: str) -> str:
    """For a terminal: an answer, a title or the name of a file could hold a sequence that sets the clipboard or paints over a line."""
    return _CONTROL.sub(STRAY_MARK, text.replace("\r", ""))


def _guess(raw: bytes) -> tuple[str, str, bool]:
    """(text, its encoding, whether it is UTF-8 with stray bytes)."""
    for encoding in _ENCODINGS:
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            if encoding == "utf-8" and (mostly := _mostly_utf8(raw)) is not None:
                return mostly, encoding, True
            continue
        if encoding == "utf-8" or _round_trips(text, encoding, raw):
            break
    return text, encoding, False


def decode_lines(data: bytes) -> str:
    """Text with lines of several files in it, as a diff is: each line in the encoding that fits it."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return "\n".join(_guess(line)[0] for line in data.split(b"\n"))


def decode(data: bytes) -> tuple[str, TextFormat]:
    """The text with LF line endings, and the format needed to write it back byte for byte. Mixed line endings are left alone."""
    bom, encoding = next(((mark, name) for mark, name in _BOMS if data.startswith(mark)), (b"", ""))
    if not encoding.startswith("utf-16") and b"\x00" in data[:8192]:
        raise NotTextError("바이너리/비텍스트 파일로 보인다")
    raw, stray = data[len(bom):], False
    if encoding.startswith("utf-16"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            raise NotTextError("깨진 UTF-16 파일이다") from None
    else:
        text, encoding, stray = _guess(raw)
    crlf = "\r\n" in text and "\r\r\n" not in text and text.count("\n") == text.count("\r\n")
    return (text.replace("\r\n", "\n") if crlf else text), TextFormat(encoding, bom, crlf, stray)


def encode(text: str, fmt: TextFormat) -> bytes:
    if fmt.crlf:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    return fmt.bom + text.encode(fmt.encoding, "surrogateescape" if fmt.stray else "strict")


def write_atomic(target: Path, data: bytes) -> None:
    """Replace target in one step. A new file gets the mode the umask gives any new file, an existing one keeps its mode."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".koda-tmp-{uuid4().hex[:8]}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if target.exists():
            was, new = target.stat(), tmp.stat()
            if (was.st_uid, was.st_gid) != (new.st_uid, new.st_gid):       # koda as root in a container must not take the user's files over
                with suppress(OSError):         # who is not root cannot give a file away
                    os.chown(tmp, was.st_uid, was.st_gid)
            with suppress(OSError):         # a disk without modes
                shutil.copymode(target, tmp)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
