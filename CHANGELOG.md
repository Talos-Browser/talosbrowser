# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.2] - 2026-12-26

### Fixed

- **MCP:** clients that install from the official MCP registry run `uvx ... talosbrowser mcp`, but the package had no program with its own
  name, so the server never started. The package now installs `talosbrowser` as well: the same command line as `talos`, which does not change.

## [0.2.1] - 2026-12-02

### Fixed

- **CLI:** a bad recipe, a missing file, a broken zip or a navigation error prints one line (`talos: error: ...`) instead
  of a traceback; `Ctrl+C` exits with 130; `TALOS_DEBUG=1` brings the traceback back. New: `talos --version` and
  `python -m talos`.
- **`read()`:** `ftp://...` and `http://` without a host are rejected up front (no browser launched); Chromium errors
  come as one line in Spanish with the cause (DNS, refused, redirect loop, timeout...) and without Playwright's call log;
  `timeout=` now also bounds the browser fallback (it only bounded the HTTP attempt).
- **Recipes:** an unknown top-level key (`stepz` for `steps`) raises `RecipeWarning` with the closest name; a JSON that
  is not an object gives a clear `RecipeError`.
- **`read()`:** `ReadResult.empty` now means "no useful content" per content type: a JSON response is empty only if its value is null, "", [] or {} (short data such as `{"a":1}` was wrongly empty), plain text only if it has no letters or digits, HTML and PDF as before.
- The urllib3 `SOCKS support ... PySocks` warning no longer appears on the first `read()`.
- **`read()`:** with the extras `read` or `fast` missing it now returns `ok=false` with the exact `pip install` command instead of a silent empty result; a missing Chromium (`playwright install chromium`) or missing `libatomic1` on Linux is explained in one line instead of Playwright's raw dump.
- **`read()`:** a `timeout` below one millisecond no longer removes the navigation deadline (Playwright treats 0 as infinite); it is clamped to 1 ms, and a negative or NaN `timeout` returns `ok=false` with a clear message.
- **Config:** `Config()` without a display on Linux falls back to `Headless.NEW`; the detector extra no longer requires `onnxruntime` on Python 3.15.

### Changed

- **README (English and Spanish):** installation now says `pip install "talosbrowser[fast,read]"` from PyPI and
  `pip install legereocr` for scanned PDFs (both are published), and notes that the first `playwright install chromium`
  downloads about 743 MB (about 1 minute). Linux needs `libatomic1` before `playwright install --with-deps`; MCP client
  configuration block and the `mcp-name` line for the official MCP registry added.
- **Docs:** `TALOS_DEBUG` is listed among the configurable settings.

## [0.2.0] - 2026-11-28

First public release.

### Added

- **Recipes:** JSON files that describe the steps of a query, run by a deterministic runtime without an LLM. Built by
  hand (`talos record`) or with an LLM agent (`talos explore`); self-repair when the site changes; HTTP-only paths
  learned from a browser run.
- **Reading pages:** `Talos().read(url)` returns clean Markdown, over HTTP first and Chromium only when the page needs it
  (`read` and `fast` extras). PDF text extraction (`pdf` extra).
- **Browser and HTTP session** shared through `TalosSession` and `LiveSession`, with cookies kept with their scope and
  federated renewal.
- **Persistent profiles** per account with a lock, a single sign-in even when several threads or processes ask, and
  optional encryption at rest (`seal_profile`). Several accounts in Docker.
- **Captchas:** text captcha detection and a solver ladder (classic OCR, vision model, a person), and human handoff
  through the account's own browser. Optional object detector for image grids (`detector` extra).
- **Extraction ladder** with optional LLM models through OpenAI-compatible endpoints (`vision` extra) or Anthropic
  (`anthropic` extra).
- **Verifiable evidence:** sha256 of each query, signed chain, RFC 3161 timestamps (`tsa` extra), WARC capture
  (`warc` extra) and `talos verify-evidence`.
- **Opt-in browser fingerprint and behaviour features** (`Config.stealth()`, `spoof_fingerprint`, `humanize`, Chrome-like
  TLS fingerprint with `curl_cffi`), all off by default and meant for sites where you have permission. See "Responsible
  use" in the README.
- **MCP server** over stdio (`talos mcp`, `mcp` extra), read-only by default and with an SSRF guard.
- **Downloads** (`download`, `page_download`) with a size cap, content sniffing, atomic writes and an SSRF guard;
  `headers=` and `user_agent=` for the request. On patchright pages a download goes over HTTP with the context
  cookies, so large files do not overload the browser.
- **`HostGate`:** a stop shared by every thread (and, with `shared_file`, every process) that goes to a group of
  hosts after a server brake (403/429/503). `report_detail()`, `pending`, `flush()`, `close()` and
  `with HostGate(...)`; when another program holds the shared file, a background thread publishes the notice as
  soon as it is free (`publish_retry_s`, `background_publish_s`).
- **Batch resilience:** per-item watchdog that kills the browser process tree (`batch` extra); OpenTelemetry spans
  (`otel` extra).
- **Command line** (`talos`) with `inspect`, `draft`, `run`, `record`, `explore`, `login`, `export-profile`,
  `import-profile`, `verify-evidence`, `provenance-key` and `mcp`, among others.
- Reference of every option in `docs/opciones.md`.

[Unreleased]: https://github.com/talos-browser/talosbrowser/compare/v0.2.2...HEAD
[0.2.2]: https://github.com/talos-browser/talosbrowser/releases/tag/v0.2.2
[0.2.1]: https://github.com/talos-browser/talosbrowser/releases/tag/v0.2.1
[0.2.0]: https://github.com/talos-browser/talosbrowser/releases/tag/v0.2.0
