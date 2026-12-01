# Contributing to Talos

Thanks for your interest. Bug reports, fixes, new tests and documentation improvements are all welcome.

## Set up

Python 3.10 or newer.

```bash
git clone https://github.com/talos-browser/talosbrowser.git
cd talosbrowser
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate
pip install -e ".[all,dev]"
playwright install chromium        # on a bare Linux add --with-deps
```

`[all]` installs the common extras (`vision`, `anthropic`, `ocr`, `service`, `detector`, `fast`, `batch`, `read`,
`pdf`); `mcp`, `tsa`, `warc` and `otel` are separate extras, install them if your change touches them. The full list is
in `pyproject.toml`.

## Tests

```bash
pytest tests -q -p no:cacheprovider
```

Most tests use the doubles in `tests/_fakes.py`; a part of them opens a real Chromium and local servers, so the full
suite is long (about an hour). While working, run only the files for the code you touched, for example
`pytest tests/test_recipe.py tests/test_config_valores.py -q`, and run the full suite before opening a pull request.

Tests never use real accounts, credentials or personal data. Tests run against local servers started by the tests themselves (127.0.0.1). The one test that reaches a public practice site (quotes.toscrape.com) is skipped unless you set `TALOS_TEST_NETWORK=1` by hand.

## Conventions

- **Language.** Code, docstrings, logs and error messages are in Spanish. Entry-point files (README, this file,
  CHANGELOG, SECURITY, CODE_OF_CONDUCT, NOTICE, issue templates) are in English; the in-depth guides under `docs/`
  are in Spanish.
- **Off by default.** New behaviour that changes what Talos sends or does must be opt-in through `Config`, and
  `Config()` with no arguments must behave as before. Document the new option in `docs/opciones.md`.
- **Honesty.** A missing value is `None`, never invented; an unsolved captcha never counts as success.
- **Dependencies.** Only permissive licenses (Apache-2.0, MIT, BSD) or weak, per-file copyleft (MPL-2.0) used
  unmodified. No GPL or AGPL packages (for example PyMuPDF) and no LGPL code of our own; the LGPL components that
  third-party wheels already bundle (FFmpeg in opencv, Modest in selectolax) are listed in `NOTICE`. List every new dependency in `NOTICE`.
- **Static checks.** `ruff check talos` and `mypy talos` (configuration in `pyproject.toml`).
- **Commits.** `type: summary` (`feat:`, `fix:`, `docs:`, `test:`, `chore:`), small and focused.

## Pull requests

1. Open an issue first for anything larger than a small fix.
2. Add or adjust tests and keep the suite green.
3. Describe what changed and how you checked it (the pull request template helps).

By contributing you agree that your work is released under the project's license (Apache-2.0).

Security problems: do not use public issues; see [SECURITY.md](SECURITY.md).
