# Tailscale + rsyncd recipe

Use this recipe for a center on a private tailnet when you want daemon-mode rsync rather than SSH. Tailscale encrypts the connection; `rsync://` itself does not. Do not expose the daemon on a public interface.

## 1. Prepare the center

Install Tailscale and a recent rsync, then adapt [`rsyncd.conf.example`](rsyncd.conf.example). Replace both IP placeholders, the module name, and the numeric UID/GID before starting `rsyncd`. Restrict TCP/873 in Tailscale ACLs/grants to the intended clients, and bind the daemon only to its Tailscale IP. Run the distribution's standalone `rsync --daemon` service using the configured file; do not also start a wildcard-bound socket unit. Verify the listener after startup.

Use a separate module, secret, and non-public archive directory per machine. The daemon must be able to chroot and then drop to the configured transfer UID/GID. Pre-create the archive and module directory (module mode `0750` is suitable) and the module's `.agentsview-partial` directory (mode `0700`, same owner). Keep partials on the same filesystem as the published files and exclude them from cold backups. Give AgentsView the archive-reader GID and mount the archive read-only.

Create the secrets file named in the module. It must be owned by the daemon startup user (normally root), mode `0600`, with one `agentsview-rsync:<unique-password>` line. Set a distinct secret for each client; never commit it.

## 2. Configure the client

Create the password file first, outside the session source trees: use the default XDG config directory, or a path of your own set as `password_file`. Put **only** the matching password on one line. It must be an owned regular file with mode `0600`, not a symlink.

```sh
(umask 077; printf '%s\n' 'the-module-password' > "${XDG_CONFIG_HOME:-$HOME/.config}/agentsview-shipper/rsync.pass")
```

Then run the interactive wizard and choose Tailscale:

```sh
agentsview-shipper config
```

At the prompts, set `central_ts_host` to the center's actual Tailscale IP or MagicDNS name and point the wizard at the password file you prepared. The wizard detects an existing config and offers its values as defaults, then runs an authenticated rsync dry-run handshake against the module. Nothing is written if the probe fails, you cancel, or input ends. The probe confirms connectivity and module authentication, not remote write permissions. The rsync password file is prepared separately and only its path is requested. Existing shipper configs without an explicit `transport` still use this recipe. The rsyncd module defaults to `machine_name` when `rsync_module` is left blank or omitted. See [`config.toml.example`](config.toml.example) for the resulting values.

For offline or template automation, `agentsview-shipper init --transport tailscale` writes a commented config without prompting or probing; fill in the values and run `doctor` once the center is reachable.

```sh
agentsview-shipper doctor
agentsview-shipper sync --mode backfill --dry-run
agentsview-shipper sync --mode backfill
```

`doctor` repeats the rsyncd dry-run handshake and exits nonzero if connectivity or authentication cannot be confirmed; it still reports local sources. It is not a write-permission test. After the first push, configure [AgentsView intake](../../../README.md#agentsview-intake) and run `agentsview-shipper schedule` if you want recurring incremental sync.
