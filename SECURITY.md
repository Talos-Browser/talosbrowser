# Security policy

Talos drives a real browser against third-party sites, keeps session profiles on disk and signs the evidence it
collects, so its own security matters. A report that breaks one of its guarantees is welcome: the SSRF guard in the
network layer and the MCP server, sealed profiles (`seal_profile`), the signed evidence chain, secrets handling, and
the handling of hostile pages, PDFs and downloads.

## Supported versions

| Version | Supported |
|---|---|
| 0.2.x | Yes |
| < 0.2 | No |

## Reporting a vulnerability

Please do **not** open a public issue for a security problem. Use either channel:

1. GitHub private reporting: on the repository, **Security → Report a vulnerability**.
2. Email, as a second route: <cristiancamilorobledo@gmail.com> (subject starting with `[Talos security]`).

Include the version (`pip show talosbrowser`), the platform and Python version, the steps or a minimal recipe that
reproduce it, and the impact you observed. Never include real credentials, cookies or personal data; use a local test
server or synthetic values.

## What to expect

- Acknowledgement within 7 days.
- A first assessment (accepted, needs more information, or not a vulnerability) within 14 days.
- A fix in a new 0.2.x release for confirmed issues, with credit in the changelog if you want it. Please give us a
  reasonable window before publishing details (coordinated disclosure).

## Out of scope

Using Talos against a site without permission, or the behaviour of a third-party site, is not a vulnerability in Talos.
See "Responsible use" in the [README](README.md).
