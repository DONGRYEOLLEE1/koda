"""Random turns in and around folders that git ignores, then an undo. UNDO_ORDERS=2000 runs that many."""
from __future__ import annotations

import os
import random
import time
from collections import Counter

import pytest
from test_checkpoint import Turn, _repo, _tree, _write

from koda.agent.toollog import ME, ToolLog

FILES = {"app.py": "app\n", "docs/index.html": "page\n", "docs/x.md": "x\n", "public/logo.png": "logo", "conf/app.py": "conf\n", "uploads/a.jpg": "photo a", "uploads/b.jpg": "photo b", "uploads/sub/c.jpg": "photo c",
         "dist/index.html": "build\n", "dist/img/logo.png": "built logo", "dist/.env": "KEY=dist", ".env": "KEY=root", "conf/.env": "KEY=conf", "conf/data/d.json": "data"}
RULES = ["/uploads/\n/dist/\n.env\n/conf/data/\n", "uploads/\ndist/\n.env\ndata/\n"]


def step(pick, root, name):
    """Something that people and commands do, or None when it cannot be done here."""
    files = [path for path in _tree(root) if path != ".gitignore"]
    folders = sorted({str(parent) for path in files for parent in (root / path).relative_to(root).parents} - {"."})
    kind = pick.choices(["folder", "file", "over", "new", "write", "delete"], [4, 4, 1.5, 1.5, 1.5, 0.5])[0]
    if kind == "folder" and folders:
        old, new = pick.choice(folders), pick.choice(["pics", "site", "public/pics", "docs/pics", "uploads", "dist", "data"])
    elif kind in ("file", "over") and files:
        old, new = pick.choice(files), pick.choice(files)
        if kind == "file":
            new = pick.choice(["", *(folder + "/" for folder in folders)]) + pick.choice([old.rpartition("/")[2], f"{name}.txt"])
    elif kind == "new":
        return lambda: _write(root, {pick.choice(["", *(folder + "/" for folder in folders)]) + f"{name}.txt": name})
    elif kind == "write" and files:
        return lambda: _write(root, {pick.choice(files): name})
    elif files:
        return (root / pick.choice(files)).unlink
    if old == new or new.startswith(old + "/") or kind != "over" and os.path.lexists(root / new):
        return None

    def move():
        (root / new).parent.mkdir(parents=True, exist_ok=True)
        os.replace(root / old, root / new)
    move.command = pick.choice(["./tidy.sh", f"mv {old} {new}", f"mv {old} {new}"])         # which says what it does, or not
    return move


def by_tool(pick, root, turn, name):
    """What the agent does with its edit tools."""
    files = [path for path in _tree(root) if path != ".gitignore"]
    if files and pick.random() < 0.2:
        turn.delete(path := pick.choice(files), (root / path).unlink)
    else:
        turn.edit(pick.choice([*files, f"{name}.md", f"docs/{name}/a.md"]), name)


@pytest.mark.parametrize("killed", [False, True])
@pytest.mark.parametrize("since", [False, True])
def test_nothing_of_the_user_gets_lost_in_an_undo(tmp_path, since, killed):
    """since: the user has gone on working before it. killed: koda was, in the middle of the turn, and another one takes it back from what the edit tools had told the disk."""
    for seed in range(int(os.environ.get("UNDO_ORDERS", 40)) // 4):
        pick, root = random.Random(f"{since} {seed}" + " killed" * killed), tmp_path / str(seed)
        root.mkdir()
        _repo(root, {**FILES, ".gitignore": pick.choice(RULES)})
        time.sleep(0.02)
        before, turn = _tree(root), Turn(root)
        for n in range(pick.randint(1, 4)):
            if killed and pick.random() < 0.6:
                by_tool(pick, root, turn, f"turn {seed}-{n}")
            elif act := step(pick, root, f"turn {seed}-{n}"):
                turn.run(act, getattr(act, "command", "make"))
        if killed:
            turn.log = ToolLog.rescued(root, turn.before, ME, turn.log.id, turn.log.began)
        after, record = _tree(turn.end().root), turn.record()
        if since:
            time.sleep(0.1)
            for n in range(pick.randint(1, 3)):
                if act := step(pick, root, f"user {seed}-{n}"):
                    act()
        if not record:
            continue
        later = _tree(root)
        promised, left = turn.store.plan(record)
        restored = turn.store.undo(record)[0]
        now, where = _tree(root), f"since={since} killed={killed} seed={seed}"
        assert {path for _, path in promised} <= set(restored), where
        gone = Counter(later.values()).keys() - now.values()
        assert not gone & set(before.values()), where               # what was there before and until the undo
        assert not [data for data in gone if data.startswith(b"user")], where           # and what the user has written since
        names = {part.rstrip(")") for path in left for part in path.split(" (원래 ")}
        unlike = {path for path in before.keys() | now.keys() if before.get(path) != now.get(path)}
        assert since or not {path for path in unlike if not any(path == name or name.endswith("/") and path.startswith(name) for name in names)}, (where, left)
