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

Follow a recipe to prepare the center, then create the client config with the interactive wizard:

```sh
agentsview-shipper config
```

The wizard detects an existing config and offers its current values as defaults. In one pass it asks for the transport, machine name, the transport's endpoint and authentication details (the SSH `Host` alias and remote directory, or the Tailscale host plus rsync user and module), the incremental window, the rsync executable, and optional source and state paths. For Tailscale it asks for the rsync password without echoing it and expects only the raw password, not `user:password`; it writes a dedicated `rsync.pass-*` credential next to the active config, mode `0600`, and records that path. On an existing config whose endpoint, user, and module are unchanged, pressing Enter at the password prompt keeps the current credential, provided its file is still a regular `0600` file; changing the endpoint requires entering the new password. Before writing anything it runs the same authenticated rsync dry-run handshake as `doctor`, using the password only for that check and sending no files. That proves connectivity and SSH/rsyncd authentication; it does not test remote write permissions.

If the probe fails, choose `y` to save the structurally valid settings without verification, `N` (the default) to cancel, or `r` to retry with the previous answers as defaults. Structurally invalid settings or an empty or invalid password entry cannot be saved even with `y`; use `r` to correct them. Cancellation or end of input persists nothing. The wizard never overwrites an existing credential file, so an old `rsync.pass-*` can be deleted after you confirm no other config refers to it.

SSH login settings stay in `~/.ssh/config`; point the wizard at the host or alias, not a private key. SSH authentication uses your OpenSSH configuration and never prompts for a password or passphrase. Saving regenerates TOML comments and formatting. Run `init` instead for an offline template (see below).

The default config path is `${XDG_CONFIG_HOME:-$HOME/.config}/agentsview-shipper/config.toml`. To use another file, pass `--config PATH` or set `AGENTSVIEW_SHIPPER_CONFIG`.

```sh
agentsview-shipper doctor
agentsview-shipper sync --mode backfill --dry-run
agentsview-shipper sync --mode incremental --dry-run --json
```

`doctor` reports local candidates every time and, when the transport is configured, repeats the same authenticated rsync handshake without sending files. It exits nonzero when connectivity or authentication cannot be confirmed. It is not a remote write-permission test. `sync --dry-run` stays local: it does not contact the receiver, create SQLite snapshots, or update state. Counts and bytes are candidate estimates; preview paths are relative to the destination module.

For offline or template automation, `agentsview-shipper init [--transport tailscale]` writes a commented config without prompts, network access, or a probe. Use it when the center is not reachable yet, then fill in the values and run `doctor`. For Tailscale, `init` does not create a credential; create a separate regular password file with mode `0600` containing only the password and set `password_file` to it, or run the wizard once the center is reachable and let it manage the credential.

For transfers, the client uses zstd and xxh3/xxh128 where supported, falling back to legacy compression and rsync's default checksum. Use a recent rsync on both ends for the modern algorithms.

Keep real hostnames, tailnet addresses, secrets, and logs in local configuration, not in Git.

## Push and schedule

```sh
agentsview-shipper sync --mode backfill        # first live push
agentsview-shipper sync --agent omp,claude --agent codex --json
agentsview-shipper status
agentsview-shipper schedule install --interval-minutes 30  # Linux user timer
```

Live sync prints local candidates and, when read access allows, the receiver's regular-file count and logical size for the same agent. The [Tailscale + rsyncd recipe](docs/recipe/tailscale/README.md) uses per-machine read/write modules, so inventory works over rsyncd without SSH. Authorizing reads also allows clients to download session contents; enable it only for trusted clients.

Older write-only modules still accept uploads but report remote inventory as unavailable. To keep a module write-only and get counts, set `ssh_host` and `ssh_path` in TOML to an SSH account and the **same per-machine archive**, then pass `--inventory-via-ssh`. The SSH account only needs read access to the archive. Uploads continue over rsyncd.

With `--json`, an attempted inventory yields `remote_files` and `remote_bytes` (both `null` when unavailable). A local `sync --dry-run` does not request inventory or invoke rsync.

Before sending a file batch, rsync estimates which files are missing or changed on the receiver. Progress shows logical bytes processed versus that estimate, average rate, and ETA, not actual network bytes; compression and delta reuse can make the wire total much smaller. SQLite uses the size of its prepared snapshot. A terminal redraws one line; redirected output gets periodic progress-bar lines. Progress goes to stderr and the rotating log; JSON on stdout remains parseable.

Use `--no-progress` to skip the extra remote inventory and transfer-estimate passes and print only the final report.

Limit upload bandwidth with `agentsview-shipper sync --agent omp --mode backfill --bwlimit 4096` (4 MiB/s). Set `bwlimit_kib = 4096` in TOML for scheduled and manual runs. The CLI overrides the config; `--bwlimit 0` disables the limit for that run. The limit applies to rsync's transfer stream, not Tailscale or SSH framing.

For a live `sync --json`, each completed agent reports `literal_data_bytes` (rsync's uncompressed, unmatched file data) and `total_bytes_sent` (bytes sent by the rsync client, including transfer protocol overhead). Each counter sums that agent's file batches and snapshots, excluding the connectivity probe. A missing rsync counter is `null`, not zero. Dry-runs and skipped agents omit both fields; `bytes` remains the candidate size estimate.

Incremental selects regular files modified in the last 30 days (`window_days` / `--window-days`). A resumed session becomes eligible again when its mtime changes. Keep the window **shorter** than the center's 90-day retention. Backfill ignores age and intentionally restores old source files; run it manually only. OpenCode's database is independent of the window. Use `--force` to send an unchanged database after resetting the receiver or restoring from an older backup.

Without `--force`, rsync compares SQLite snapshots by content and skips identical copies even if their timestamps differ. Antigravity backfill still prepares and checks every database so it can restore missing snapshots. Changed snapshots still use block-level deltas.

| Source | Inside a machine archive | Selected inputs |
| --- | --- | --- |
| oh-my-pi | `omp/` | Session JSONL only |
| [Pi Coding Agent](https://pi.dev/) | `pi/` | Session JSONL only, with project subdirectories preserved |
| Claude Code | `claude/` | Session JSONL only |
| Codex | `codex/sessions/`, `codex/archived_sessions/` | Session JSONL in both roots |
| OpenCode | `opencode/opencode.db`, `opencode/storage/` | Online SQLite snapshot, plus eligible legacy storage files when present |
| Antigravity CLI | `antigravity-cli/` | Online snapshots of `conversations/<uuid>.db`, `brain/<uuid>/.system_generated/logs/transcript.jsonl`, and `history.jsonl` |

Pi defaults to `~/.pi/agent/sessions/` and is included in `--agent all`, including scheduled syncs. To preview only Pi, run `agentsview-shipper sync --agent pi --dry-run --json`. If either agent uses a custom session directory, set `pi` or `omp` to that directory in the shipper config. Both agents use `PI_CODING_AGENT_DIR` and `PI_CODING_AGENT_SESSION_DIR`, so the shipper ignores those variables rather than risk labeling sessions with the wrong agent. Existing explicit `omp` paths are unchanged; if you relied on `PI_CODING_AGENT_DIR`, set `omp` to that home's `sessions/` directory.

The Antigravity scope is CLI only: no IDE data, encrypted legacy `.pb` files, OAuth state, cache, or agent settings. AgentsView can show a less complete summary when a plaintext transcript does not cover the database steps. `history.jsonl` is one shared file and contains historical prompts; the window is applied to the file, not its records. See the [AgentsView configuration reference](https://github.com/kenn-io/agentsview/blob/main/docs/configuration.md#antigravity-cli-transcript-sources) for parser behavior.

The sender excludes common credential files, caches, temporary files, symlinks and SQLite sidecars. **This is not content redaction:** session files and databases can contain keys, pasted secrets, prompts, or tool output. Restrict access on the center and review any downstream embedding or backup service. Rsync never deletes remote files and replaces changed files atomically; the old version remains until the transfer is complete. It does not take a point-in-time snapshot of growing JSONL or publish a whole batch atomically. SQLite snapshots include committed WAL data, use no remote sidecars, and need temporary space roughly equal to the largest local source DB under the XDG state directory. `--force` does not bypass the incremental age cutoff for Antigravity conversations.

State, the nonblocking lock, and the rotating log live in `${XDG_STATE_HOME:-$HOME/.local/state}/agentsview-shipper`. `--verbose` adds debug decisions to the log. An agent's state is committed only after all its transfers succeed; files already published before a later failure are not rolled back. A concurrent run skips with status `busy`; offline sync reports exit code 75, other failures exit 1, and argparse rejects invalid arguments with exit 2.

## Automatic sync

On Linux, run `agentsview-shipper schedule install` as the desktop user, without `sudo`. It writes and enables `agentsview-shipper.service` and `agentsview-shipper.timer` under `XDG_CONFIG_HOME/systemd/user` (default: `~/.config/systemd/user`). The service uses the installed executable and absolute config path, including any `--config PATH` override. It runs incremental sync and inherits settings such as `bwlimit_kib` from that config.

Set the interval with `--interval-minutes N`, or answer the prompt when installing from a terminal. The default is `schedule_interval_minutes` from TOML (30 if unset); noninteractive installation uses that default without prompting. Changing the interval requires re-running the installer. Install schedules the first run after one interval, not immediately. After each run finishes, the timer waits a full interval before triggering again. It does not replay missed runs while the user manager is inactive. A manual sync using the same state directory shares the nonblocking lock, so a competing run skips rather than waiting.

Re-run install to update a shipper-managed timer. The installer refuses to overwrite manually authored or legacy files; if migrating a manually installed timer, review it and move its unit files aside before installing. Keep the user manager running after logout if you need unattended sync (`loginctl enable-linger` where appropriate). An SSH-based schedule must have access to its noninteractive key or a working SSH agent in the systemd user environment.

`agentsview-shipper doctor` reports the Linux timer state and flags misconfigured active units. Use `systemctl --user list-timers agentsview-shipper.timer` for the next run, `journalctl --user -u agentsview-shipper.service` for logs, and `systemctl --user disable --now agentsview-shipper.timer` to stop future runs. To generate files without activating anything, use `agentsview-shipper schedule` (also the macOS LaunchAgent setup path). The macOS template retains its fixed 30-minute calendar schedule.

## AgentsView intake

Both recipes produce the same layout. Mount `/srv/agentsview-archive:/archive:ro` in AgentsView. Use one [`[[session_sources]]`](https://agentsview.io/docs/filesystem-sync/) per native root, with the same stable `machine` key for all roots of a device. The source parser IDs and container paths are:

| `agent` | `dir` |
| --- | --- |
| `omp` | `/archive/example-desktop/omp` |
| `pi` | `/archive/example-desktop/pi` |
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
