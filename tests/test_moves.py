"""What no snapshot holds and a turn has moved: found by its number, and taken back whatever else was moved with it."""
from __future__ import annotations

import os
import subprocess
import time

import pytest
from test_checkpoint import NOT_KEPT, Turn, _folders, _repo, _tree

from koda.moves import Move, take_back


def moving(root, *moves):
    """What a command does: (from, to) for each."""
    def act():
        for old, new in moves:
            (root / new).parent.mkdir(parents=True, exist_ok=True)
            os.replace(root / old, root / new)
    return act


def as_bytes(files):
    return {name: data.encode() for name, data in files.items()}


@pytest.fixture
def project(tmp_path):
    """project(rules, files) -> a repository in which these files are ignored by these rules."""
    def make(rules, files):
        _repo(tmp_path, {"app.py": "1\n", ".gitignore": rules, **files})
        time.sleep(0.05)
        return tmp_path
    return make


@pytest.mark.parametrize("moves", [
    [("uploads", "public/images"), ("public/images/1.jpg", "public/images/front.jpg"), ("public/images/2.jpg", "public/images/back.jpg")],          # with new names for the files
    [("uploads", "public/images"), ("public/images/1.jpg", "public/images/old/1.jpg"), ("public/images/2.jpg", "public/2.jpg")],            # sorted into another folder, taken out
    [("dist", "docs"), ("uploads", "docs/images")], [("dist", "docs"), ("uploads/1.jpg", "docs/1.jpg")],            # one comes into the other
    [("dist", "docs"), ("docs/logo.png", "assets/logo.png")], [("dist", "docs"), ("docs/logo.png", "docs/index.html.bak"), ("docs/index.html", "docs/logo.png")],
    [("uploads/1.jpg", "uploads/x"), ("uploads/2.jpg", "uploads/1.jpg"), ("uploads/x", "uploads/2.jpg")],           # two change places
    [("dist", "x"), ("uploads", "dist"), ("x", "uploads")],
    [("uploads", "old"), ("dist", "uploads")], [(".env", ".env.old"), (".env.prod", ".env")],       # one after the other
    [("uploads/1.jpg", "static/logo.png")],         # over a file of the project
])
def test_every_file_finds_its_place_again(project, moves):
    root = project("/uploads/\n/dist/\n.env*\n", files := {"uploads/1.jpg": "one", "uploads/2.jpg": "two", "dist/index.html": "page", "dist/logo.png": "logo", ".env": "KEY=dev", ".env.prod": "KEY=prod", "static/logo.png": "mine"})
    turn = Turn(root).run(moving(root, *moves)).end()
    record = turn.record()
    promised, left = turn.store.plan(record)
    restored = turn.store.undo(record)[0]
    assert _tree(root) == as_bytes({"app.py": "1\n", ".gitignore": "/uploads/\n/dist/\n.env*\n", **files})
    assert left == [] and {path for _, path in promised} <= set(restored) and not [name for name in _folders(root) if "koda" in name]


def test_a_build_put_over_the_page_of_the_project_goes_back_and_the_page_too(project):
    root = project("/dist/\n", files := {"docs/index.html": "page that nobody has committed", "docs/CNAME": "x", "dist/index.html": "build", "dist/app.js": "js"})
    turn = Turn(root).run(lambda: subprocess.run("rm -r docs && mv dist docs", shell=True, cwd=root, check=True)).end()
    assert turn.told == ["D docs/CNAME", "M docs/index.html", "R dist/ → docs/ (이름만 바뀜)"]
    assert turn.undo()[1] == [] and _tree(root) == as_bytes({"app.py": "1\n", ".gitignore": "/dist/\n", **files})


@pytest.mark.parametrize("old, new, rules", [(".env.prod", ".env", ".env*\n"), ("data_new/u.json", "data/u.json", "/data*/\n"), ("data_new", "data", "/data*/\n")])
def test_what_has_replaced_something_nobody_can_bring_back_stays(project, old, new, rules):
    root = project(rules, {".env": "KEY=dev", ".env.prod": "KEY=prod", "data/u.json": "old", "data_new/u.json": "new"})
    turn = Turn(root).run(lambda: subprocess.run(f"rm -r {new} && mv {old} {new}", shell=True, cwd=root, check=True)).edit("app.py", "2\n").end()
    slash = "/" * (root / new).is_dir()
    assert f"M {new}{slash}{NOT_KEPT}" in turn.told and any(line.startswith("R ") for line in turn.told)
    assert turn.undo()[:2] == (["app.py"], [f"{new}{slash} (원래 {old}{slash})"]) and _tree(root)[new + "/u.json" * bool(slash)] in (b"KEY=prod", b"new")


def test_what_the_turn_has_done_in_an_ignored_folder_is_named(project):
    root = project("/data/\n/dist/\n/storage/\n", {"data/a.csv": "1", "data/b.csv": "2", "data/c.csv": "3", **{f"dist/{i}.js": "old" for i in range(9)}})

    def work():
        (root / "data/a.csv").write_text("changed")
        (root / "data/b.csv").unlink()
        for i in range(9):
            (root / f"dist/{i}.js").unlink()
            (root / f"dist/{i}.new.js").write_text("new")
    turn = Turn(root).run(work).edit("app.py", "2\n").end()
    assert turn.told == ["M app.py"] and turn.undo()[:2] == (["app.py"], ["data/a.csv", "data/b.csv", "dist/"])         # a build is no news for the verifier
    turn = Turn(root).run(lambda: subprocess.run("mv data storage && rm storage/c.csv", shell=True, cwd=root, check=True)).end()
    assert turn.told == ["R data/ → storage/ (이름만 바뀜)", f"D data/c.csv{NOT_KEPT}"] and turn.undo()[:2] == (["data/"], ["data/c.csv"])


def test_the_folder_of_koda_is_no_news(project):
    root = project("/out/\n", {"b.py": "1\n"})
    turn = Turn(root).writes({".koda/renders/index.png": "png", "node_modules/x/i.js": "1", "out/a.js": "1", "b.py": "2\n"}).end()
    assert turn.undo()[:2] == (["b.py"], ["out/"])


def test_a_file_the_user_has_worked_on_since_stays_where_it_is(project):
    root = project("/notes/\n", {"notes/plan.md": "plan"})
    turn = Turn(root).run(moving(root, ("notes/plan.md", "docs/plan.md"))).end()
    record = turn.record()
    (root / "docs/plan.md").write_text("plan, and three days of work")
    assert turn.store.plan(record) == ([], ["docs/plan.md (원래 notes/plan.md)"]) and turn.store.undo(record)[0] == [] and (root / "docs/plan.md").exists()


def test_what_a_turn_makes_in_a_moved_folder_is_told(project):
    root = project("/data/\n.env\n", {"data/a.csv": "1", "data/conf/.env": "KEY=1"})
    turn = Turn(root).run(lambda: subprocess.run("mv data storage && echo K > storage/.env && echo PORT=1 >> storage/conf/.env", shell=True, cwd=root, check=True)).end()
    assert turn.told == ["R data/ → storage/ (이름만 바뀜)", f"A storage/.env{NOT_KEPT}", f"M storage/conf/.env{NOT_KEPT}"]
    assert turn.undo()[:2] == (["data/"], ["data/.env", "data/conf/.env"])


def test_a_folder_in_an_ignored_one_that_nobody_may_read_hides_only_itself(project):
    root = project("/data/\n", {"data/users.json": "mine", "data/pg/base": "db"})
    (root / "data/pg").chmod(0)
    try:
        turn = Turn(root).run(moving(root, ("data/users.json", "users.json"))).end()
        assert turn.undo()[0] == ["data/users.json"] and (root / "data/users.json").exists()
    finally:
        (root / "data/pg").chmod(0o755)


def test_a_place_behind_a_link_of_the_user_is_not_written_to(tmp_path):
    for name in ("elsewhere", "ws/new"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "ws/new/a.jpg").write_text("mine")
    (tmp_path / "ws/old").symlink_to(tmp_path / "elsewhere")
    move = Move("new/a.jpg", "old/a.jpg")
    assert take_back(tmp_path / "ws", [move]) == ([], {move: "new/a.jpg"}) and (tmp_path / "ws/new/a.jpg").exists() and not list((tmp_path / "elsewhere").iterdir())


def test_a_new_name_stays_when_somebody_has_taken_the_old_one(tmp_path):
    _repo(tmp_path, {"app.py": "app\n" * 9, "b.py": "1\n"})
    turn = Turn(tmp_path).run(moving(tmp_path, ("app.py", "src/app.py"))).edit("b.py", "2\n").end()
    record = turn.record()
    (tmp_path / "app.py").write_text("mine")
    assert turn.store.undo(record)[:2] == (["b.py"], ["app.py", "src/app.py"]) and _tree(tmp_path) == as_bytes({"app.py": "mine", "b.py": "1\n", "src/app.py": "app\n" * 9})
