# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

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

[Unreleased]: https://github.com/talos-browser/talosbrowser/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/talos-browser/talosbrowser/releases/tag/v0.2.0
