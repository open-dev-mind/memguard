# Contributing to MemGuard

Thank you for your interest in contributing to MemGuard!

## Development Setup

```bash
git clone https://github.com/open-dev-mind/memguard.git
cd memguard
pip install -e ".[dev]"
```

Run the linter and full offline test suite before opening a pull request:

```bash
python -m ruff check .
python -m pytest -q
```

All unit tests run **100% offline with zero external API keys**. Any network call in `memguard` must route through `_http_post_json` (or the equivalent mocked seam) so tests never perform live HTTP requests.

## Code Conventions

- **Python 3.10+ compatibility:** Do not unconditionally import modules added in Python 3.11+ (e.g., `tomllib`). CI tests both Python 3.10 and 3.14 on Ubuntu and Windows.
- **Formatting & lint:** Keep line lengths `<= 100` characters, include type hints on public functions, and pass `ruff check .` cleanly.
- **Fail-open hooks:** Hook handlers (`memguard/hooks.py`) must fail open on unexpected errors so a MemGuard issue never blocks a developer's CLI session.
- **Tests required:** Every bug fix or new feature should include focused tests under `tests/`.
- **Public repo hygiene:** Never commit `.env` files, personal local paths, tokens, or `.memguard/memory.db*`.

## Submitting Changes

1. Fork the repository and create a topic branch from `main`.
2. Make your changes and verify `python -m ruff check .` and `python -m pytest -q`.
3. Open a pull request describing what changed, why, and how it was verified.
