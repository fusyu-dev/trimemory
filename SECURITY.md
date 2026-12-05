# Security Policy

## Local-First Security Model

TriMemory is designed strictly for local, single-user macOS machines:

- **Loopback-only Web UI**: `trimemory ui` binds strictly to `127.0.0.1` (default port `18930`) and enforces `Host` allowlisting (`127.0.0.1:<port>` / `localhost:<port>`), same-origin `Origin` checks, `X-Content-Type-Options: nosniff`, and a strict Content Security Policy. Do not expose the Web UI port to untrusted networks.
- **Credentials**: Prefer environment variables (e.g. `OPENAI_API_KEY`) over storing `api_key` in `~/.trimemory/config.json`. When `config.json` is written by TriMemory, permissions are restricted to `0600`.
- **Privacy & Opt-Out**: Conversations containing `#nomem` (outside code blocks/inline code) or marked via `trimemory ignore` are excluded before ingestion and re-checked prior to Stage-1 writes and Stage-2 publication.
- **Secret Redaction**: Common token/secret patterns (e.g. `sk-*`, `api_key=...`, `token=...`) are redacted before prompts are sent to LLM providers.

## Reporting a Vulnerability

If you discover a security issue, please report it privately via GitHub Security Advisories on the repository rather than opening a public issue.
