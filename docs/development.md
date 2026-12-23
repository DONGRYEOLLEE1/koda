# Development

**English** · [한국어](development.ko.md) · back to the [README](../README.md)

```sh
git clone https://github.com/DONGRYEOLLEE1/koda && cd koda
uv sync --extra tui --extra visual                           # without the extras, TUI tests fail and render tests skip
.venv/bin/python -m playwright install chromium               # render tests (tests/test_screen_render.py) skip without it
uv run python -m pytest --ignore=tests/test_live_llm.py -q   # python -m: `uv run pytest` may not find the script
```

- On 2026-09-30 the suite had 404 tests, and all passed on Python 3.13.13 and 3.14.5 (macOS, pytest reported 34-38 s). It has about 1,090 now. The CI workflow runs the same command on `ubuntu-latest` with Python 3.14 (from `.python-version`) for pushes to `main` and for pull requests. `tests/test_live_llm.py` calls a real endpoint and is excluded.
- About 12.3k lines of Python in 65 modules (3.0k of them the TUI), 21 prompt files, 10.9k lines of tests.
- `uv tool install --python 3.13 -e ".[tui]" --force` makes the `koda` on your PATH run your working tree.

Adding an agent: [architecture.md → Components](architecture.md#components) (the **Prompts** item). Running the benchmark suite: [benchmarks/README.md → Reproduce](../benchmarks/README.md#reproduce). Test isolation from shell variables, a local Langfuse stack and troubleshooting: [onboarding.md §11](onboarding.md#11-개발-환경) (Korean).
