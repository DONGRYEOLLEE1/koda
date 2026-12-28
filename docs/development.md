# Development

**English** · [한국어](development.ko.md) · back to the [README](../README.md)

```sh
git clone https://github.com/DONGRYEOLLEE1/koda && cd koda
uv sync --extra tui --extra visual --extra claude            # without the extras a few tests fail, and those of the TUI, the renders and Claude skip
.venv/bin/python -m playwright install chromium               # render tests (tests/test_screen_render.py) skip without it
uv run python -m pytest --ignore=tests/test_live_llm.py -q   # python -m: `uv run pytest` may not find the script
```

- The CI workflow runs the fast ones of these tests on `ubuntu-latest` with Python 3.14 (from `.python-version`) for pushes to `main` and for pull requests. Those in `tests/slow.txt` and the page renders run only on your machine, so run the command above before a merge. `tests/test_live_llm.py` calls a real endpoint and is excluded.
- `uv tool install --python 3.13 -e ".[tui]" --force` makes the `koda` on your PATH run your working tree.

Changing what the agent does or adding a tool: [architecture.md → Components](architecture.md#components) (the **Prompts** item). Running the benchmark suite: [benchmarks/README.md → Reproduce](../benchmarks/README.md#reproduce). Test isolation from shell variables, a local Langfuse stack and troubleshooting: [onboarding.md §11](onboarding.md#11-개발-환경) (Korean).
