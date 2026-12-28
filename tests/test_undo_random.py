"""Random turns in and around folders that git ignores, then an undo. UNDO_ORDERS=2000 runs that many."""
from __future__ import annotations

import os
import random
import shutil
import time
from pathlib import Path

import pytest
from test_checkpoint import Turn, _repo, _tree, _write

FILES = {
    "app.py": "app\n",
    "docs/index.html": "page\n",
    "docs/x.md": "x\n",
    "public/logo.png": "logo",
    "conf/app.py": "conf\n",
    "conf/.env": "KEY=conf",
    "conf/data/d.json": "data",
    "uploads/a.jpg": "photo a",
    "uploads/b.jpg": "photo b",
    "uploads/sub/c.jpg": "photo c",
    "dist/index.html": "build\n",
    "dist/img/logo.png": "built logo",
    "dist/.env": "KEY=dist",
    ".env": "KEY=root",
    "app.local.json": "{}",
}
RULES = ["/uploads/\n/dist/\n.env\n/conf/data/\n*.local.json\n", "uploads/\ndist/\n.env\ndata/\n"]


def step(pick, root, name):
    """Something that people and commands do, or None when it cannot be done here."""
    files = [path for path in _tree(root) if path != ".gitignore"]
    folders = sorted({str(parent) for path in files for parent in (root / path).relative_to(root).parents} - {"."})
    kind = pick.choices(["folder", "file", "over", "copy", "case", "new", "write", "mode", "delete"], [4, 4, 1.5, 1, 1, 1.5, 1.5, 0.5, 0.5])[0]
    if kind == "folder" and folders:
        old, new = pick.choice(folders), pick.choice(["pics", "site", "public/pics", "docs/pics", "uploads", "dist", "data"])
    elif kind in ("file", "over", "copy", "case") and files:
        old, new = pick.choice(files), pick.choice(files)
        if kind == "file":
            new = pick.choice(["", *(folder + "/" for folder in folders)]) + pick.choice([old.rpartition("/")[2], f"{name}.txt"])
        elif kind == "case":
            new = old.swapcase()
    elif kind == "new":
        return lambda: _write(root, {pick.choice(["", *(folder + "/" for folder in folders)]) + f"{name}.txt": name})
    elif kind == "write" and files:
        return lambda: _write(root, {pick.choice(files): name})
    elif kind == "mode" and files:
        return lambda: (root / pick.choice(files)).chmod(0o755)
    elif files:
        return (root / pick.choice(files)).unlink
    if old == new or new.startswith(old + "/") or kind in ("folder", "file") and os.path.lexists(root / new):
        return None

    def move():
        (root / new).parent.mkdir(parents=True, exist_ok=True)
        (shutil.copy2 if kind == "copy" else os.replace)(root / old, root / new)        # which keeps the time of the file
    return move


def by_tool(pick, root, turn, name):
    """What the agent does with its edit tools."""
    files = [path for path in _tree(root) if path != ".gitignore"]
    if files and pick.random() < 0.2:
        turn.delete(pick.choice(files))
    else:
        turn.edit(pick.choice([*files, f"{name}.md", f"docs/{name}/a.md"]), name)


@pytest.mark.parametrize("others", [False, True])
@pytest.mark.parametrize("since", [False, True])
def test_nothing_of_the_user_gets_lost_in_an_undo(tmp_path, since, others):
    """since: the user has gone on working before it. others: they have agreed to take back what commands have changed as well."""
    for seed in range(int(os.environ.get("UNDO_ORDERS", 40)) // 4):
        pick, root = random.Random(f"{since} {others} {seed}"), tmp_path / str(seed)
        root.mkdir()
        _repo(root, {**FILES, ".gitignore": pick.choice(RULES)})
        time.sleep(0.02)
        before, turn = _tree(root), Turn(root)
        for n in range(pick.randint(1, 4)):
            if pick.random() < 0.4:
                by_tool(pick, root, turn, f"tool {seed}-{n}")
            elif act := step(pick, root, f"turn {seed}-{n}"):
                act()
        if not (record := turn.end().record()):
            continue
        if since:
            time.sleep(0.02)
            for n in range(pick.randint(1, 3)):
                if act := step(pick, root, f"user {seed}-{n}"):
                    act()
        later, plan = _tree(root), turn.store.plan(record)
        restored, left, aside = turn.store.undo(record, others)
        now, where = _tree(root), f"since={since} others={others} seed={seed}"
        assert {c.path for c in plan.own + plan.others * others} == {c.path for c in restored}, where
        replaced = {data for path, data in (_tree(Path(aside)) if aside else {}).items() if path in before and now.get(path) == before[path]}
        gone = {*later.values()} - {*now.values()}
        assert not gone & {*before.values()} - replaced, where          # nothing older than the turn leaves the project, but to give a file its place back
        not_agreed = (b"user", b"turn")[:2 - others]            # what the user has written since, and what commands have, when nobody has agreed to that
        assert not [data for data in gone if data.startswith(not_agreed)], where
        if since or not others:
            continue
        within = lambda path, names: any(path == name or name.endswith("/") and path.startswith(name) for name in names if name)
        named, left_out = [*left, *left.values()], turn.store._about(turn.before)["left_out"]
        for path, data in before.items():
            places = [place for place, there in now.items() if there == data]
            if path in places or any(within(place, named) for place in (path, *places)):
                continue
            assert all(within(place, left_out) for place in (path, *places)), (where, path, left)           # nobody looks at these
