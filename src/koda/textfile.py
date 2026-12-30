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

_SAMPLE_BYTES = 65_536          # of the lines that are not plain ASCII, to tell an encoding by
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
        encoding = {"utf-8": "UTF-8(BOM)" if self.bom else "", "latin-1": "unknown encoding"}.get(self.encoding, self.encoding.upper())
        return "·".join(filter(None, [encoding, "CRLF" if self.crlf else ""]))


def _round_trips(raw: bytes, encoding: str) -> bool:
    try:
        return raw.decode(encoding).encode(encoding) == raw
    except UnicodeError:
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


def both_ends(text: str, limit: int) -> str:
    """A long text without its middle."""
    half = limit // 2
    return text if len(text) <= limit else f"{text[:half]}\n…(characters left out: {len(text) - 2 * half})…\n{text[len(text) - half:]}"


_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def tame(text: str) -> str:
    """For a terminal: an answer, a title or the name of a file could hold a sequence that sets the clipboard or paints over a line."""
    return _CONTROL.sub(STRAY_MARK, text.replace("\r", ""))


# Encodings of two bytes a letter: the letters that texts are made of, and punctuation and symbols, which tell nothing. Each of these standards puts its rare
# letters behind the common ones, so even one short comment tells them apart. A text that could be several of them is taken for the first.
_LETTERS = {
    "cp949": (rb"[\xb0-\xc8][\xa1-\xfe]", rb"[\xa1-\xa3\xa6-\xa9]."),
    "cp932": (rb"[\x82\x83\x88-\x97][\x40-\xfc]", rb"[\x81\x84\x87]."),
    "gb18030": (rb"[\xb0-\xd7][\xa1-\xfe]", rb"[\xa1-\xa3\xa6-\xa9]."),
    "euc_jp": (rb"[\xa4\xa5\xb0-\xcf][\xa1-\xfe]", rb"[\xa1-\xa3\xa6-\xa9]."),
    "big5": (rb"[\xa4-\xc6][\x40-\xfe]", rb"[\xa1-\xa3]."),
}
_PIECES = {name: re.compile(rb"(%s)|%s|([\x80-\xff][\x40-\xff]?)" % kinds, re.S) for name, kinds in _LETTERS.items()}
_FITS = 0.7         # share of common letters from which on a text is taken for one of them


def _legacy(raw: bytes) -> str:
    """The encoding of a text that is no UTF-8. "latin-1" when it cannot be told: that maps every byte, so the file survives the round trip."""
    sample = b"\n".join(line for line in raw.split(b"\n") if not line.isascii())[:_SAMPLE_BYTES]
    shares = {}
    for name, pieces in _PIECES.items() if re.search(rb"[\x80-\xff]{2}", sample) else ():
        common, rare = map(len, map(b"".join, zip(*pieces.findall(sample))))
        shares[name] = common / max(1, common + rare)
    # In words of one byte a letter, those of Cyrillic have nothing else, and Latin ones a few between the letters of ASCII.
    words = re.findall(rb"[A-Za-z\x80-\xff]*[\x80-\xff][A-Za-z\x80-\xff]*", sample)
    latin = 2 * sum(bool(re.search(rb"[A-Za-z]", word)) for word in words) >= len(words) or not shares
    fitting = [name for name in sorted(shares, key=shares.get, reverse=True) if shares[name] > _FITS]
    return next((name for name in [*fitting, "cp1252" if latin else "cp1251"] if _round_trips(raw, name)), "latin-1")


def _guess(raw: bytes) -> tuple[str, str, bool]:
    """(text, its encoding, whether it is UTF-8 with stray bytes)."""
    try:
        return raw.decode("utf-8"), "utf-8", False
    except UnicodeDecodeError:
        if (mostly := _mostly_utf8(raw)) is not None:
            return mostly, "utf-8", True
    encoding = _legacy(raw)
    return raw.decode(encoding), encoding, False


def decode_lines(data: bytes) -> str:
    """Text whose lines may come from several places, as a diff or the output of a command: what is no UTF-8 is read in the one encoding that fits those lines."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        lines = data.split(b"\n")
    odd = {n: _mostly_utf8(line) for n, line in enumerate(lines) if _broken(line)}
    encoding = _legacy(b"\n".join(lines[n] for n, text in odd.items() if text is None))
    return "\n".join((odd[n] or line.decode(encoding, "replace")) if n in odd else line.decode("utf-8") for n, line in enumerate(lines))


def _broken(line: bytes) -> bool:
    try:
        line.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def _read_as(raw: bytes, encoding: str) -> tuple[str, bool]:
    """(text, whether some of its bytes are none of this encoding)."""
    try:
        text = raw.decode(encoding, "surrogateescape")
        if text.encode(encoding, "surrogateescape") == raw:
            return text, bool(_STRAY.search(text))
    except (LookupError, UnicodeError):
        pass
    raise NotTextError(f"It cannot be read as {encoding}")


def decode(data: bytes, encoding: str = "") -> tuple[str, TextFormat]:
    """The text with LF line endings, and the format needed to write it back byte for byte. Mixed line endings are left alone.

    encoding: as the agent has named it, else it is guessed.
    """
    bom, told = next(((mark, name) for mark, name in _BOMS if data.startswith(mark)), (b"", ""))
    raw, encoding = data[len(bom):], told if told.startswith("utf-16") else encoding
    if encoding:
        text, stray = _read_as(raw, encoding)
    elif b"\x00" in data[:8192]:
        raise NotTextError("It looks like a binary or non-text file")
    else:
        text, encoding, stray = _guess(raw)
    crlf = "\r\n" in text and "\r\r\n" not in text and text.count("\n") == text.count("\r\n")
    return (text.replace("\r\n", "\n") if crlf else text), TextFormat(encoding, bom, crlf, stray)


def as_written(data: bytes) -> str:
    """What a person has written, whatever editor of whatever system they use. A part that is no text in any encoding stays as far as it can be read."""
    try:
        return printable(decode(data)[0])
    except NotTextError:
        return data.decode("utf-8", "replace").replace("\0", "")


def encode(text: str, fmt: TextFormat) -> bytes:
    if fmt.crlf:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    return fmt.bom + text.encode(fmt.encoding, "surrogateescape" if fmt.stray else "strict")


def write_atomic(target: Path, data: bytes, mode: int = 0o666) -> None:
    """Replace target in one step. A new file gets this mode, as far as the umask allows it, an existing one keeps its own."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".koda-tmp-{uuid4().hex[:8]}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except OSError as e:
        e.filename = str(target)        # nobody has heard of the other name
        raise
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
