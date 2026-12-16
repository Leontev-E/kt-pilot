# Security Policy

## Reporting a Vulnerability

If you discover a security issue in KT Pilot (authentication bypass, secret leakage, unsafe SQL/HTML rendering, or unintended write execution), please open a private security advisory on GitHub or contact the repository maintainers before disclosing details publicly.

## Built-in Safeguards

- **Telegram InitData HMAC verification** (`app/access.py`) with dev mode disabled by default (`DEV_MODE=0`).
- **Role-Based Access Control (RBAC)**: `owner`, `lead`, `buyer`, `viewer`, and `pending` scopes strictly filter tracker campaigns, ad accounts, AI conversations, and actions.
- **Explicit Write Kill-Switch**: setting `write_enabled=0` blocks mutations across the tracker and ad platforms while keeping monitoring active.
- **Receipt-Backed Idempotency & Fencing**: ad launches, copies, and rule applications persist durable intent records before external writes.
- **Secret Redaction**: tokens, cookies, proxy passwords, and authorization headers are stripped from API responses, diagnostics, and error logs.
- **Reverse-Proxy Hardening**: production templates in `deploy/` return `403`/`404` for dotfiles, `.env*`, `.git/`, backups, and SQLite database files.
