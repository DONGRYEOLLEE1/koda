"""A renamed test should not silently rejoin the short CI suite."""
import ast
from pathlib import Path


def test_slow_entries_still_name_tests():
    folder = Path(__file__).parent
    names = (folder / "slow.txt").read_text().split()
    assert len(set(names)) == len(names)
    # Some modules are skipped at import time when optional dependencies are absent.
    files = {name.split("::")[0] for name in names}
    defined = {
        f"{filename}::{node.name}"
        for filename in files
        for node in ast.parse((folder / filename).read_text()).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert not set(names) - defined
