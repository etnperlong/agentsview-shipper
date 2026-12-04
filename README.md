# agentsview-shipper

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Platforms: Linux and macOS](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS-6E7781)](#install)
[![Install with uv from Git](https://img.shields.io/badge/install-Git%20%2B%20uv-5C2D91)](#install)
[![MIT License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Ship native coding-agent sessions to an AgentsView archive with rsync over SSH or Tailscale. The client needs no local AgentsView instance, index, or vector database.

## Install

On Linux or macOS, use [uv](https://docs.astral.sh/uv/getting-started/installation/) to install the CLI directly from GitHub:

```sh
uv tool install git+https://github.com/etnperlong/agentsview-shipper.git
agentsview-shipper --help
```

Requires Python 3.11+, Git, and rsync with `--mkpath` and `--from0`. On macOS, set `rsync_bin` to a modern rsync binary (for example, `/opt/homebrew/bin/rsync`) if the system rsync lacks the required flags.

The Git install follows the default branch. For a reproducible install, append `@<tag-or-commit>` to the URL, replacing the placeholder with a published tag or commit SHA.

## Choose a deployment recipe

| Recipe | Use it when |
| --- | --- |
| [SSH](docs/recipe/ssh/README.md) (default for new configs) | Your public or private center is reachable over SSH. No rsync daemon or Tailscale is required. |
| [Tailscale + rsyncd](docs/recipe/tailscale/README.md) | You want daemon-mode rsync on a private tailnet. Existing configs without a `transport` setting still use this recipe. |

## Configure and check

Follow a recipe to prepare the center and its credentials first, then create the client config with the interactive wizard:

```sh
agentsview-shipper config
```

The wizard detects an existing config and offers its current values as defaults. In one pass it asks for the transport, machine name, the transport's endpoint and authentication path (the SSH `Host` alias and remote directory, or the Tailscale host and password-file path), the incremental window, the rsync executable, and optional source and state paths. Before writing anything it runs the same authenticated rsync dry-run handshake as `doctor`. That proves connectivity and SSH/rsyncd authentication; it does not test remote write permissions. The file is saved only after the probe succeeds and you explicitly confirm. On probe failure, cancellation, or end of input, nothing is changed.

SSH login settings stay in `~/.ssh/config`; point the wizard at the host or alias, not a private key. For Tailscale, prepare the password file first as the recipe describes, then enter its path. Saving regenerates TOML comments and formatting. Run `init` instead for an offline template (see below).

The default config path is `${XDG_CONFIG_HOME:-$HOME/.config}/agentsview-shipper/config.toml`. To use another file, pass `--config PATH` or set `AGENTSVIEW_SHIPPER_CONFIG`.

```sh
agentsview-shipper doctor
agentsview-shipper sync --mode backfill --dry-run
agentsview-shipper sync --mode incremental --dry-run --json
```

`doctor` reports local candidates every time and, when the transport is configured, repeats the same authenticated rsync handshake without sending files. It exits nonzero when connectivity or authentication cannot be confirmed. It is not a remote write-permission test. `sync --dry-run` stays local: it does not contact the receiver, create SQLite snapshots, or update state. Counts and bytes are candidate estimates; preview paths are relative to the destination module.

For offline or template automation, `agentsview-shipper init [--transport tailscale]` writes a commented config without prompts, network access, or a probe. Use it when the center is not reachable yet, then fill in the values and run `doctor`.

For transfers, the client uses zstd and xxh3/xxh128 where supported, falling back to legacy compression and rsync's default checksum. Use a recent rsync on both ends for the modern algorithms.

Keep real hostnames, tailnet addresses, secrets, and logs in local configuration, not in Git.

## Push and schedule

```sh
agentsview-shipper sync --mode backfill        # first live push
agentsview-shipper sync --agent omp,claude --agent codex --json
agentsview-shipper status
agentsview-shipper schedule                   # generates templates; prints install commands
```

For a live `sync --json`, each completed agent reports `literal_data_bytes` (rsync's uncompressed, unmatched file data) and `total_bytes_sent` (bytes sent by the rsync client, including transfer protocol overhead). Each counter sums that agent's file batches and snapshots, excluding the connectivity probe. A missing rsync counter is `null`, not zero. Dry-runs and skipped agents omit both fields; `bytes` remains the candidate size estimate.

Incremental selects regular files modified in the last 30 days (`window_days` / `--window-days`). A resumed session becomes eligible again when its mtime changes. Keep the window **shorter** than the center's 90-day retention. Backfill ignores age and intentionally restores old source files; run it manually only. OpenCode's database is independent of the window. Use `--force` to send an unchanged database after resetting the receiver or restoring from an older backup. Scheduled jobs run incremental every 30 minutes and do not overlap. On Linux, a user manager that does not stay active after logout needs lingering if sync must continue while logged out. On macOS, the LaunchAgent runs in a logged-in session and calendar events during sleep are coalesced on wake.

| Source | Inside a machine archive | Selected inputs |
| --- | --- | --- |
| oh-my-pi | `omp/` | Session JSONL only |
| Claude Code | `claude/` | Session JSONL only |
| Codex | `codex/sessions/`, `codex/archived_sessions/` | Session JSONL in both roots |
| OpenCode | `opencode/opencode.db`, `opencode/storage/` | Online SQLite snapshot, plus eligible legacy storage files when present |
| Antigravity CLI | `antigravity-cli/` | Online snapshots of `conversations/<uuid>.db`, `brain/<uuid>/.system_generated/logs/transcript.jsonl`, and `history.jsonl` |

The Antigravity scope is CLI only: no IDE data, encrypted legacy `.pb` files, OAuth state, cache, or agent settings. AgentsView can show a less complete summary when a plaintext transcript does not cover the database steps. `history.jsonl` is one shared file and contains historical prompts; the window is applied to the file, not its records. See the [AgentsView configuration reference](https://github.com/kenn-io/agentsview/blob/main/docs/configuration.md#antigravity-cli-transcript-sources) for parser behavior.

The sender excludes common credential files, caches, temporary files, symlinks and SQLite sidecars. **This is not content redaction:** session files and databases can contain keys, pasted secrets, prompts, or tool output. Restrict access on the center and review any downstream embedding or backup service. Rsync never deletes remote files and replaces changed files atomically; the old version remains until the transfer is complete. It does not take a point-in-time snapshot of growing JSONL or publish a whole batch atomically. SQLite snapshots include committed WAL data, use no remote sidecars, and need temporary space roughly equal to the largest local source DB under the XDG state directory. `--force` does not bypass the incremental age cutoff for Antigravity conversations.

State, the nonblocking lock, and the rotating log live in `${XDG_STATE_HOME:-$HOME/.local/state}/agentsview-shipper`. `--verbose` adds debug decisions to the log. An agent's state is committed only after all its transfers succeed; files already published before a later failure are not rolled back. A concurrent run skips with status `busy`; offline sync reports exit code 75, other failures exit 1, and argparse rejects invalid arguments with exit 2.

## AgentsView intake

Both recipes produce the same layout. Mount `/srv/agentsview-archive:/archive:ro` in AgentsView. Use one [`[[session_sources]]`](https://agentsview.io/docs/filesystem-sync/) per native root, with the same stable `machine` key for all roots of a device. The source parser IDs and container paths are:

| `agent` | `dir` |
| --- | --- |
| `omp` | `/archive/example-desktop/omp` |
| `claude` | `/archive/example-desktop/claude` |
| `codex` | `/archive/example-desktop/codex/sessions` |
| `codex` | `/archive/example-desktop/codex/archived_sessions` |
| `opencode` | `/archive/example-desktop/opencode` |
| `antigravity-cli` | `/archive/example-desktop/antigravity-cli` |

Use a fixed, unique machine ID per device (for a shipper-only machine, generate one once and reuse it); changing it does not relabel archived sessions. Only archive/remove cold raw files after ingest and backup verification.

Keep the current OpenCode database as the next rsync delta basis and back it up separately from loose session files.

## Development

From a local checkout:

```sh
uv tool install --editable .
uv run pytest
uv run ruff check
```

## License

[MIT](LICENSE).
