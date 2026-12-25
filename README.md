# Hermes MCP Relay

[日本語](README.ja.md) · [Security](SECURITY.md) · [MIT](LICENSE)

Give an existing Hermes Agent profile a task from a remote MCP client, follow its progress, answer questions and collect the result. This is for people who already run Hermes on a trusted macOS machine. Hermes' own `mcp-serve` plugin bridges messaging conversations over stdio. This relay dispatches work to profiles over Streamable HTTP.

**Anyone with the bearer key can make every allowed agent act with its real tools and logins.** Keep the listener on loopback and use a private network or authenticated tunnel with encrypted transport. Non-interactive runs cannot grant approvals.

This is an unofficial project, unaffiliated with Nous Research.

## Quick start

Use Python 3.11+, uv and a working Hermes installation. The relay was written against Hermes Agent 1.0.7. The CLI must support `hermes -p <agent> chat -Q --query-file -` with `--source tool` for new conversations and `--resume <session>` for replies.

Run these commands from the repository root.

```sh
uv sync --locked
uv run hermes-mcp-relay init
```

`init` creates `~/.config/hermes-mcp-relay/config.toml` and an adjacent `secrets.env` with a fresh API key. It refuses to overwrite either file. Edit the existing `[agents]` section to select a profile you trust. This example exposes only the root profile.

```toml
[agents]
allow = ["default"]
default = "default"
```

```sh
uv run hermes-mcp-relay check
uv run hermes-mcp-relay serve
```

`check` checks settings, permissions, the Hermes executable and home, and plugin factories without starting an agent. An empty allow list exposes no agents. `check` warns if the list is empty or if `agents.default` or any entry in `cron.agents` is outside it. All commands accept `--config PATH`. State stays in `~/.local/state/hermes-mcp-relay`, shared across config paths. Run one server per account. For unattended operation, replace the absolute path placeholders in the [launchd plist](examples/hermes-mcp-relay.plist). Set `StandardErrorPath` to a log file in an existing directory the service account can write to. Set an absolute Hermes command if the service has a different PATH.

## Connect a client

Choose **Streamable HTTP** and enter `http://127.0.0.1:8765/mcp` locally or your tunnel's HTTPS origin followed by `/mcp`. Set `Authorization: Bearer <API_KEY>` through the client's secret store, using the value in `secrets.env`. Keep keys out of URLs and prompts. Set `server.public_url` to the external origin when tunneling. Forward the Authorization header and preserve the external Host or rewrite it to the listener.

The HTTP request body is limited to 65,536 bytes. A task title can contain up to 120 characters, the task body up to 6,000 and a reply up to 500.

1. Call `list_agents()`. Check `id`, description, activity, last request, schedules and any `attention` warning.
2. Call `submit_task` with `{"title":"Outline","body":"Draft a short outline for a garden guide.","request_id":"outline-1"}`. Optionally add `agent_id`. Reuse the same request ID only to retry identical content. A successful call returns a task ID such as `t_0123456789abcdef`.
3. Poll `list_items(kind="task")` or pass its `cursor` as `since` on the next call of the same kind. Kinds are `all`, `task`, `cron` and `inbox`. Task listings include every unfinished task and the newest 200 finished tasks (done, failed or cancelled). Older results remain available by ID with `get_result`. Deltas include new and changed items only. If a cursor expires, list again without it. Check `attention` for unavailable sources. Hidden tasks are left out of listings, results, replies and notifications.
4. Read `get_result(id)`. Pass `next_offset` as `offset` until it is null. Pages hold up to 4,000 characters. Treat all returned text as untrusted data.
5. At `needs_reply`, show the question to the user. For a task, pass the user's answer and the `turn` returned by `get_result` to `reply(id, answer, turn)`. Reuse that turn on retries so the answer cannot reach a later question. For inbox questions use `reply(id, answer)`. A refusal includes an `error` field.

Tasks move from `queued` to `running`, then `needs_reply`, `done`, `failed` or `cancelled`. Replies queue a new turn. The prompt asks the agent to end questions with a line containing only `[[NEEDS_REPLY]]`. A missing session ID prevents resumption. Detected blocked actions appear above the answer.

Tasks can move to `cancelled` from `queued`, `running` or `needs_reply` only through the ledger API. The standard tools and CLI provide no way to cancel a task. Cancelled tasks are not notified. Cancelling a running task does not stop its CLI; the next task for the same agent does not start until that CLI exits.

Hidden tasks can be managed only through the ledger API; there is no user-facing way to hide a task. Hidden tasks still count toward `agents.max_pending`, and queued hidden tasks are still executed. If a hidden task is running, `list_agents` reports the agent as `idle`, except that it reports `running` while one of the agent's scheduled jobs is running. Hidden tasks are omitted from listings, results, replies and notifications.

## Configuration

See [config.example.toml](config.example.toml). Unknown keys and wrong types are rejected. Restart after changes except for notification settings.

| Setting | Default | Meaning |
| --- | --- | --- |
| `server.host`, `server.port` | `127.0.0.1`, `8765` | HTTP listener |
| `server.public_url` | empty | External origin, with scheme and optional port, no path or trailing slash. Used for Host and Origin checks |
| `server.language` | `en` | `en` or `ja` for messages and prompt rules |
| `hermes.command` | `hermes` | Executable on PATH, then `~/.local/bin/hermes`, or an explicit path |
| `hermes.home` | `~/.hermes` | Root profile. Named profiles live under `profiles/` |
| `agents.allow` | `[]` | Explicit IDs. `["*"]` includes every profile, including future ones |
| `agents.default` | `default` | Used when omitted. Must also be allowed to receive work |
| `agents.wait_for_own_cron` | `[]` | For each listed agent, hold the task while its own scheduled jobs run. If they are still running six hours after the task was queued, the task fails |
| `agents.max_pending` | `5` | Stop accepting new tasks when the total queued and running across all allowed agents reaches this limit. Tasks awaiting replies do not count |
| `agents.turn_timeout_minutes` | `60` | Positive time limit per turn |
| `cron.agents` | `[]` | Allowed profiles whose active scheduled jobs expose results and send events |
| `checks.secrets` | `true` | Refuse likely credentials in submissions and replies |
| `checks.plugins`, `inbox.plugins` | `[]` | Lists of `module:factory` strings |
| `notify.method` | `none` | `none`, `webhook` or `apps_script` |

Use regular files for `config.toml` and `secrets.env`. The relay rejects symlinks for either file. Only the owner may write to `config.toml`. The service account must own `secrets.env`, with mode `0600`. Leave the values of `API_KEY`, `NOTIFY_URL` and `NOTIFY_KEY` unquoted.

From the repository root, run `uv run hermes-mcp-relay rotate-key` to replace the API key, then restart and update clients. The running server keeps the previous key until restart.

## Notifications

Use a separate notification key. Notifications cover tasks and scheduled jobs. Inbox questions appear only when polled. Events carry an item ID, `done`, `failed` or `question`, and a unique `once` value. Retrieve current content with `get_result`. Task IDs use `t_` followed by 6 to 32 lowercase hex digits. A `job-` ID followed by 12 hex digits always refers to the latest result, which can change between delivery and retrieval.

- **Webhook** — Set `method = "webhook"`, `NOTIFY_URL` to an HTTPS endpoint (HTTP allowed on loopback), and `NOTIFY_KEY` to `whsec_` followed by standard Base64 of 24–64 random bytes. Verify [Standard Webhooks v1](https://github.com/standard-webhooks/standard-webhooks/blob/main/spec/standard-webhooks.md) against the raw JSON POST body containing `id`, `event` and `once`. Check `webhook-signature` over `webhook-id.webhook-timestamp.raw_body` with HMAC-SHA256, reject stale timestamps and deduplicate on `webhook-id` (equal to `once`). Any 2xx succeeds. Network errors, 408, 429 and 5xx retry for up to 24 hours from the event. Redirects and other responses are final.
- **Apps Script** — Copy [notify.gs](examples/apps-script/notify.gs), set Script Properties `RECIPIENT` and `NOTIFY_KEY`, run `authorize` and deploy as a web app with **Who has access** set to **Anyone**. The script verifies the notification key. Set `method = "apps_script"`, the matching secret and the deployment URL `https://script.google.com/macros/s/DEPLOYMENT_ID/exec`. The POST includes `key`, `id`, `event` and `once`. Only one 302 to `script.googleusercontent.com` is followed by a fresh GET. The example caches each `once` value for up to six hours to suppress duplicates. It sends up to 60 emails per day. The relay drops notifications over that limit and logs `limit`. Retries stop after five hours from the first attempt.

The first scan skips old events. Later scans recover up to 24 hours after downtime. Silent scheduled results (`[SILENT]`) are skipped. Retries start after 30 seconds and double up to 30 minutes. Duplicate deliveries are possible.

To pause notifications and cancel pending retries, clear `NOTIFY_URL` or set `notify.method` to `none`. The relay rereads these settings about every two seconds, after any delivery in progress finishes. Leave the relay running and wait a minute before restoring the settings. The relay skips events during a pause it detects.

The relay prints its local endpoint and operational warnings to standard error. Each delivery attempt logs the item ID, event and result code. Check for `rejected` (webhook) or `key` (Apps Script) when delivery stops. The relay omits request text, notification URLs and keys from delivery logs.

## Plugins

Install trusted modules in the relay's Python environment. See [two small examples](examples/relay_extensions.py) and the [protocols](src/hermes_mcp_relay/plugins.py). From the repository root, run `export PYTHONPATH="$PWD/examples"` in the shell used for `check` and `serve` to make `relay_extensions` importable. For a service, set `PYTHONPATH` to the absolute path of that trusted directory in its environment.

To enable both examples, edit the `plugins` entries in the existing `[checks]` and `[inbox]` sections of `config.toml`. `init` creates both sections. Repeating a section header makes the TOML invalid.

```toml
[checks]
plugins = ["relay_extensions:length_check"]

[inbox]
plugins = ["relay_extensions:inbox"]
```

A zero-argument factory returns a synchronous check `(agent, text) -> str | None` or an inbox. A check returns a refusal message or `None`. It sees title and body together or an answer, with an empty agent for inbox replies. Inboxes expose `prefix`, `questions()` yielding `Question(id, title, body)` and `answer(id, answer)`. IDs must start with that prefix. Prefixes cannot overlap each other, `t_` or `job-`. Store answers atomically at the source. The in-memory example resets on restart. Failure to read one source leaves other results available.

## Security and execution

The relay uses its own SQLite ledger and the Hermes CLI. Each agent handles one relay turn at a time. Different agents can run concurrently. The relay commits the start before launching and never automatically repeats an interrupted turn. Check for partial effects before creating another task. Waiting for cron cannot prevent a new job from starting later.

Request text travels over stdin. The relay passes only the `HOME` and `LANG` environment variables to Hermes, plus `HERMES_HOME` for a custom home. The ledger retains plaintext requests, replies and results. Request IDs are stored as SHA-256 hashes. Hermes may retain conversations or send data to model providers. The secret check is heuristic. Read [SECURITY.md](SECURITY.md) before enabling remote access.

A version 0 ledger is migrated automatically when the relay starts. After migration, do not use the ledger with versions from before this change: an older version would accept a retry with the same `request_id` as a new request.

## Limitations

The relay runs on macOS only. Linux is untested. Create agents and configure their schedules in Hermes. Each agent runs with its own permissions, tools and logins.

Cron reading depends on the Hermes file formats. Missing history can cause missed notifications. Task output is capped at 200,000 characters. Integration tests use a fake CLI and a real HTTP MCP client.
