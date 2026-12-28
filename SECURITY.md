# Security Policy

## Credential Storage & Isolation

- **No secrets in git or IDE settings:** The Antigravity IDE extension stores `TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_IDS`, `FORUM_CHAT_ID`, and `HOOK_SERVER_TOKEN` exclusively in `VS Code SecretStorage` (backed by **macOS Keychain**). Nothing sensitive is written to `settings.json`, `workspaceState`, or the extension install directory.
- **Environment-only injection:** Secrets are passed to the managed `bot.py` child process solely via environment variables — never on the command line (`argv`). When launched by the extension, `AG_TG_SKIP_DOTENV=1` prevents stale `.env` files from overriding Keychain values.
- **Log & error redaction:** Both the TypeScript extension host and the Python bridge install secret scrubbers that redact known token values, Telegram bot token patterns, and GitHub token patterns before emitting output to logs or UI messages.
- **Multi-window IPC hardening:** Cross-window coordination uses a per-user Unix domain socket inside a `0o700` directory, with `0o600` socket permissions and a constant-time-verified random IPC token stored in a `0o600` lock file.
- **Loopback-only hook server by default:** `HookServer` binds to `127.0.0.1` and refuses to listen on non-loopback hosts unless `HOOK_SERVER_TOKEN` is configured. Cross-site simple requests are rejected (`application/json` required).
- **Optional hook target file:** When lifecycle hooks are installed via the extension, only the loopback hook URL and optional `HOOK_SERVER_TOKEN` (never the Telegram bot token) are written to a `0o600` file inside the extension's `0o700` runtime directory.
- **Filesystem containment:** Folder browsing from Telegram is restricted to configured `PROJECTS_ROOTS` unless explicitly opted out via `allowUnrestrictedFs`. Media attachment sending validates containment and symlink resolution.
- **Strict webview CSP:** Settings and sidebar webviews enforce a nonce-based Content Security Policy (`default-src 'none'`), render all dynamic text with safe DOM APIs (no `innerHTML`), and never return raw saved tokens to the webview.

## Reporting a Vulnerability

If you discover a security issue, please open a private security advisory on GitHub or contact the maintainer listed in the repository profile instead of posting sensitive details or credentials in a public issue.
