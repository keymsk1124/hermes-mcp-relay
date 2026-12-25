# Security

## Trust boundary

Anyone holding the API key can act through every allowed agent and read the exposed tasks, schedules, results and inboxes. There is no per-client authorization. Tools, sessions, logins, memory and working-directory instructions belong to the selected Hermes profile. Approvals are unavailable in non-interactive mode. Give the relay a dedicated account and narrowly scoped agents where possible.

Keep the listener on loopback. Use an encrypted private network or authenticated tunnel, restrict ingress and set the exact external origin. Preserve the bearer header. Disable request and header logging in intermediaries. Never put credentials in prompts, URLs, example files or issue reports. The built-in text check matches common patterns and cannot detect every secret. Treat model output, scheduled results and inbox questions as untrusted input.

## Local storage

Protect the configuration directory and its parent directories against writes by other users. Use regular files for `config.toml` and `secrets.env`. Allow only the owner to write to `config.toml`. Keep `secrets.env` at mode `0600` and the state directory at `0700`. Plugin data directories under `<state>/plugins/` are created with mode `0700`. If `log.file` is set, protect the log file and its rotated backups; the relay writes item IDs, events, result codes, plugin names, profile names and exception types there, not request text, arguments, credentials or secret values. Use a different secret for notification delivery. The ledger contains plaintext tasks, replies and results. Request IDs are stored as SHA-256 hashes. A version 0 ledger is migrated automatically on startup; the migration overwrites the old table's pages, but fragments of old plaintext request IDs can remain in unused parts of pages that earlier versions reused (for example `cursors` pages). After migration, do not use the ledger with versions from before this change; they would accept retries as new requests. Protect backups and plan retention accordingly. Hermes, its tools and model providers have their own data handling.

Plugins run in the relay process as the service account, including during `check`, `serve`, schema setup, startup, shutdown and worker threads. They are not isolated. Plugin code can use the ledger and profile APIs and can read the secrets declared for that plugin in `secrets.env`. Declaring or requesting `API_KEY` as a plugin secret is rejected. Declared plugin secrets are read from `secrets.env` on every `ctx.secret()` call, so replacing a value takes effect without restart and takes effect for subsequent calls immediately; a declared secret missing from `secrets.env` reads as an empty string, and `check` warns with the secret name only. Plugin schema changes are restricted to objects in that plugin's own prefix, must target tables in that prefix, and cannot use transactions, `commit()`, `executescript()` or pragmas that set a value. These checks catch mistakes. They do not stop plugin code from changing rows in the relay's own tables. Inspect plugins before installation and run only trusted modules.

If the API key leaks, block access immediately. From the repository root, run `uv run hermes-mcp-relay rotate-key`. Restart the service and replace the key in authorized clients. Rotate exposed notification and agent credentials separately. Inspect the ledger and external systems for side effects before resubmitting interrupted tasks.

## Reporting

Use the repository's private vulnerability reporting channel if enabled. Otherwise ask the maintainer for a private channel without posting sensitive details. Include the version, platform, expected behavior and a minimal reproduction with synthetic data.
