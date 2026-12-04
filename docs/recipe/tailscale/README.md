# Tailscale + rsyncd recipe

Use this recipe for a center on a private tailnet when you want daemon-mode rsync rather than SSH. Tailscale encrypts the connection; `rsync://` itself does not. Do not expose the daemon on a public interface.

## 1. Prepare the center

Install Tailscale and a recent rsync, then adapt [`rsyncd.conf.example`](rsyncd.conf.example). Replace both IP placeholders, the module name, and the numeric UID/GID before starting `rsyncd`. Restrict TCP/873 in Tailscale ACLs/grants to the intended clients, and bind the daemon only to its Tailscale IP. Run the distribution's standalone `rsync --daemon` service using the configured file; do not also start a wildcard-bound socket unit. Verify the listener after startup.

Use a separate module, secret, and non-public archive directory per machine. The daemon must be able to chroot and then drop to the configured transfer UID/GID. Pre-create the archive and module directory (module mode `0750` is suitable) and the module's `.agentsview-partial` directory (mode `0700`, same owner). Keep partials on the same filesystem as the published files and exclude them from cold backups. Give AgentsView the archive-reader GID and mount the archive read-only.

The example sets `read only = no` and `write only = no` **inside the machine's module**. This lets the shipper count remote files and their sizes over rsyncd without SSH. It also lets an authorized client download session contents, not just metadata. Enable this only for trusted clients; keep each module's `hosts allow`, `auth users`, password, and directory isolation. Keep the existing `refuse options`: allowing reads and writes does not require allowing deletions or in-place updates.

Keep `list = no`. It hides module names from an rsync server-root listing, but does not block authorized access to a known module or listing that module's files. The shipper already knows the module from `rsync_module`.

To migrate an existing write-only setup, set both permissions inside the selected module, leaving other modules unchanged. A standalone rsync daemon reads its module configuration on the next connection; no restart is needed for this change. See the [rsyncd.conf manual](https://download.samba.org/pub/rsync/generated-files/rsyncd.conf.5.html).

Create the secrets file named in the module. It must be owned by the daemon startup user (normally root), mode `0600`, with one `agentsview-rsync:<unique-password>` line. Set a distinct secret for each client; never commit it.

## 2. Configure the client

Run the interactive wizard and choose Tailscale:

```sh
agentsview-shipper config
```

At the prompts, set `central_ts_host` to the center's actual Tailscale IP or MagicDNS name, and set the rsync user and module to match the daemon. The wizard asks for the rsync password without echoing it and expects only the raw password, not `user:password`. It writes a dedicated `rsync.pass-*` credential next to the active config with mode `0600` and records that path as `password_file`; you do not need to create the password file by hand.

The wizard detects an existing config and offers its values as defaults. If the endpoint, rsync user, and module are unchanged, pressing Enter at the password prompt keeps the current credential; it reuses the existing credential file only when the endpoint is unchanged and the file still has mode `0600`. Changing the endpoint requires entering the new password. It then runs an authenticated rsync dry-run handshake against the module without uploading files. The probe confirms connectivity and module authentication, not remote write permissions. If the probe fails, choose `y` to save the structurally valid settings without verification, `N` (the default) to cancel, or `r` to retry with the previous answers as defaults. Structurally invalid settings or an empty or invalid password entry cannot be saved even with `y`; use `r` to correct them. Cancellation or end of input persists nothing. New credentials never overwrite old `rsync.pass-*` files; delete an unused one only after confirming no other config refers to it.

Existing shipper configs without an explicit `transport` still use this recipe. The rsyncd module defaults to `machine_name` when `rsync_module` is left blank or omitted. See [`config.toml.example`](config.toml.example) for the resulting values.

For offline or template automation, `agentsview-shipper init --transport tailscale` writes a commented config without prompting or probing. It does not create a credential. Create a separate regular password file with mode `0600`, containing only the password and a trailing newline, and set `password_file` to it. Create the file without putting the secret on a command line or in shell history, for example:

```bash
(
set -e
set -o noclobber                   # refuse to overwrite an existing credential
pass_file="${XDG_CONFIG_HOME:-$HOME/.config}/agentsview-shipper/rsync.pass"
umask 077
read -rsp 'rsync password: ' password
printf '\n' >&2
test -n "$password"
printf '%s\n' "$password" > "$pass_file"
unset password
)
```

Then fill in the remaining values and run `doctor` once the center is reachable.

To verify read access without uploading or downloading file contents, substitute the real center address, module, and password-file path in this command:

```sh
rsync --list-only --timeout=10 --contimeout=10 --password-file="/path/to/rsync.pass" \
  'rsync://agentsview-rsync@CENTER_TAILSCALE_IP/example-desktop/'
```

For an actual push with live progress, the shipper queries the named module for inventory automatically; omit `--inventory-via-ssh`. In `sync --json`, check `remote_files` and `remote_bytes` for an agent with upload candidates. `sync --dry-run` is local-only and cannot verify remote reads.

```sh
agentsview-shipper doctor
agentsview-shipper sync --mode backfill --dry-run
agentsview-shipper sync --mode backfill
```

`doctor` repeats the rsyncd dry-run handshake and exits nonzero if connectivity or authentication cannot be confirmed; it still reports local sources. It is not a write-permission test. After the first push, configure [AgentsView intake](../../../README.md#agentsview-intake) and follow the [automatic sync setup](../../../README.md#automatic-sync) for recurring incremental sync.
