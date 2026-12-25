# Security

## Trust boundary

Anyone holding the API key can act through every allowed agent and read the exposed tasks, schedules, results and inboxes. There is no per-client authorization. Tools, sessions, logins, memory and working-directory instructions belong to the selected Hermes profile. Approvals are unavailable in non-interactive mode. Give the relay a dedicated account and narrowly scoped agents where possible.

Keep the listener on loopback. Use an encrypted private network or authenticated tunnel, restrict ingress and set the exact external origin. Preserve the bearer header. Disable request and header logging in intermediaries. Never put credentials in prompts, URLs, example files or issue reports. The built-in text check matches common patterns and cannot detect every secret. Treat model output, scheduled results and inbox questions as untrusted input.

## Local storage

Protect the configuration directory and its parent directories against writes by other users. Use regular files for `config.toml` and `secrets.env`. Allow only the owner to write to `config.toml`. Keep `secrets.env` at mode `0600` and the state directory at `0700`. Use a different secret for notification delivery. The ledger contains plaintext tasks, replies and results. Request IDs are stored as SHA-256 hashes. A version 0 ledger is migrated automatically on startup; the migration overwrites the old table's pages, but fragments of old plaintext request IDs can remain in unused parts of pages that earlier versions reused (for example `cursors` pages). After migration, do not use the ledger with versions from before this change; they would accept retries as new requests. Protect backups and plan retention accordingly. Hermes, its tools and model providers have their own data handling. Plugins run as the service account, including when checking configuration. Inspect them before installation.

If the API key leaks, block access immediately. From the repository root, run `uv run hermes-mcp-relay rotate-key`. Restart the service and replace the key in authorized clients. Rotate exposed notification and agent credentials separately. Inspect the ledger and external systems for side effects before resubmitting interrupted tasks.

## Reporting

Use the repository's private vulnerability reporting channel if enabled. Otherwise ask the maintainer for a private channel without posting sensitive details. Include the version, platform, expected behavior and a minimal reproduction with synthetic data.
