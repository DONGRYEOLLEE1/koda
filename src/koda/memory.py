"""What koda keeps from one session to the next: short entries about the person and about the project.

They lie in the home folder and not in the workspace, so a cloned repository cannot bring a memory of its own. Both files have a small hard limit. Whoever wants to add to a full one has to say what goes, because a model that tidies up by itself loses things.
"""
from __future__ import annotations

import re
import subprocess
from contextlib import suppress
from datetime import date
from pathlib import Path

from .artifacts import redact
from .config import koda_home, mark, store_of
from .ways import Ways, changing

SCOPES = ("user", "project")
_TITLES = {"user": "사용자", "project": "이 프로젝트"}
LIMITS = {"user": 1500, "project": 2500}        # characters. All of it stands in every prompt
MAX_ENTRY = 200
_LINE = re.compile(r"(?:[-*] )?(?:(\d{4}-\d\d-\d\d) )?(.+)")      # a line somebody wrote by hand counts too
_INVISIBLE = re.compile(r"[\x00-\x1f\x7f​-‏‪-‮⁠-⁯﻿]")


class MemoryFull(ValueError):
    """Its text tells the agent what to do. Somebody who types /remember cannot name an entry to replace."""


def parse_remember(arg: str) -> tuple[str, str]:
    """`/remember [user|project] <내용>` 인자를 (범위, 내용)으로. 범위를 안 쓰면 project."""
    head, _, rest = arg.strip().partition(" ")
    return (head, rest.strip()) if head in SCOPES and rest.strip() else ("project", arg.strip())


def _git(root: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def project_of(root: Path) -> Path:
    """The folder that stands for the project: all worktrees of a repository are one. The common directory of a submodule or a bare clone is not called .git and stands for itself, because the folder above it holds others too."""
    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir") or root)
    if common != root and _git(root, "check-ignore", "."):       # inside a home folder that is itself a repository, with everything ignored
        return root
    return common.parent if common.name == ".git" else common


_OLD_FILES = ("memory/semantic.md", "memory/procedural.md", "memory/episodic.md", "memory.md")


def left_in(root: Path) -> list[str]:
    """What an older koda has remembered in the folder itself."""
    lines = []
    for path in (root / ".koda" / name for name in _OLD_FILES):
        if path.is_file():
            with suppress(OSError):
                lines += [m.group(2).strip() for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if (m := _LINE.fullmatch(line.strip()))]
    return lines


def _same(text: str) -> str:
    return text.casefold().rstrip(" .!")


def _age(day: str) -> str:
    try:
        days = (date.today() - date.fromisoformat(day)).days
    except ValueError:
        return ""
    return "" if days < 7 else f" ({days}일 전에 적음)"


class Memory:
    def __init__(self, ws_root: str | Path):
        self._root = Path(ws_root).resolve()
        home, self.project = koda_home(), project_of(self._root)
        self._files = {"user": home / "memory" / "user.md"} if home else {}
        if home and (store := store_of(self.project)).is_relative_to(home):       # one in the workspace can have come with the repository
            self._files["project"] = store / "memory.md"
        self.ways = Ways(self._root, self.project)

    def _file(self, scope: str) -> Path | None:
        if scope not in SCOPES:
            raise ValueError(f"범위는 {' 또는 '.join(SCOPES)} 여야 한다: {scope}")
        return self._files.get(scope)

    def entries(self, scope: str) -> list[tuple[str, str]]:
        """[(day it was written, text)], oldest first."""
        path = self._file(scope)
        try:
            lines = path.read_text(encoding="utf-8").splitlines() if path else []
        except OSError:
            lines = []
        return [(m.group(1) or "", m.group(2).strip()) for line in lines if (m := _LINE.fullmatch(line.strip()))]

    def items(self, scope: str) -> list[str]:
        return [text for _, text in self.entries(scope)]

    def take_over(self) -> tuple[int, int]:
        """The entries an older koda has left in the workspace, once the user has said that they are theirs: (how many are here now, how many did not fit)."""
        lines, left = left_in(self._root), 0
        for line in lines:
            try:
                self.remember(line)
            except ValueError:
                left += 1
        return len(lines) - left, left

    def notes(self, among=None) -> str:
        """The entries. among: only those with one of these texts."""
        there = {s: [f"- {text}{_age(day)}" for day, text in self.entries(s) if among is None or text in among] for s in SCOPES}
        return "\n\n".join(f"### {_TITLES[s]}\n" + "\n".join(lines) for s, lines in there.items() if lines)

    def read(self, runs=()) -> str:
        """The text for the system prompt. runs: see Ways.read()."""
        ways = self.ways.read(runs)
        return "\n\n".join(filter(None, (self.notes(), ways and f"### 이 프로젝트에서 통한 테스트·빌드 명령 (koda 가 실행 결과로 적었다)\n{ways}")))

    def holding(self, part: str, scope: str) -> str:
        """The one entry with these words in it, which `replaces` would take away as a whole. "" when there is none, or more than one."""
        hits = [t for t in self.items(scope) if part.strip() and " ".join(part.split()) in t]
        return hits[0] if len(hits) == 1 else ""

    def remember(self, text: str, scope: str = "project", replaces: str = "") -> bool:
        """Adds an entry, or puts it in the place of the one that contains `replaces`. An empty text removes that one. False when it is there already. ValueError with the reason when it cannot be kept."""
        path = self._file(scope)
        text = " ".join(_INVISIBLE.sub(" ", text).split())
        if path is None:
            raise ValueError("홈 폴더가 없거나 쓸 수 없어 저장할 곳이 없다")
        if len(text) > MAX_ENTRY:
            raise ValueError(f"한 항목은 {MAX_ENTRY}자까지다({len(text)}자). 핵심만 한 문장으로 줄여라")
        if redact(text)[1]:
            raise ValueError("비밀값처럼 보이는 것이 들어 있어 저장하지 않는다")
        with changing(path):
            entries = self.entries(scope)
            before = sum(len(t) + 14 for _, t in entries)
            if replaces.strip():
                hits = [i for i, (_, t) in enumerate(entries) if " ".join(replaces.split()) in t]
                if len(hits) != 1:
                    raise ValueError(f"'{replaces}' 이(가) 들어 있는 항목이 {len(hits)}개다. 하나만 가리키게 적어라. 지금 항목:\n" + self._list(entries))
                entries.pop(hits[0])
            elif not text:
                raise ValueError("저장할 내용이 비어 있다")
            if text and _same(text) in [_same(t) for _, t in entries]:
                if not replaces.strip():
                    return False
            elif text:
                entries.append((date.today().isoformat(), text))
            if text and sum(len(t) + 14 for _, t in entries) > max(LIMITS[scope], before * bool(replaces.strip())):      # an older koda allowed more, and a full memory must still take a correction
                raise MemoryFull(f"기억이 가득 찼다({LIMITS[scope]}자). 낡거나 덜 중요한 항목 하나를 replaces 로 가리켜 바꾸어라. 지금 항목:\n" + self._list(entries[:-1]))
            if path.is_file():
                path.with_suffix(".bak").write_bytes(path.read_bytes())
            tmp = path.with_suffix(".tmp")
            tmp.write_text("".join(f"- {day + ' ' if day else ''}{t}\n" for day, t in entries), encoding="utf-8")
            tmp.replace(path)
        if scope == "project":
            mark(self.project)
        return True

    def refused(self, e: Exception) -> str:
        """Why an entry was not kept, for the user."""
        if isinstance(e, MemoryFull):
            return f"기억이 가득 찼습니다. 필요 없는 줄을 지우고 다시 하세요: {' 또는 '.join(str(p) for p in self._files.values() if p.is_file())}\n에이전트에게 말로 시켜도 됩니다. 예: \"기억에서 낡은 항목을 정리해줘\""
        return f"기억하지 못했습니다: {e}"

    @staticmethod
    def _list(entries) -> str:
        return "\n".join(f"- {t}" for _, t in entries) or "(없음)"
