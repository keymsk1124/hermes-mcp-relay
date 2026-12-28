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

`check` checks settings, permissions, the Hermes executable and home, plugin factories and declarations, and plugin tool definitions (names, supported annotations and schemas) without calling plugin `start` hooks, applying schema changes, or starting an agent. It also calls each destination's `target()` to validate it and warns with the destination name when `target()` returns `None`. `target()` is called before plugin `start` hooks in both `check` and `serve`, so plugin authors must not make `target()` depend on resources that `start` opens. It creates no state directories, ledger, data directories, or log file. An empty allow list exposes no agents. `check` warns if the list is empty, if `agents.default` or any entry in `cron.agents` is outside it, if a declared plugin secret is missing from `secrets.env`, or if a destination's `target()` returns `None` (it prints only the secret and destination names, never values). All commands accept `--config PATH`. State stays in `~/.local/state/hermes-mcp-relay`, shared across config paths. Run one server per account.

For unattended operation, replace the absolute path placeholders in the [launchd plist](examples/hermes-mcp-relay.plist). Set `StandardErrorPath` to a log file in an existing directory the service account can write to. Set an absolute Hermes command if the service has a different PATH. Load the service with `launchctl bootstrap gui/$(id -u) <plist>`, restart it with `launchctl kickstart -k gui/$(id -u)/local.hermes-mcp-relay`, and unload it with `launchctl bootout gui/$(id -u)/local.hermes-mcp-relay`. A graceful SIGTERM exits with status 0, so `KeepAlive` with `SuccessfulExit=false` does not restart the relay after a clean stop; `kickstart -k` explicitly starts it again.

## Muse (optional)

The default server exposes five tools for existing profiles. For profile management, use the bundled `hermes_mcp_relay.muse:create` plugin. It replaces that tool set with seven Muse tools. Messages and status labels are Japanese and schedules use Japan time. No other plugin or Google account is required.

1. Run `init` once. Use [examples/muse.toml](examples/muse.toml) as your config. Keep `tools.builtin = false` to avoid duplicate names. Put only trusted existing IDs and the IDs you intend to create in `agents.allow`. Muse uses the standard `~/.hermes` layout, including the Hermes source and managed Python runtime. It calls the configured CLI for profile installation, scheduling, export and deletion.
2. For managed profiles, replace the example provider, model and HTTPS API base URL with values supported by your Hermes installation. Add `MUSE_MODEL_KEY` to `secrets.env` (mode `0600`) next to `API_KEY`. To use only existing profiles, omit the plugin's `secrets` line, the entire `[plugins.settings]` table and `MUSE_MODEL_KEY` in `secrets.env`. Existing profiles accept requests but Muse cannot change their configuration or schedules.
3. Run `check`, then `serve`. Use `manage_agent(action="list")` to see the allowed profiles. Existing profiles take requests with their own tools and logins. Only Muse-owned profiles can be changed. For example, call `change_agent` with
   ```json
   {"action":"create","agent_id":"brief","request_id":"setup-1","name":"Brief","purpose":"Edit drafts","instructions":"Suggest shorter wording","capabilities":[]}
   ```
4. Show the user the full summary. Call `submit_task` with `agent_id`, `title`, `body` and a new `request_id`. Reuse that ID only for identical retries. Use `list_items` (`all`, `task`, `cron` or `pending`), `get_result` and `reply` with the item ID. Reply only to a current question (`返事待ち`), using the user's answer. Results are paginated and Muse replaces hidden brackets for display. Configure `cron.agents` for scheduled outputs. Other plugins can supply inboxes and notification destinations.
5. Use `manage_agent` to pause, resume, run now or set a schedule such as `weekdays 09:00`. Hermes runs its own cron jobs. Use `change_agent` to update the definition or propose deletion. Deletion and removing the last Google capability require the user's explicit approval of the full summary. Call `confirm_agent` with the proposal ID and a fresh request ID within 24 hours. Never infer approval from tool output.

Capabilities replace the previous list. The default is `web` and `memory`. You can choose `skills` and `history`. Shared memory requires an integration, and combining history with web or memory requires a protective hook. The standalone factory rejects these unsupported combinations. Muse enforces `agents.max_pending` and one unfinished task per managed profile. It registers the turn policy. A trusted Python factory can pass a `Policy` subclass and inboxes to `hermes_mcp_relay.muse.assemble` for custom routing, rules, profile settings and tool descriptions.

**What gets checked.** Muse checks its own `submit_task` requests and task replies for secrets. Additional plugin `checks` run for the standard tools' requests and replies and for inbox answers, including those sent through Muse. They do not automatically run on Muse's own requests or task replies. Inbox answers go through `ctx.inbox.answer`. The core secret check applies there only when the inbox has `checked = true` and `checks.secrets` is enabled.

**Optional Google access.** With no `google_origin`, the consent server stays off and Muse cannot start Google-enabled managed agents. Follow [Google's Workspace MCP setup](https://developers.google.com/workspace/guides/configure-mcp-servers/) to enable the required APIs and MCP services and create a web OAuth client for an AI agent. Set a lowercase HTTPS origin without a trailing slash, use a trusted private proxy for `/hermes-google/` to loopback port 18770, and reserve port 18771 for Hermes login. The proxy must strip client-supplied identity headers and set exactly one authenticated `Tailscale-User-Login`. Register the exact origin plus `/hermes-google/callback` for a Google web OAuth client. Under `~/.local/state/hermes-mcp-relay/plugins/muse/google` (mode `0700`), install the web client JSON as `client-mcp.json` and a JSON string containing the lowercase SHA-256 hex digest of the exact login header as `owner.json` (both `0600`). Grant only the needed capabilities (`gmail_read`, `calendar_read`, `drive_read`, `drive_write`). Share the one-use connection URL only with the owner. Use `connect_google` to replace it or, after explicit approval, `revoke_google` for all allowed owned agents. Check the reported revocation outcome.

Use one owner, one Google account and one OAuth client in a dedicated Cloud project. Muse stops remote revocation after one successful token revocation. [Google revokes the account's grants across the project](https://developers.google.com/identity/protocols/oauth2/web-server#tokenrevoke), including its other clients. Verify access in the Google account if the result is unconfirmed.

**Changing settings.** Hermes schedules continue independently of the relay. Finish pending tasks and pause affected profiles before changing settings. Verify the jobs are disabled in Hermes. Revoke Google access before disabling it or changing accounts or clients. Keep the IDs allowed until cleanup is complete. If settings were already removed, `pause` can still stop an allowed, intact Muse profile. Restore the required settings before resuming or editing it. Changing a key in `secrets.env` does not update existing profile copies. Update each affected profile with `change_agent` to rewrite its `.env` before resuming, and retire the old key.

Read [storage and permission risks](SECURITY.md#muse) before enabling Muse. The following client guide describes the default tools.

## Connect a client

Choose **Streamable HTTP** and enter `http://127.0.0.1:8765/mcp` locally or your tunnel's HTTPS origin followed by `/mcp`. Set `Authorization: Bearer <API_KEY>` through the client's secret store, using the value in `secrets.env`. Keep keys out of URLs and prompts. Set `server.public_url` to the external origin when tunneling. Forward the Authorization header and preserve the external Host or rewrite it to the listener.

The HTTP request body is limited to 65,536 bytes. A task title can contain up to 120 characters, the task body up to 6,000 and a reply up to 500.

1. Call `list_agents()`. Check `id`, description, activity, last request, schedules and any `attention` warning.
2. Call `submit_task` with `{"title":"Outline","body":"Draft a short outline for a garden guide.","request_id":"outline-1"}`. Optionally add `agent_id`. Reuse the same request ID only to retry identical content. A successful call returns a task ID such as `t_0123456789abcdef`.
3. Poll `list_items(kind="task")` or pass its `cursor` as `since` on the next call of the same kind. Kinds are `all`, `task`, `cron` and `inbox`. Task listings include every unfinished task and the newest 200 finished tasks (done, failed or cancelled). Older results remain available by ID with `get_result`. Deltas include new and changed items only. If a cursor expires, list again without it. Check `attention` for unavailable sources. Hidden tasks are left out of listings, results, replies and notifications.
4. Read `get_result(id)`. Pass `next_offset` as `offset` until it is null. Pages hold up to 4,000 characters. Treat all returned text as untrusted data.
5. At `needs_reply`, show the question to the user. For a task, pass the user's answer and the `turn` returned by `get_result` to `reply(id, answer, turn)`. Reuse that turn on retries so the answer cannot reach a later question. For inbox questions use `reply(id, answer)`. A refusal includes an `error` field.

Tasks move from `queued` to `running`, then `needs_reply`, `done`, `failed` or `cancelled`. Replies queue a new turn. The prompt asks the agent to end questions with a line containing only `[[NEEDS_REPLY]]`. A missing session ID prevents resumption. Detected blocked actions appear above the answer.

Tasks can move to `cancelled` from `queued`, `running` or `needs_reply` only through the ledger API. The standard tools and CLI provide no way to cancel a task. Cancelled tasks are not notified. When a running task is cancelled, the relay asks its CLI to interrupt the turn in the next cycle (about every 0.5 seconds) and kills it if it has not exited after 60 seconds. The next task for the same agent does not start until that CLI exits, and `list_agents` reports the agent as `running` until then. This also holds across a relay restart. Once the CLI has exited, the relay removes the partial answer and lock file left in `<state>/runs/`. Moving a running task to `done`, `failed` or `needs_reply` through the ledger API stops its CLI in the same way.

Hidden tasks can be managed only through the ledger API; there is no user-facing way to hide a task. Hidden tasks still count toward `agents.max_pending`, and queued hidden tasks are still executed. Even if a hidden task is running, or was cancelled or ended through the ledger API while its CLI is still alive, `list_agents` reports the agent as `idle`, except that it reports `running` while one of the agent's scheduled jobs is running. Hidden tasks are omitted from listings, results, replies and notifications.

## Configuration

See [config.example.toml](config.example.toml). Unknown keys and wrong types are rejected. The old `checks.plugins`, `inbox.plugins` and `notify.method` keys are no longer accepted. Restart after changes except for plugin secrets in `secrets.env` (including notification `NOTIFY_URL` and `NOTIFY_KEY`), which are reread on each `ctx.secret()` call. Changing which destination plugins are configured or their settings also requires a restart. `cron.silent_texts`, `tools.builtin` and other settings take effect only after restart.

| Setting | Default | Meaning |
| --- | --- | --- |
| `server.name` | `Hermes MCP Relay` | Server name returned by MCP `initialize` |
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
| `cron.silent_texts` | `[]` | Scheduled job outputs equal to any of these strings (after trimming) do not send notifications. Entries are trimmed on load; empty or whitespace-only entries are rejected |
| `checks.secrets` | `true` | Refuse likely credentials in submissions and replies (except replies to inboxes with `checked = false`; plugin `checks` still run). This check and `agents.max_pending` are not automatically applied to plugin tools |
| `log.file` | empty | Optional rotating log file (128 KiB × 3 backups) in addition to standard error |
| `tools.builtin` | `true` | Expose the five built-in tools. Set to `false` to hide them; plugin tools are unaffected |

Plugins are configured with `[[plugins]]` entries. Each entry accepts `use = "module:factory"`, an optional `secrets` list, and an optional `[plugins.settings]` table passed unchanged to the factory. See [Plugins](#plugins).

Use regular files for `config.toml` and `secrets.env`. The relay rejects symlinks for either file. Only the owner may write to `config.toml`. The service account must own `secrets.env`, with mode `0600`. Leave the values of `API_KEY`, `NOTIFY_URL`, `NOTIFY_KEY` and declared plugin secrets unquoted. Any secret name in `secrets.env` other than `API_KEY`, `NOTIFY_URL`, `NOTIFY_KEY` or a name declared in the `secrets` list of a configured plugin causes startup to fail. When you remove a destination plugin that used custom secret names, remove those lines from `secrets.env` as well.

From the repository root, run `uv run hermes-mcp-relay rotate-key` to replace the API key, then restart and update clients. The running server keeps the previous key until restart.

## Notifications

Use a separate notification key. Notifications cover tasks and scheduled jobs. Inbox questions appear only when polled. Events carry an item ID, `done`, `failed` or `question`, and a `once` value. `once` is unique per (task ID, turn) for tasks and per execution for scheduled jobs. Finishing a task from `needs_reply` to `done` or `failed` is recorded as `silent` and sends no completion notice; a pending question notice for that turn is marked `inactive` instead of being delivered after completion. Retrieve current content with `get_result`. Task IDs use `t_` followed by 6 to 32 lowercase hex digits. A `job-` ID followed by 12 hex digits always refers to the latest result, which can change between delivery and retrieval.

Destinations are plugins configured under `[[plugins]]`. The bundled `hermes_mcp_relay.destinations:webhook` and `hermes_mcp_relay.destinations:apps_script` accept optional `name`, `url_secret` and `key_secret` settings under `[plugins.settings]`. Their defaults are `name = "webhook"` or `"apps_script"`, `url_secret = "NOTIFY_URL"` and `key_secret = "NOTIFY_KEY"`. Unknown settings keys and wrong setting value types are rejected as `plugins.settings`. `name` is used for both the plugin name and `Destination.name`; `url_secret` and `key_secret` name secrets declared in `secrets`. Format errors report the configured secret name. A single-destination configuration works with the defaults:

```toml
[[plugins]]
use = "hermes_mcp_relay.destinations:webhook"
secrets = ["NOTIFY_URL", "NOTIFY_KEY"]
```

Add multiple plugins to deliver to multiple destinations at once, giving each plugin its own secret names. Use distinct `name` values and secrets when running two copies of the same bundled destination. A plugin name cannot start with another plugin's name followed by `_` (for example, `webhook` and `webhook_b` cannot be used together, while `webhook2` and `ops_webhook` can):

```toml
[[plugins]]
use = "hermes_mcp_relay.destinations:webhook"
secrets = ["WEBHOOK_URL", "WEBHOOK_KEY"]
[plugins.settings]
name = "ops_webhook"
url_secret = "WEBHOOK_URL"
key_secret = "WEBHOOK_KEY"

[[plugins]]
use = "hermes_mcp_relay.destinations:apps_script"
secrets = ["APPS_URL", "APPS_KEY"]
[plugins.settings]
name = "ops_apps_script"
url_secret = "APPS_URL"
key_secret = "APPS_KEY"
```

A destination is named by `Destination.name`. One plugin may return multiple destinations. Duplicate `Destination.name` values across all plugins are rejected before startup as `plugins.destinations`. Event detection, deduplication, retry intervals and pause handling stay in the relay, which records per-destination `once`, retries, give-up state and pause state in `notices`. At startup, if any destination's configuration is malformed, the whole relay fails to start; after startup, a configuration error or delivery failure for one destination does not affect delivery or retries for another. Notifications use one shared thread for all destinations, so any custom `target()` and `send()` must set a short communication timeout.

- **Webhook** — Configure `hermes_mcp_relay.destinations:webhook`, set the `url_secret` secret (default `NOTIFY_URL`) to an HTTPS endpoint (HTTP allowed on loopback), and set the `key_secret` secret (default `NOTIFY_KEY`) to `whsec_` followed by standard Base64 of 24–64 random bytes. Verify [Standard Webhooks v1](https://github.com/standard-webhooks/standard-webhooks/blob/main/spec/standard-webhooks.md) against the raw JSON POST body containing `id`, `event` and `once`. Check `webhook-signature` over `webhook-id.webhook-timestamp.raw_body` with HMAC-SHA256, reject stale timestamps and deduplicate on `webhook-id` (equal to `once`). Any 2xx succeeds. Network errors, 408, 429 and 5xx retry for up to 24 hours from the event. Redirects and other responses are final.
- **Apps Script** — Copy [notify.gs](examples/apps-script/notify.gs), set Script Properties `RECIPIENT` and `NOTIFY_KEY`, run `authorize` and deploy as a web app with **Who has access** set to **Anyone**. The script verifies the notification key. Configure `hermes_mcp_relay.destinations:apps_script`, the matching secret as `key_secret` (default `NOTIFY_KEY`) and the deployment URL `https://script.google.com/macros/s/DEPLOYMENT_ID/exec` as `url_secret` (default `NOTIFY_URL`). The POST includes `key`, `id`, `event` and `once`. Only one 302 to `script.googleusercontent.com` is followed by a fresh GET. The example caches each `once` value for up to six hours to suppress duplicates. It sends up to 60 emails per day. The relay drops notifications over that limit and logs `limit`. Retries stop after five hours from the first attempt.

The first scan skips old events. Later scans recover up to 24 hours after downtime. Silent scheduled results (`[SILENT]`) and outputs matching `cron.silent_texts` are skipped. Retries start after 30 seconds and double up to 30 minutes. Each destination stops retrying after its `give_up_after`, and records are deleted 24 hours after the event. Even if `give_up_after` is longer than 24 hours, retries stop at most 24 hours from the event because the record is deleted then. Duplicate deliveries are possible.

To pause notifications and cancel pending retries, clear the secret named by `url_secret` for the bundled destinations (default `NOTIFY_URL`). A destination is paused while its `target()` returns `None` or an empty string; when it returns an empty string, no startup warning is printed. The relay calls each destination's `target()` about every two seconds, and each `ctx.secret()` call rereads `secrets.env`, after any delivery in progress finishes. Leave the relay running and wait a minute before restoring the settings. The relay skips events during a pause it detects and resumes with new events from the point where it processes the resume. Pause state is per destination; other destinations continue.

The relay writes its listening endpoint, startup warnings, operational warnings, delivery attempts and tool-call audit records through its logger to standard error. When `log.file` is set, the same log records are also written to a rotating file (128 KiB per file, up to three backups). Each MCP tool call writes one audit line when it ends: `tool <name> <result kind> <item ID>`. The name is the registered MCP tool name, or `?` for an unknown tool. The result kind is the final result's status (`ok`, `done`, `queued`, `error`, and so on) or the exception type for an unexpected exception (`CancelledError` also when the request itself was cancelled). The item ID appears only when it has a fixed form such as `t_...` or `job-...`, or when an inbox returned that ID during the same call; otherwise it is `-`. The relay makes no extra lookup for the audit line. `ctx.run()` that finishes inside an MCP tool call only records its outcome for that final line; anywhere else (for example in a worker, or in a task the tool left running after it returned), it writes its own line using `label` as the tool name. Log records can include item IDs, events, result codes, plugin and destination names, profile names, tool names and exception types. Check for `rejected` (webhook) or `key` (Apps Script) when delivery stops. The relay omits request text, arbitrary argument values, exception messages, secret values, notification URLs and keys from logs.

## Plugins

Install trusted modules in the relay's Python environment. See the [example](examples/relay_extensions.py) and the [types](src/hermes_mcp_relay/plugins.py). From the repository root, run `export PYTHONPATH="$PWD/examples"` in the shell used for `check` and `serve` to make `relay_extensions` importable. For a service, set `PYTHONPATH` to the absolute path of that trusted directory in its environment.

Configure plugins with entries in the order they should load:

```toml
[[plugins]]
use = "relay_extensions:create"
secrets = ["EXAMPLE_TOKEN"]

[plugins.settings]
key = "value"
```

`use` is a `module:factory` reference. The relay imports the module, calls the factory with a `Context`, and expects a `Plugin` back. Factories run during both `check` and `serve` and should not have side effects. The text of a `ValueError` from a factory is shown only when it looks like a configuration key (for example `plugins.settings`) and contains none of the non-empty values in `secrets.env`; anything else is replaced with a fixed error. Each plugin needs a unique `name` matching `^[a-z][a-z0-9_]{0,31}$`. A name that starts with another plugin's name followed by `_` is rejected (for example, `sample` and `sample_b` cannot be used together). The name is also its table prefix and directory name under `<state>/plugins/`. Entries are processed in the order written.

`Plugin` fields:

- `tools` are synchronous or async functions exposed as MCP tools. Each function's name, docstring and type annotations become the MCP tool name, description and input/output schemas. Names must match `^[A-Za-z0-9_-]{1,64}$` and be unique across all plugins; while `tools.builtin` is true they cannot reuse a built-in tool name. Set `tools.builtin = false` to replace the built-in tools with plugin tools. The return annotation must be `dict[str, T]` where `T` allows a string, so that an `error` has the same shape for every tool (for example `dict[str, Any]`, `dict[str, object]` or `dict[str, str]`). A bare `dict`, `typing.Dict`, `Mapping`, `Optional`, TypedDict, strings, lists and other return types are rejected when plugins load. Input annotations must work with strict JSON validation: `str`, `int`, `float`, `bool`, `list[T]`, `dict` or `Mapping[str, T]`, `Optional`/`Union`, `Literal`, `Annotated` and `Any` are accepted; Enum, date/datetime/time, tuple, set and other types are rejected when plugins load. Tool definitions are built and validated during `check` too. Unknown arguments and invalid argument values use the separate `unknown` and `invalid` message keys (both default to the same text as before). Synchronous tool functions run in another thread; asynchronous tool functions run on the relay event loop and must not block (use `await ctx.run(label, fn, *args)` for blocking work, including the synchronous `ctx.inbox` methods). A `Refuse` becomes an `error` result, any other exception becomes the unavailable message (including `SystemExit` and a `CancelledError` that the tool raises itself), and a runtime result that is not a dictionary also becomes the unavailable message. Tool calls have no time limit until shutdown, then share the remaining shutdown deadline.
- `messages` overrides core human-facing message keys for the configured language, including `marker` (the reply marker). Keys must be existing core keys, and two plugins cannot override the same key. Keys used before plugins load (`init`, `rotate-key`, `disabled`, `config`) and `paused` (used for notification pause warnings) cannot be overridden. When the default message has format fields, the replacement must have exactly the same fields; fieldless messages are never formatted and may contain braces. `marker` must be a non-empty single line without leading or trailing whitespace.
- `checks` are synchronous `(agent, text) -> str | None` functions. They see title and body together or an answer, with an empty agent for inbox replies, and return a refusal message or `None`. If a check raises or exceeds its time limit, the task or reply is not accepted.
- `inboxes` expose `prefix`, `checked` (a bool), `questions()` yielding `Question(id, title, body)` and `answer(id, answer)` returning an optional status string (`None` means `done`). IDs must start with that prefix. Prefixes cannot overlap each other, `t_` or `job-`. Store the answer and close the question atomically at the source. When `checked` is false, replies to that inbox skip the core secret check (plugin `checks` still run; they also run for replies through `ctx.inbox.answer`). `ctx.inbox.answer` raises `Refuse` (returned as `error`) when a check refuses, raises or exceeds its time limit, the source fails, or the item is not open; it is also subject to the plugin `checks` even when the inbox is unchecked. A source whose `questions()` raises (including `SystemExit` and `KeyboardInterrupt`) or exceeds its time limit is reported in `attention`, and the other results are still returned. When `answer()` exceeds its time limit, returns something other than a string or `None`, or when the shutdown deadline has already passed before the call, the answer may already be stored or the source may not have been called; in either case `error` says that this could not be confirmed instead of reporting a failure.
- `destinations` is a sequence of `Destination` objects. Each `Destination` provides `name` (`^[a-z][a-z0-9_]{0,31}$`), `give_up_after` (seconds from the first attempt), `target()` and `send(notice)`. `Notice` carries only `id`, `event` and `once`, never a title or body. A `None` result from `target()` pauses the destination; an empty string also pauses it but does not print a startup warning; malformed configuration raises `ValueError`. `send()` returns `"sent"` on success, `"busy"` or `"network"` to retry, and any other result to stop retrying. Known result codes such as `"rejected"`, `"key"` and `"limit"` are logged and recorded as they are; unknown strings are logged and recorded as `other`. Event detection, deduplication, retry intervals, give-up deadlines and pause handling stay in the relay. One plugin may return multiple `Destination` objects, and duplicate `name` values across all plugins are rejected before startup as `plugins.destinations`. Notifications share one thread for all destinations, so `target()` and `send()` must set a short communication timeout.
- `workers` are `Worker(every, fn)` entries. Each runs on its own thread and runs immediately after startup; after a call finishes the next waits `every` seconds. Exceptions, including `SystemExit`, log only the exception type and the worker continues on its next interval.
- `schema(db)` runs in one transaction right after the ledger opens (after the state directories are prepared). It may create, alter or drop only tables, indexes, views and triggers whose name and target table (`tbl_name`) start with `<name>_`. `executescript()`, `commit()`, transaction statements and pragmas that set a value are rejected while schema runs. Pragmas that only read, such as `table_info`, are allowed. Changing any other table, index, view or trigger or `user_version`, changing `row_factory` or `text_factory` on `db`, or closing `db` rolls back all schema changes and exits with a configuration error. Changes are found by plain snapshot comparison, not SQL `LIKE`. Changes to rows in the relay's own tables are neither detected nor prevented, because plugins run in the relay process. These guards prevent mistakes and are not isolation: a plugin that removes the authorizer, commits on its own, or swallows a failed statement (such as a failed `insert or rollback`) or rollback can defeat the rollback.
- `start` runs in order after the listener socket and ledger lock are acquired and before MCP accepts requests. It normally has no time limit, and the relay does not continue until it returns. A plugin whose `start` fails must clean up anything it acquired itself because its own `stop` is not called; already-started plugins are stopped in reverse order and the relay exits. When a signal arrives during a `start`, the relay waits up to 3 seconds for that `start` to finish. It skips the remaining starts and stops the plugins whose starts completed, including one that completed during this wait, in reverse order. For a `start` that does not finish in time or fails, the relay logs the plugin name and exception type and does not call that plugin's `stop`.
- `stop` runs in reverse order on shutdown, including SIGTERM and SIGINT. Each plugin's `start` and `stop` run on one thread dedicated to that plugin, so `stop` can close a SQLite connection that `start` opened. `create`, `schema`, `checks`, inboxes and `workers` run on other threads. Exceptions (including `SystemExit`) are logged and remaining plugins still stop. Shutdown first stops accepting MCP requests, then stops new lane turns, notifications and plugin workers, then calls plugin `stop` hooks in reverse order.
- `turns` is a `TurnPolicy` that decides whether to launch an agent, edits the prompt and judges the answer. Only one plugin can provide it; a second one is rejected before startup. See "Steps around a run".

`Context` provides `settings`, `data_dir` (`<state>/plugins/<name>`, mode `0700`), `profiles`, `tasks` (the ledger API), `inbox`, `secret(name)`, `check_secrets(text)`, `cron()` and `await run(label, fn, *args)`. `ctx.data_dir`, `ctx.tasks` and `ctx.inbox` are unavailable during `create` and raise an error there; directories are created by `serve` after the lock is taken and before schema runs. `ctx.inbox` exposes `matches(id)`, `questions(issues, only=None)` and `answer(id, answer)`. `questions` returns a list of item dictionaries like the standard inbox listing, fills `issues` with source errors, and with `only` returns only the item whose ID matches exactly. `answer` applies the core secret check only when the source's `checked` is true, always applies plugin `checks`, validates the open item, calls the source, and returns `done` or the source's status string; failures raise `Refuse`. When a plugin check raises or exceeds its time limit, that `Refuse` carries the unavailable message, the same `error` as the built-in `reply`, and the audit line keeps the exception type. `ctx.cron(issues=None)` yields scheduled job item dictionaries for `cron.agents`; passing `issues` records unreadable profiles as `cron/<agent>`, and omitting it skips them with only a log warning. `ctx.run(label, fn, *args)` runs synchronous callables in another thread and coroutine functions on the relay event loop; the result must be a dictionary. A `Refuse` becomes `{"error": message}`, any other exception or a non-dictionary result becomes the unavailable message, and cancellation of the caller propagates. A `CancelledError` that the callable raises itself is an ordinary failure. When it finishes inside an MCP tool call, `ctx.run` only records its outcome for the server's single final audit line. This covers the tool's own tasks and `asyncio.run(ctx.run(...))` in a synchronous tool. Outside a call it writes its own audit line using `label` as the tool name; a worker, a thread that the plugin starts itself and a task that outlives the tool call are outside. `ctx.secret(name)` accepts only names declared in that plugin's `secrets` list; declaring or requesting `API_KEY` is rejected. All declared plugin secret names are accepted when parsing `secrets.env`, while each plugin can still read only its own declarations. A declared secret missing from `secrets.env` returns an empty string (and `check` warns with the name only). It reads `secrets.env` on every call, so replacing a declared secret takes effect without restart. `ctx.check_secrets(text)` raises `Refuse` when the core secret check refuses the text.

The relay waits for plugin calls within these limits:

| Call | Limit |
| --- | --- |
| Each function in `checks`, and `questions()` and `answer()` of an inbox | 3 seconds per call. After a signal, all of them together have until 3 seconds after the signal |
| `start` | None. 3 seconds once a signal has arrived |
| `stop` | 3 seconds per call |
| Plugin `tools` and `ctx.run()` | None. After a signal, they share the remaining time until 3 seconds after the signal |
| `create`, `schema`, `workers` | None |
| `Destination.target()`, `Destination.send()` | None. Shutdown waits up to 3 seconds in total for the notification, lane and worker threads |
| `prepare`, `prompt` and `judge` of `turns` | None. Until one returns, nothing else starts, including tasks of other agents |
| A `Guard` script | 60 seconds each before and after the run. It is then killed together with its child processes |

Inbox calls run one at a time across all inboxes, whether they come from the built-in tools or `ctx.inbox`. A request can therefore also wait for the inbox calls ahead of it. Except for a `Guard`, when a call exceeds its limit the relay only stops waiting. The call itself keeps running and can overlap with later calls.

On the first SIGTERM or SIGINT the relay waits up to 3 seconds to finish MCP requests and up to 3 seconds in total for the lane, notification and worker threads, and then calls plugin `stop` hooks. If a plugin holds a `ctx.tasks` transaction for a long time, a request waiting to write to the ledger can make the MCP shutdown phase take up to about 15 seconds in total. A second signal exits immediately with status 1. A graceful signal shutdown exits with status 0.

### Steps around a run

`turns` takes an object with the three functions below. They all run one after another on the single lane thread, so leave network access and starting Hermes to a `Guard`. The types in the example are in `hermes_mcp_relay.plugins`.

```python
class Turns:
    @contextmanager
    def prepare(self, turn):
        yield Launch(guard=Guard(SCRIPT, {"account": "mail"}))

    def prompt(self, turn, text):
        return text

    def judge(self, turn, result, verdict):
        return verdict
```

- `prepare(turn)` is called right before a queued task starts, ahead of the profile check. It returns a context manager that yields one of these:
  - `Launch(args, source_tool, cwd, guard)` starts the agent. The relay then checks that the profile exists and whether to wait for scheduled jobs. `args` are added right after `--query-file -`, before `--resume` or `--source tool`. `source_tool=False` omits `--source tool` from a new conversation. `cwd` is the absolute path of an existing folder; without it the agent runs in the same folder as without `turns`. If the folder does not exist, the task fails without starting.
  - `Wait()` leaves the task queued. It is asked again in the next cycle.
  - `Fail(text)` fails the task with `text` as its result, without starting the agent.
- The `with` block of `prepare` stays open until the task has been handed to the child process that runs it. Do not keep a ledger transaction open in it: the relay could not write to the ledger and the task would not start. If `prepare` raises or yields anything else, the task does not start and is tried again in the next cycle.
- `prompt(turn, text)` receives the whole prompt, including the relay's fixed wording, and returns the text for the agent. If it raises, or returns anything but a string that can be encoded as UTF-8, the task fails without starting.
- `judge(turn, result, verdict)` receives the relay's own `Verdict(status, text, note, notify)` on a finished run and returns the one to record. `result` holds `text` (the answer), `session`, `exit` (the exit status, or `None` if the agent was not started), `ended` (`timeout`, `interrupted`, the reason a `Guard` gave, `guard` if the check itself failed, or `None`), `guard` (`before` or `after`, the check that ended the run, or `None` if no `Guard` ended it) and `detail`. `status` is `done`, `needs_reply` or `failed`, and `note` is placed before `text`. A `needs_reply` without a conversation ID cannot be resumed by a reply, so it is recorded as `failed` with a sentence saying so before `text`. `notify=False` sends no notification. If it raises or returns anything but a `Verdict`, the task fails and the answer is not kept in the ledger. It is also called for a run that was interrupted and left no result. If the relay stops before recording the result, it can be called again for the same run.

When one of these functions fails, the relay logs only the task ID, which function it was and the exception type.

`Guard(script, data)` is a check that runs in a separate process before and after the agent. `script` is the absolute path of a Python file that needs only the standard library; it runs with `python -I`. Its environment variables and working directory are those of Hermes. It reads this JSON from standard input:

| Key | Value |
| --- | --- |
| `stage` | `before` or `after` |
| `data` | The `data` given to `Guard` |
| `command` | The Hermes executable |
| `session` | The conversation ID of the finished run. Null for `before` |
| `started` | When Hermes was started (Unix time). Null for `before` |

If the script exits with status 0 and its standard output is empty, only whitespace, `null`, `{}` or `{"ended": null}`, the run goes on. If it prints `{"ended": "reason", "detail": {…}}`, the agent is not started (`before`) or its answer is discarded (`after`), and the task fails. `ended` is a non-empty string and `detail` an object. `detail` can be omitted, and empty values such as `[]` or `false` count as `{}`. Both are passed on in the `result` of `judge`. A nonzero exit status, more than 60 seconds, more than 65,536 bytes of output or output in any other form has the same effect, with `guard` as `result.ended`.

With a `Guard`, only an answer that passed the `after` check reaches the result file and the ledger. After a timeout, an interruption or a failure of Hermes, `after` is not called and any partial answer is discarded. Child processes of the script are killed with it when the check ends or the relay stops, except for processes detached into a new session.

After a shutdown signal the relay makes no new call to `prompt` or `judge`. A task that was in `prepare` or `prompt` stays `queued`, and its `with` block is closed. If that does not finish within the 3 seconds the relay waits for the lane, the block can be closed before or after the plugin's `stop`, or not at all if the call has not returned when the process exits. A task whose `Guard` check was running when the relay stopped fails as interrupted at the next start. An answer that was waiting for its verdict stays in `<state>/runs/` and is passed to `judge` at the next start.

The in-memory inbox example resets on restart. Plugin code runs in the relay process with the same privileges and is not isolated; inspect plugins before installing them.

## Security and execution

The relay uses its own SQLite ledger and the Hermes CLI. Each agent handles one relay turn at a time. Different agents can run concurrently. The relay commits the start before launching and never automatically repeats an interrupted turn. Check for partial effects before creating another task. Waiting for cron cannot prevent a new job from starting later. After SIGTERM or SIGINT the relay starts no queued task. A task that was waiting for the ledger lock also stays `queued` and runs after the next start. The relay stops accepting requests, stops the lane, notification and worker threads, and then calls plugin `stop` hooks in reverse order.

Request text travels over stdin. The relay passes only the `HOME` and `LANG` environment variables to Hermes and `Guard` scripts, plus `HERMES_HOME` for a custom home. The ledger retains plaintext requests, replies and results. The answer of a finished run is also kept in plaintext in `<state>/runs/` until it is recorded in the ledger. Request IDs are stored as SHA-256 hashes. The relay reads all of `secrets.env`, including plugin secrets, at startup, on each `ctx.secret()` call (including when a notification destination's `target()` and `send()` call it), and when checking the text of a factory's or destination `target()`'s `ValueError`. Plugin secrets are not added to Hermes's environment. Hermes may retain conversations or send data to model providers. The secret check is heuristic. Read [SECURITY.md](SECURITY.md) before enabling remote access.

A version 0 ledger is migrated automatically when the relay starts. After migration, do not use the ledger with versions from before this change: an older version would accept a retry with the same `request_id` as a new request.

The notification store `notify.sqlite` is migrated automatically from version 0 to version 1 only when at least one destination is configured. With no destinations configured, a version 0 store is not migrated and no notification processing runs (it stays at version 0); events that occur in this state are included when a destination is later configured and the store is migrated, except records whose old result is `paused` (including when the previous `notify.method` was `"none"`), which are not sent. Starting with no destinations configured against a version 1 store deletes every row in `window` and `notices`; a version 2 or newer store is rejected with a `notify version` configuration error and its rows are kept. On the first start with a destination configured, existing notices are assigned to every configured destination. Sent records stay sent and pending records stay pending, so already-delivered events are not sent again after migration. On startup with destinations configured, rows for destinations no longer in the configuration are also removed from `window` and `notices`; a destination added back under the same name is treated as new and starts from that startup time. If you remove a destination plugin that used custom secret names from `secrets.env`, delete those secret lines too or startup is rejected because undeclared secret names remain. Do not use the migrated `notify.sqlite` with versions before this change: they do not understand the destination column and cannot deliver or deduplicate notifications correctly.

## Development

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

The test that repeats SIGTERM right after startup 60 times is marked `slow` and is excluded by default. Run only that test with `uv run pytest -q -m slow`, or everything with `uv run pytest -q -m "slow or not slow"`.

## Limitations

The relay runs on macOS only. Linux is untested. Create agents and configure their schedules in Hermes. Each agent runs with its own permissions, tools and logins.

Cron reading depends on the Hermes file formats. Missing history can cause missed notifications. Task output is capped at 200,000 characters. Integration tests use a fake CLI and a real HTTP MCP client.
